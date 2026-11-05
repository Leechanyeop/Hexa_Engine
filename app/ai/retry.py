import asyncio
from collections.abc import Awaitable, Callable

from pydantic import BaseModel

from app.ai.client import (
    LLMClient,
    LLMResult,
    LLMSchemaError,
    LLMTransientError,
    Message,
    attempt_scope,
)

MAX_TRANSIENT_RETRIES = 3
MAX_SCHEMA_RETRIES = 1
BASE_DELAY_SEC = 1.0
# retry-after가 아무리 커도 이 이상 기다리지 않는다. 설계 문서 4장의 단일 호출 타임아웃과 같다.
MAX_DELAY_SEC = 120.0


class RetryingLLMClient:
    """네트워크·429·5xx는 최초 1회 + 재시도 최대 3회, 스키마 실패는 최초 1회 + 재요청 1회."""

    def __init__(
        self,
        inner: LLMClient,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._inner = inner
        self._sleep = sleep
        self.provider = inner.provider
        self.model = inner.model

    async def generate(
        self,
        system: str,
        messages: list[Message],
        response_schema: type[BaseModel] | None = None,
        max_tokens: int = 4000,
    ) -> LLMResult:
        transient_retries = schema_retries = 0
        with attempt_scope():
            while True:
                try:
                    return await self._inner.generate(system, messages, response_schema, max_tokens)
                except LLMTransientError as exc:
                    if transient_retries >= MAX_TRANSIENT_RETRIES:
                        raise
                    delay = BASE_DELAY_SEC * 2**transient_retries
                    transient_retries += 1
                    await self._sleep(min(max(delay, exc.retry_after or 0.0), MAX_DELAY_SEC))
                except LLMSchemaError:
                    if schema_retries >= MAX_SCHEMA_RETRIES:
                        raise
                    schema_retries += 1
