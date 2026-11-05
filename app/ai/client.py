from dataclasses import dataclass
from typing import Literal, Protocol

from pydantic import BaseModel, ValidationError


class Message(BaseModel):
    role: Literal["user", "assistant"]
    content: str


@dataclass(frozen=True)
class LLMResult:
    text: str
    parsed: BaseModel | None
    input_tokens: int
    output_tokens: int
    cost_usd: float
    # 실제로 응답한 모델. 서버 측 fallback이 동작하면 요청한 모델과 다를 수 있다.
    model: str


class LLMClient(Protocol):
    provider: str
    model: str

    async def generate(
        self,
        system: str,
        messages: list[Message],
        response_schema: type[BaseModel] | None = None,
        max_tokens: int = 4000,
    ) -> LLMResult: ...


class LLMError(Exception):
    """재시도하지 않는 호출 실패. 비용이 발생한 실패도 기록할 수 있도록 사용량을 함께 가진다."""

    def __init__(
        self,
        message: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
        model: str | None = None,
    ) -> None:
        super().__init__(message)
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cost_usd = cost_usd
        self.model = model


class LLMConfigError(LLMError):
    """모델 설정이나 API 키 문제."""


class LLMTransientError(LLMError):
    """네트워크 오류, 429, 5xx처럼 다시 시도할 수 있는 실패."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LLMSchemaError(LLMError):
    """응답이 요구한 스키마를 통과하지 못했다. 1회 재요청 대상이다."""


class LLMRefusalError(LLMError):
    """모델이 요청을 거절했다. 같은 요청을 다시 보내도 결과가 같으므로 재시도하지 않는다."""


class LLMTruncatedError(LLMError):
    """max_tokens에 걸려 응답이 잘렸다. 같은 크기로 다시 보내면 비용만 늘어 재시도하지 않는다."""


@dataclass(frozen=True)
class ModelPrice:
    """100만 토큰당 USD."""

    input: float
    output: float

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        return (input_tokens * self.input + output_tokens * self.output) / 1_000_000


def parse_structured(
    text: str,
    schema: type[BaseModel] | None,
    *,
    input_tokens: int,
    output_tokens: int,
    cost_usd: float,
    model: str,
) -> BaseModel | None:
    if schema is None:
        return None
    try:
        return schema.model_validate_json(text)
    except ValidationError as exc:
        raise LLMSchemaError(
            f"{schema.__name__} 스키마 검증 실패: {exc.error_count()}건",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
            model=model,
        ) from exc
