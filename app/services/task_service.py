"""작업 상태 전이와 의존성 규칙.

함수는 flush까지만 하고 커밋은 호출자가 트랜잭션 단위로 한다. 설계 승인처럼 여러 작업을
한 트랜잭션으로 만드는 흐름(Roadmap Engine)에서 그대로 재사용하기 위해서다.
"""

from dataclasses import dataclass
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
    SkipConfirmationError,
)

# 뒤 작업 입장에서 선행 조건이 충족된 상태. skipped도 포함한다 (docs/decisions.md).
FINISHED_STATUSES = frozenset({TaskStatus.DONE, TaskStatus.SKIPPED})

ALLOWED_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.TODO: frozenset({TaskStatus.READY, TaskStatus.BLOCKED, TaskStatus.SKIPPED}),
    # ready → done: Telegram의 [완료] 버튼은 [시작]을 누르지 않아도 쓸 수 있다 (설계 문서 8장).
    # ready → todo: 아직 끝나지 않은 선행 작업이 새로 추가된 경우.
    TaskStatus.READY: frozenset(
        {
            TaskStatus.TODO,
            TaskStatus.IN_PROGRESS,
            TaskStatus.BLOCKED,
            TaskStatus.DONE,
            TaskStatus.SKIPPED,
        }
    ),
    TaskStatus.IN_PROGRESS: frozenset({TaskStatus.BLOCKED, TaskStatus.DONE, TaskStatus.SKIPPED}),
    TaskStatus.BLOCKED: frozenset({TaskStatus.IN_PROGRESS, TaskStatus.SKIPPED}),
    TaskStatus.DONE: frozenset(),
    TaskStatus.SKIPPED: frozenset(),
}


@dataclass(frozen=True)
class AffectedTask:
    task: Task
    will_become_ready: bool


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
    verification_result: str | None = None,
) -> Task:
    task = get_task(session, task_id)
    # 검증 결과는 TaskLog.note에 함께 남긴다 (설계 문서 2장). 기록만 하고 완료를 막지는 않는다.
    parts = [note, verification_result and f"검증 결과: {verification_result}"]
    log_note = "\n".join(part for part in parts if part) or None
    _transition(session, task, TaskStatus.DONE, channel, note=log_note)
    task.actual_min = actual_min
    _promote_successors(session, task, channel)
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


def preview_skip(session: Session, task_id: str) -> list[AffectedTask]:
    """건너뛰면 영향받는 뒤 작업 목록. 호출해도 아무것도 바꾸지 않는다."""
    task = get_task(session, task_id)
    _check_transition(task, TaskStatus.SKIPPED)
    return _affected_successors(session, task)


def skip_task(
    session: Session,
    task_id: str,
    channel: TaskLogChannel,
    confirmed_affected_ids: list[str],
    confirmed_ready_ids: list[str] = (),
    note: str | None = None,
) -> Task:
    """사용자가 확인한 영향 목록과 새로 열릴 작업 목록이 현재와 같을 때만 건너뛴다.

    미리보기 이후 의존성이나 다른 선행 작업이 바뀌었다면 확인받지 않은 작업에 영향을 줄 수 있으므로
    거부한다.
    """
    affected = preview_skip(session, task_id)
    if set(confirmed_affected_ids) != {item.task.id for item in affected}:
        codes = ", ".join(item.task.code for item in affected) or "없음"
        raise SkipConfirmationError(f"영향받는 작업을 다시 확인해 주세요 (현재 목록: {codes})")
    will_open = [item.task for item in affected if item.will_become_ready]
    if set(confirmed_ready_ids) != {item.id for item in will_open}:
        codes = ", ".join(item.code for item in will_open) or "없음"
        raise SkipConfirmationError(f"새로 열릴 작업을 다시 확인해 주세요 (현재 목록: {codes})")

    task = get_task(session, task_id)
    _transition(session, task, TaskStatus.SKIPPED, channel, note=note)
    _promote_successors(session, task, channel)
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
    prerequisite_finished = prerequisite.status in FINISHED_STATUSES
    if not prerequisite_finished and (
        task.status == TaskStatus.IN_PROGRESS or task.status in FINISHED_STATUSES
    ):
        state = "진행 중인" if task.status == TaskStatus.IN_PROGRESS else "끝난"
        raise InvalidTransitionError(
            f"{task.code}: {state} 작업에 미완료 선행 작업을 추가할 수 없습니다 "
            f"({prerequisite.code})"
        )

    session.add(TaskDependency(task_id=task.id, depends_on_id=prerequisite.id))
    session.flush()

    if task.status == TaskStatus.READY and not prerequisite_finished:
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


