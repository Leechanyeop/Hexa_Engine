from datetime import date

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import FailureCategory, TaskExecutor, TaskStatus, TaskType


class ApiResponse[T](BaseModel):
    data: T | None = None
    error: str | None = None


class HealthData(BaseModel):
    status: str
    env: str


class TaskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    code: str
    project_id: str
    phase_id: str
    title: str
    type: TaskType
    status: TaskStatus
    priority: int
    executor: TaskExecutor
    estimate_min: int | None
    actual_min: int | None
    due_date: date | None


class TaskCompleteIn(BaseModel):
    actual_min: int | None = Field(default=None, ge=0)
    note: str | None = None


class TaskBlockIn(BaseModel):
    reason: str = Field(min_length=1)
    failure_category: FailureCategory = FailureCategory.OTHER


class TaskDependencyIn(BaseModel):
    depends_on_id: str


class TaskSkipIn(BaseModel):
    confirmed_affected_ids: list[str]
    note: str | None = None


class SkipAffectedTaskOut(BaseModel):
    id: str
    code: str
    title: str
    status: TaskStatus
    will_become_ready: bool
