import asyncio
from collections.abc import Awaitable, Callable

from pydantic import BaseModel

from app.ai.client import LLMClient, LLMResult, LLMSchemaError, LLMTransientError, Message

MAX_TRANSIENT_RETRIES = 3
MAX_SCHEMA_RETRIES = 1
BASE_DELAY_SEC = 1.0


class RetryingLLMClient:
    """네트워크·429·5xx는 지수 백오프로 3회, 스키마 실패는 1회 다시 요청한다."""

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
        while True:
            try:
                return await self._inner.generate(system, messages, response_schema, max_tokens)
            except LLMTransientError as exc:
                if transient_retries >= MAX_TRANSIENT_RETRIES:
                    raise
                delay = BASE_DELAY_SEC * 2**transient_retries
                transient_retries += 1
                await self._sleep(max(delay, exc.retry_after or 0.0))
            except LLMSchemaError:
                if schema_retries >= MAX_SCHEMA_RETRIES:
                    raise
                schema_retries += 1
