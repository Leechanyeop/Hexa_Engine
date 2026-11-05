import logging
from collections.abc import Mapping
from typing import Any

import anthropic
import httpx2
from pydantic import BaseModel

from app.ai.client import (
    AttemptUsage,
    LLMError,
    LLMRefusalError,
    LLMResult,
    LLMTransientError,
    LLMTruncatedError,
    Message,
    ModelPrice,
    parse_retry_after,
    parse_structured,
)

logger = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
TRUNCATED_STOP_REASONS = frozenset({"max_tokens", "model_context_window_exceeded"})


class AnthropicClient:
    provider = "anthropic"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        prices: Mapping[str, ModelPrice],
        timeout_sec: float,
        effort: str | None = None,
        fallbacks: str | None = None,
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        self.model = model
        self._prices = prices
        self._effort = effort
        self._fallbacks = fallbacks
        # 재시도는 RetryingLLMClient가 맡는다. SDK가 재시도하면 시도별 기록이 빠진다.
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key, timeout=timeout_sec, max_retries=0, http_client=http_client
        )

    async def generate(
        self,
        system: str,
        messages: list[Message],
        response_schema: type[BaseModel] | None = None,
        max_tokens: int = 4000,
    ) -> LLMResult:
        try:
            response = await self._client.beta.messages.create(
                **self._request_options(response_schema),
                model=self.model,
                system=system,
                messages=[message.model_dump() for message in messages],
                max_tokens=max_tokens,
                thinking={"type": "adaptive"},
            )
        except anthropic.RateLimitError as exc:
            raise LLMTransientError(
                str(exc), retry_after=parse_retry_after(exc.response.headers)
            ) from exc
        except anthropic.APIStatusError as exc:
            if exc.status_code >= 500:
                raise LLMTransientError(
                    str(exc), retry_after=parse_retry_after(exc.response.headers)
                ) from exc
            raise LLMError(str(exc)) from exc
        except anthropic.APIConnectionError as exc:
            raise LLMTransientError(str(exc)) from exc

        attempts = self._attempts(response)
        input_tokens = sum(attempt.input_tokens for attempt in attempts)
        output_tokens = sum(attempt.output_tokens for attempt in attempts)
        cost_usd = sum(attempt.cost_usd for attempt in attempts)
        usage = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": cost_usd,
            "model": response.model,
            "attempts": attempts if len(attempts) > 1 else (),
        }
        if response.stop_reason == "refusal":
            category = response.stop_details.category if response.stop_details else None
            raise LLMRefusalError(f"모델이 요청을 거절했습니다 (분류: {category})", **usage)
        if response.stop_reason in TRUNCATED_STOP_REASONS:
            raise LLMTruncatedError(
                f"{response.stop_reason} 때문에 응답이 잘렸습니다 (max_tokens={max_tokens})",
                **usage,
            )

        text = "".join(block.text for block in response.content if block.type == "text")
        return LLMResult(
            text=text, parsed=parse_structured(text, response_schema, **usage), **usage
        )

    async def aclose(self) -> None:
        await self._client.close()

    def _request_options(self, response_schema: type[BaseModel] | None) -> dict[str, Any]:
        options: dict[str, Any] = {}
        output_config: dict[str, Any] = {}
        if self._effort:
            output_config["effort"] = self._effort
        if response_schema:
            output_config["format"] = {
                "type": "json_schema",
                "schema": anthropic.transform_schema(response_schema),
            }
        if output_config:
            options["output_config"] = output_config
        if self._fallbacks:
            options["fallbacks"] = self._fallbacks
            options["betas"] = [FALLBACK_BETA]
        return options

    def _attempts(self, response: Any) -> tuple[AttemptUsage, ...]:
        # fallback이 동작하면 top-level usage는 마지막 시도만 담으므로 iterations를 쓴다.
        attempts = []
        for attempt in response.usage.iterations or [response.usage]:
            model = getattr(attempt, "model", None) or response.model
            cost = self._price(model).cost(attempt.input_tokens, attempt.output_tokens)
            attempts.append(AttemptUsage(model, attempt.input_tokens, attempt.output_tokens, cost))
        return tuple(attempts)

    def _price(self, model: str) -> ModelPrice:
        price = self._prices.get(model)
        if price is None:
            # 응답은 이미 받았으므로 실패시키지 않고 요청 모델 가격으로 추정한다.
            logger.warning("%s의 가격이 설정에 없어 %s 가격으로 추정합니다", model, self.model)
            return self._prices[self.model]
        return price
