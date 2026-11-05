from datetime import date
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from app.models.enums import FailureCategory, TaskExecutor, TaskStatus, TaskType

# DB의 정수 범위(INTEGER, 32비트)를 넘으면 저장 단계에서 500이 된다.
MAX_ACTUAL_MIN = 2_147_483_647


def _reject_surrogates(value: str) -> str:
    # 짝 없는 서로게이트는 JSON으로 들어올 수 있지만 UTF-8로 저장·응답할 수 없다.
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("올바른 유니코드 문자열이 아닙니다") from exc
    return value


def _strip_non_blank(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("비어 있거나 공백만 있을 수 없습니다")
    return stripped


Text = Annotated[str, AfterValidator(_reject_surrogates)]
NonBlankText = Annotated[Text, AfterValidator(_strip_non_blank)]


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
    actual_min: int | None = Field(default=None, ge=0, le=MAX_ACTUAL_MIN)
    note: Text | None = None
    verification_result: Text | None = None


class TaskBlockIn(BaseModel):
    reason: NonBlankText
    failure_category: FailureCategory = FailureCategory.OTHER


class TaskDependencyIn(BaseModel):
    depends_on_id: Text


class TaskSkipIn(BaseModel):
    confirmed_affected_ids: list[Text]
    # 미리보기에서 will_become_ready가 참이었던 작업. 확인 없이 뒤 작업이 열리는 것을 막는다.
    confirmed_ready_ids: list[Text] = []
    note: Text | None = None


class SkipAffectedTaskOut(BaseModel):
    id: str
    code: str
    title: str
    status: TaskStatus
    will_become_ready: bool
