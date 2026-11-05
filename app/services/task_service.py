"""작업 상태 전이와 의존성 규칙.

함수는 flush까지만 하고 커밋은 호출자가 트랜잭션 단위로 한다. 설계 승인처럼 여러 작업을
한 트랜잭션으로 만드는 흐름(Roadmap Engine)에서 그대로 재사용하기 위해서다.
"""

from datetime import date
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Phase, Task, TaskDependency, TaskLog
from app.models.enums import (
    FailureCategory,
    TaskExecutor,
    TaskLogChannel,
    TaskStatus,
    TaskType,
)
from app.services.errors import (
    ConflictError,
    DependencyCycleError,
    InvalidTransitionError,
    NotFoundError,
)

ALLOWED_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.TODO: frozenset({TaskStatus.READY, TaskStatus.BLOCKED}),
    # ready → done: Telegram의 [완료] 버튼은 [시작]을 누르지 않아도 쓸 수 있다 (설계 문서 8장).
    # ready → todo: 아직 끝나지 않은 선행 작업이 새로 추가된 경우.
    TaskStatus.READY: frozenset(
        {TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.BLOCKED, TaskStatus.DONE}
    ),
    TaskStatus.IN_PROGRESS: frozenset({TaskStatus.BLOCKED, TaskStatus.DONE}),
    TaskStatus.BLOCKED: frozenset({TaskStatus.IN_PROGRESS}),
    TaskStatus.DONE: frozenset(),
    TaskStatus.SKIPPED: frozenset(),
}


def get_task(session: Session, task_id: str) -> Task:
    task = session.get(Task, task_id)
    if task is None:
        raise NotFoundError(f"작업을 찾을 수 없습니다: {task_id}")
    return task


def create_task(
    session: Session,
    phase: Phase,
    *,
    title: str,
    type: TaskType,
    description: str | None = None,
    priority: int = 3,
    estimate_min: int | None = None,
    due_date: date | None = None,
    done_criteria: dict[str, Any] | None = None,
    executor: TaskExecutor = TaskExecutor.HUMAN,
) -> Task:
    """작업을 todo로 만든다. 의존성까지 연결한 뒤 promote_ready_tasks를 호출해야 ready가 된다."""
    existing = session.scalar(
        select(func.count()).select_from(Task).where(Task.project_id == phase.project_id)
    )
    task = Task(
        phase_id=phase.id,
        project_id=phase.project_id,
        code=f"T-{existing + 1:04d}",
        title=title,
        type=type,
        description=description,
        priority=priority,
        estimate_min=estimate_min,
        due_date=due_date,
        done_criteria=done_criteria,
        executor=executor,
        status=TaskStatus.TODO,
    )
    session.add(task)
    session.flush()
    return task


def promote_ready_tasks(session: Session, project_id: str, channel: TaskLogChannel) -> list[Task]:
    """선행 작업이 모두 끝난 todo 작업을 ready로 바꾼다."""
    todo_tasks = session.scalars(
        select(Task).where(Task.project_id == project_id, Task.status == TaskStatus.TODO)
    ).all()
    return [task for task in todo_tasks if _promote_if_ready(session, task, channel)]


def start_task(
    session: Session, task_id: str, channel: TaskLogChannel, note: str | None = None
) -> Task:
    task = get_task(session, task_id)
    unfinished = _unfinished_prerequisites(session, task)
    if unfinished:
        codes = ", ".join(sorted(prerequisite.code for prerequisite in unfinished))
        raise InvalidTransitionError(f"{task.code}: 선행 작업이 끝나지 않았습니다 ({codes})")
    _transition(session, task, TaskStatus.IN_PROGRESS, channel, note=note)
    return task


def complete_task(
    session: Session,
    task_id: str,
    channel: TaskLogChannel,
    actual_min: int | None = None,
    note: str | None = None,
) -> Task:
    task = get_task(session, task_id)
    _transition(session, task, TaskStatus.DONE, channel, note=note)
    task.actual_min = actual_min

    successors = session.scalars(
        select(Task)
        .join(TaskDependency, TaskDependency.task_id == Task.id)
        .where(TaskDependency.depends_on_id == task.id, Task.status == TaskStatus.TODO)
    ).all()
    for successor in successors:
        _promote_if_ready(session, successor, channel)
    session.flush()
    return task


