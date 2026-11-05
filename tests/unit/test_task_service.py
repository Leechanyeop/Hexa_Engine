import pytest
from sqlalchemy import select

from app.models import TaskDependency, TaskLog
from app.models.enums import FailureCategory, TaskLogChannel, TaskStatus, TaskType
from app.services import task_service
from app.services.errors import (
    ConflictError,
    DependencyCycleError,
    InvalidTransitionError,
    NotFoundError,
)
from tests.conftest import add_phase

API = TaskLogChannel.API


@pytest.fixture
def phase(session):
    return add_phase(session)


def new_task(session, phase, title="작업"):
    return task_service.create_task(session, phase, title=title, type=TaskType.IMPLEMENT)


def logs_of(session, task):
    return session.scalars(
        select(TaskLog).where(TaskLog.task_id == task.id).order_by(TaskLog.created_at)
    ).all()


def test_codes_are_sequential_within_a_project(session, phase):
    other_phase = add_phase(session)

    assert new_task(session, phase).code == "T-0001"
    assert new_task(session, phase).code == "T-0002"
    assert new_task(session, other_phase).code == "T-0001"


def test_task_without_prerequisites_is_promoted_to_ready(session, phase):
    task = new_task(session, phase)
    assert task.status == TaskStatus.TODO

    promoted = task_service.promote_ready_tasks(session, phase.project_id, API)

    assert promoted == [task]
    assert task.status == TaskStatus.READY


def test_task_with_unfinished_prerequisite_stays_todo(session, phase):
    first, second = new_task(session, phase), new_task(session, phase)
    task_service.add_dependency(session, second.id, first.id, API)

    task_service.promote_ready_tasks(session, phase.project_id, API)

    assert first.status == TaskStatus.READY
    assert second.status == TaskStatus.TODO


def test_start_with_unfinished_prerequisite_is_rejected(session, phase):
    first, second = new_task(session, phase), new_task(session, phase)
    task_service.add_dependency(session, second.id, first.id, API)
    task_service.promote_ready_tasks(session, phase.project_id, API)

    with pytest.raises(InvalidTransitionError, match=first.code):
        task_service.start_task(session, second.id, API)
    assert second.status == TaskStatus.TODO


def test_completing_last_prerequisite_promotes_successor(session, phase):
    a, b, c = new_task(session, phase), new_task(session, phase), new_task(session, phase)
    task_service.add_dependency(session, c.id, a.id, API)
    task_service.add_dependency(session, c.id, b.id, API)
    task_service.promote_ready_tasks(session, phase.project_id, API)

    task_service.complete_task(session, a.id, API)
    assert c.status == TaskStatus.TODO

    task_service.complete_task(session, b.id, API, actual_min=55, note="talker 확인")
    assert c.status == TaskStatus.READY
    assert b.actual_min == 55


def test_blocked_successor_is_not_promoted_when_prerequisite_finishes(session, phase):
    first, second = new_task(session, phase), new_task(session, phase)
    task_service.add_dependency(session, second.id, first.id, API)
    task_service.promote_ready_tasks(session, phase.project_id, API)
    task_service.block_task(session, second.id, API, reason="LiDAR 미도착")

    task_service.complete_task(session, first.id, API)

    assert second.status == TaskStatus.BLOCKED


def test_blocked_task_cannot_restart_until_prerequisites_finish(session, phase):
    first, second = new_task(session, phase), new_task(session, phase)
    task_service.add_dependency(session, second.id, first.id, API)
    task_service.promote_ready_tasks(session, phase.project_id, API)
    task_service.block_task(session, second.id, API, reason="LiDAR 미도착")

    with pytest.raises(InvalidTransitionError):
        task_service.start_task(session, second.id, API)

    task_service.complete_task(session, first.id, API)
    task_service.start_task(session, second.id, API)
    assert second.status == TaskStatus.IN_PROGRESS


@pytest.mark.parametrize(
    "action",
    [
        lambda s, t: task_service.start_task(s, t, API),
        lambda s, t: task_service.complete_task(s, t, API),
        lambda s, t: task_service.block_task(s, t, API, reason="사유"),
    ],
)
def test_done_task_cannot_change_state(session, phase, action):
    task = new_task(session, phase)
    task_service.promote_ready_tasks(session, phase.project_id, API)
    task_service.complete_task(session, task.id, API)

    with pytest.raises(InvalidTransitionError):
        action(session, task.id)
    assert task.status == TaskStatus.DONE