def _check_transition(task: Task, to_status: TaskStatus) -> None:
    if to_status not in ALLOWED_TRANSITIONS[task.status]:
        raise InvalidTransitionError(
            f"{task.code}: {task.status.value} 상태에서 {to_status.value}(으)로 바꿀 수 없습니다"
        )


def _transition(
    session: Session,
    task: Task,
    to_status: TaskStatus,
    channel: TaskLogChannel,
    note: str | None = None,
    failure_category: FailureCategory | None = None,
    failure_detail: str | None = None,
) -> None:
    _check_transition(task, to_status)
    from_status = task.status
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


def _promote_successors(session: Session, task: Task, channel: TaskLogChannel) -> None:
    successors = session.scalars(
        select(Task)
        .join(TaskDependency, TaskDependency.task_id == Task.id)
        .where(TaskDependency.depends_on_id == task.id, Task.status == TaskStatus.TODO)
    ).all()
    for successor in successors:
        _promote_if_ready(session, successor, channel)


def _unfinished_prerequisites(session: Session, task: Task) -> list[Task]:
    return list(
        session.scalars(
            select(Task)
            .join(TaskDependency, TaskDependency.depends_on_id == Task.id)
            .where(TaskDependency.task_id == task.id, Task.status.not_in(FINISHED_STATUSES))
        )
    )


def _project_edges(session: Session, project_id: str) -> list[tuple[str, str]]:
    rows = session.execute(
        select(TaskDependency.task_id, TaskDependency.depends_on_id)
        .join(Task, Task.id == TaskDependency.task_id)
        .where(Task.project_id == project_id)
    )
    return [(successor_id, depends_on_id) for successor_id, depends_on_id in rows]


def _affected_successors(session: Session, task: Task) -> list[AffectedTask]:
    """끝나지 않은 뒤 작업을 전이적으로 찾는다. 이미 끝난 작업 너머는 영향이 없어 멈춘다."""
    tasks = {
        item.id: item
        for item in session.scalars(select(Task).where(Task.project_id == task.project_id))
    }
    successors: dict[str, list[str]] = {}
    prerequisites: dict[str, list[str]] = {}
    for successor_id, depends_on_id in _project_edges(session, task.project_id):
        successors.setdefault(depends_on_id, []).append(successor_id)
        prerequisites.setdefault(successor_id, []).append(depends_on_id)

    affected: set[str] = set()
    stack = [task.id]
    while stack:
        for successor_id in successors.get(stack.pop(), []):
            is_unfinished = tasks[successor_id].status not in FINISHED_STATUSES
            if is_unfinished and successor_id not in affected:
                affected.add(successor_id)
                stack.append(successor_id)

    def will_become_ready(item: Task) -> bool:
        return item.status == TaskStatus.TODO and all(
            prerequisite_id == task.id or tasks[prerequisite_id].status in FINISHED_STATUSES
            for prerequisite_id in prerequisites[item.id]
        )

    return [
        AffectedTask(tasks[task_id], will_become_ready(tasks[task_id]))
        for task_id in sorted(affected, key=lambda task_id: tasks[task_id].code)
    ]


def _creates_cycle(session: Session, task: Task, prerequisite: Task) -> bool:
    """prerequisite에서 선행 관계를 따라가 task에 닿으면 새 간선이 순환을 만든다."""
    edges: dict[str, list[str]] = {}
    for successor_id, depends_on_id in _project_edges(session, task.project_id):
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
