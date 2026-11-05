from fastapi import APIRouter, Depends

from app.api.deps import SessionDep, require_api_key
from app.models.enums import TaskLogChannel
from app.schemas.api import ApiResponse, TaskBlockIn, TaskCompleteIn, TaskDependencyIn, TaskOut
from app.services import task_service

router = APIRouter(tags=["tasks"], dependencies=[Depends(require_api_key)])


@router.post("/tasks/{task_id}/start")
def start_task(task_id: str, session: SessionDep) -> ApiResponse[TaskOut]:
    with session.begin():
        task = task_service.start_task(session, task_id, TaskLogChannel.API)
    return ApiResponse(data=TaskOut.model_validate(task))


@router.post("/tasks/{task_id}/complete")
def complete_task(
    task_id: str, session: SessionDep, body: TaskCompleteIn | None = None
) -> ApiResponse[TaskOut]:
    body = body or TaskCompleteIn()
    with session.begin():
        task = task_service.complete_task(
            session, task_id, TaskLogChannel.API, actual_min=body.actual_min, note=body.note
        )
    return ApiResponse(data=TaskOut.model_validate(task))


@router.post("/tasks/{task_id}/block")
def block_task(task_id: str, body: TaskBlockIn, session: SessionDep) -> ApiResponse[TaskOut]:
    with session.begin():
        task = task_service.block_task(
            session,
            task_id,
            TaskLogChannel.API,
            reason=body.reason,
            failure_category=body.failure_category,
        )
    return ApiResponse(data=TaskOut.model_validate(task))


@router.post("/tasks/{task_id}/dependencies")
def add_dependency(
    task_id: str, body: TaskDependencyIn, session: SessionDep
) -> ApiResponse[TaskOut]:
    with session.begin():
        task = task_service.add_dependency(session, task_id, body.depends_on_id, TaskLogChannel.API)
    return ApiResponse(data=TaskOut.model_validate(task))