def test_todo_task_cannot_be_completed(session, phase):
    first, second = new_task(session, phase), new_task(session, phase)
    task_service.add_dependency(session, second.id, first.id, API)

    with pytest.raises(InvalidTransitionError):
        task_service.complete_task(session, second.id, API)


def test_block_records_structured_failure(session, phase):
    task = new_task(session, phase)
    task_service.promote_ready_tasks(session, phase.project_id, API)
    task_service.start_task(session, task.id, API)

    task_service.block_task(
        session, task.id, TaskLogChannel.TELEGRAM, "LiDAR 미도착", FailureCategory.HARDWARE
    )

    log = logs_of(session, task)[-1]
    assert (log.from_status, log.to_status) == (TaskStatus.IN_PROGRESS, TaskStatus.BLOCKED)
    assert log.channel == TaskLogChannel.TELEGRAM
    assert log.failure_category == FailureCategory.HARDWARE
    assert log.failure_detail == "LiDAR 미도착"


def test_every_transition_is_logged(session, phase):
    task = new_task(session, phase)
    task_service.promote_ready_tasks(session, phase.project_id, API)
    task_service.start_task(session, task.id, API)
    task_service.complete_task(session, task.id, API, note="완료 메모")

    logs = logs_of(session, task)

    assert [log.to_status for log in logs] == [
        TaskStatus.READY,
        TaskStatus.IN_PROGRESS,
        TaskStatus.DONE,
    ]
    assert logs[-1].note == "완료 메모"


def test_self_dependency_is_rejected(session, phase):
    task = new_task(session, phase)

    with pytest.raises(DependencyCycleError):
        task_service.add_dependency(session, task.id, task.id, API)


def test_direct_cycle_is_rejected(session, phase):
    a, b = new_task(session, phase), new_task(session, phase)
    task_service.add_dependency(session, b.id, a.id, API)

    with pytest.raises(DependencyCycleError):
        task_service.add_dependency(session, a.id, b.id, API)


def test_transitive_cycle_is_rejected_and_not_stored(session, phase):
    a, b, c = new_task(session, phase), new_task(session, phase), new_task(session, phase)
    task_service.add_dependency(session, b.id, a.id, API)
    task_service.add_dependency(session, c.id, b.id, API)

    with pytest.raises(DependencyCycleError):
        task_service.add_dependency(session, a.id, c.id, API)

    assert len(session.scalars(select(TaskDependency)).all()) == 2


def test_diamond_dependency_is_not_a_cycle(session, phase):
    a, b, c, d = (new_task(session, phase) for _ in range(4))
    task_service.add_dependency(session, b.id, a.id, API)
    task_service.add_dependency(session, c.id, a.id, API)
    task_service.add_dependency(session, d.id, b.id, API)
    task_service.add_dependency(session, d.id, c.id, API)

    assert len(session.scalars(select(TaskDependency)).all()) == 4


def test_duplicate_dependency_is_rejected(session, phase):
    a, b = new_task(session, phase), new_task(session, phase)
    task_service.add_dependency(session, b.id, a.id, API)

    with pytest.raises(ConflictError):
        task_service.add_dependency(session, b.id, a.id, API)


def test_dependency_across_projects_is_rejected(session, phase):
    other_phase = add_phase(session)
    a, b = new_task(session, phase), new_task(session, other_phase)

    with pytest.raises(ConflictError):
        task_service.add_dependency(session, b.id, a.id, API)


def test_adding_unfinished_prerequisite_returns_ready_task_to_todo(session, phase):
    a, b = new_task(session, phase), new_task(session, phase)
    task_service.promote_ready_tasks(session, phase.project_id, API)
    assert b.status == TaskStatus.READY

    task_service.add_dependency(session, b.id, a.id, API)

    assert b.status == TaskStatus.TODO
    assert logs_of(session, b)[-1].to_status == TaskStatus.TODO


def test_adding_finished_prerequisite_keeps_ready_task_ready(session, phase):
    a, b = new_task(session, phase), new_task(session, phase)
    task_service.promote_ready_tasks(session, phase.project_id, API)
    task_service.complete_task(session, a.id, API)

    task_service.add_dependency(session, b.id, a.id, API)

    assert b.status == TaskStatus.READY


def test_unknown_task_raises_not_found(session):
    with pytest.raises(NotFoundError):
        task_service.start_task(session, "missing", API)