def block_task(
    session: Session,
    task_id: str,
    channel: TaskLogChannel,
    reason: str,
    failure_category: FailureCategory = FailureCategory.OTHER,
) -> Task:
    task = get_task(session, task_id)
    _transition(
        session,
        task,
        TaskStatus.BLOCKED,
        channel,
        failure_category=failure_category,
        failure_detail=reason,
    )
    return task


def add_dependency(
    session: Session, task_id: str, depends_on_id: str, channel: TaskLogChannel
) -> Task:
    task = get_task(session, task_id)
    prerequisite = get_task(session, depends_on_id)

    if task.project_id != prerequisite.project_id:
        raise ConflictError("다른 프로젝트의 작업은 선행 작업으로 지정할 수 없습니다")
    if _creates_cycle(session, task, prerequisite):
        raise DependencyCycleError(
            f"순환 의존성입니다: {task.code}이(가) {prerequisite.code}에 의존할 수 없습니다"
        )
    already_linked = session.scalar(
        select(TaskDependency.id).where(
            TaskDependency.task_id == task.id,
            TaskDependency.depends_on_id == prerequisite.id,
        )
    )
    if already_linked:
        raise ConflictError(f"이미 등록된 선행 작업입니다: {prerequisite.code}")

    session.add(TaskDependency(task_id=task.id, depends_on_id=prerequisite.id))
    session.flush()

    if task.status == TaskStatus.READY and prerequisite.status != TaskStatus.DONE:
        _transition(
            session,
            task,
            TaskStatus.TODO,
            channel,
            note=f"선행 작업 추가로 대기 전환: {prerequisite.code}",
        )
    else:
        _promote_if_ready(session, task, channel)
    return task


def _transition(
    session: Session,
    task: Task,
    to_status: TaskStatus,
    channel: TaskLogChannel,
    note: str | None = None,
    failure_category: FailureCategory | None = None,
    failure_detail: str | None = None,
) -> None:
    from_status = task.status
    if to_status not in ALLOWED_TRANSITIONS[from_status]:
        raise InvalidTransitionError(
            f"{task.code}: {from_status.value} 상태에서 {to_status.value}(으)로 바꿀 수 없습니다"
        )
    task.status = to_status
    session.add(
        TaskLog(
            task_id=task.id,
            from_status=from_status,
            to_status=to_status,
            channel=channel,
            note=note,
            failure_category=failure_category,
            failure_detail=failure_detail,
        )
    )
    session.flush()


def _promote_if_ready(session: Session, task: Task, channel: TaskLogChannel) -> bool:
    if task.status != TaskStatus.TODO or _unfinished_prerequisites(session, task):
        return False
    _transition(session, task, TaskStatus.READY, channel, note="선행 작업 완료")
    return True


def _unfinished_prerequisites(session: Session, task: Task) -> list[Task]:
    return list(
        session.scalars(
            select(Task)
            .join(TaskDependency, TaskDependency.depends_on_id == Task.id)
            .where(TaskDependency.task_id == task.id, Task.status != TaskStatus.DONE)
        )
    )


def _creates_cycle(session: Session, task: Task, prerequisite: Task) -> bool:
    """prerequisite에서 선행 관계를 따라가 task에 닿으면 새 간선이 순환을 만든다."""
    edges: dict[str, list[str]] = {}
    rows = session.execute(
        select(TaskDependency.task_id, TaskDependency.depends_on_id)
        .join(Task, Task.id == TaskDependency.task_id)
        .where(Task.project_id == task.project_id)
    )
    for successor_id, depends_on_id in rows:
        edges.setdefault(successor_id, []).append(depends_on_id)

    stack = [prerequisite.id]
    visited: set[str] = set()
    while stack:
        current = stack.pop()
        if current == task.id:
            return True
        if current not in visited:
            visited.add(current)
            stack.extend(edges.get(current, []))
    return False
