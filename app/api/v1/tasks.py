from fastapi import APIRouter, Depends

from app.api.deps import SessionDep, WriteSessionDep, require_api_key
from app.models.enums import TaskLogChannel
from app.schemas.api import (
    ApiResponse,
    SkipAffectedTaskOut,
    TaskBlockIn,
    TaskCompleteIn,
    TaskDependencyIn,
    TaskOut,
    TaskSkipIn,
)
from app.services import task_service

router = APIRouter(tags=["tasks"], dependencies=[Depends(require_api_key)])


@router.post("/tasks/{task_id}/start")
def start_task(task_id: str, session: WriteSessionDep) -> ApiResponse[TaskOut]:
    with session.begin():
        task = task_service.start_task(session, task_id, TaskLogChannel.API)
    return ApiResponse(data=TaskOut.model_validate(task))


@router.post("/tasks/{task_id}/complete")
def complete_task(
    task_id: str, session: WriteSessionDep, body: TaskCompleteIn | None = None
) -> ApiResponse[TaskOut]:
    body = body or TaskCompleteIn()
    with session.begin():
        task = task_service.complete_task(
            session,
            task_id,
            TaskLogChannel.API,
            actual_min=body.actual_min,
            note=body.note,
            verification_result=body.verification_result,
        )
    return ApiResponse(data=TaskOut.model_validate(task))


@router.post("/tasks/{task_id}/block")
def block_task(task_id: str, body: TaskBlockIn, session: WriteSessionDep) -> ApiResponse[TaskOut]:
    with session.begin():
        task = task_service.block_task(
            session,
            task_id,
            TaskLogChannel.API,
            reason=body.reason,
            failure_category=body.failure_category,
        )
    return ApiResponse(data=TaskOut.model_validate(task))


@router.get("/tasks/{task_id}/skip-preview")
def preview_skip(task_id: str, session: SessionDep) -> ApiResponse[list[SkipAffectedTaskOut]]:
    affected = task_service.preview_skip(session, task_id)
    return ApiResponse(
        data=[
            SkipAffectedTaskOut(
                id=item.task.id,
                code=item.task.code,
                title=item.task.title,
                status=item.task.status,
                will_become_ready=item.will_become_ready,
            )
            for item in affected
        ]
    )


@router.post("/tasks/{task_id}/skip")
def skip_task(task_id: str, body: TaskSkipIn, session: WriteSessionDep) -> ApiResponse[TaskOut]:
    with session.begin():
        task = task_service.skip_task(
            session,
            task_id,
            TaskLogChannel.API,
            confirmed_affected_ids=body.confirmed_affected_ids,
            confirmed_ready_ids=body.confirmed_ready_ids,
            note=body.note,
        )
    return ApiResponse(data=TaskOut.model_validate(task))


@router.post("/tasks/{task_id}/dependencies")
def add_dependency(
    task_id: str, body: TaskDependencyIn, session: WriteSessionDep
) -> ApiResponse[TaskOut]:
    with session.begin():
        task = task_service.add_dependency(session, task_id, body.depends_on_id, TaskLogChannel.API)
    return ApiResponse(data=TaskOut.model_validate(task))
