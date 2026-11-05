import logging
from collections.abc import Mapping
from typing import Any

import anthropic
import httpx2
from pydantic import BaseModel

from app.ai.client import (
    LLMError,
    LLMRefusalError,
    LLMResult,
    LLMTransientError,
    LLMTruncatedError,
    Message,
    ModelPrice,
    parse_structured,
)

logger = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"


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
            raise LLMTransientError(str(exc), retry_after=_retry_after(exc)) from exc
        except anthropic.APIStatusError as exc:
            if exc.status_code >= 500:
                raise LLMTransientError(str(exc)) from exc
            raise LLMError(str(exc)) from exc
        except anthropic.APIConnectionError as exc:
            raise LLMTransientError(str(exc)) from exc

        input_tokens, output_tokens, cost_usd = self._usage(response)
        usage = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": cost_usd,
            "model": response.model,
        }
        if response.stop_reason == "refusal":
            category = response.stop_details.category if response.stop_details else None
            raise LLMRefusalError(f"모델이 요청을 거절했습니다 (분류: {category})", **usage)
        if response.stop_reason == "max_tokens":
            raise LLMTruncatedError(f"max_tokens({max_tokens})에 걸려 응답이 잘렸습니다", **usage)

        text = "".join(block.text for block in response.content if block.type == "text")
        return LLMResult(
            text=text,
            parsed=parse_structured(text, response_schema, **usage),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
            model=response.model,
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

    def _usage(self, response: Any) -> tuple[int, int, float]:
        # fallback이 동작하면 top-level usage는 마지막 시도만 담으므로 iterations를 합산한다.
        attempts = response.usage.iterations or [response.usage]
        input_tokens = output_tokens = 0
        cost_usd = 0.0
        for attempt in attempts:
            model = getattr(attempt, "model", None) or response.model
            input_tokens += attempt.input_tokens
            output_tokens += attempt.output_tokens
            cost_usd += self._price(model).cost(attempt.input_tokens, attempt.output_tokens)
        return input_tokens, output_tokens, cost_usd

    def _price(self, model: str) -> ModelPrice:
        price = self._prices.get(model)
        if price is None:
            # 응답은 이미 받았으므로 실패시키지 않고 요청 모델 가격으로 추정한다.
            logger.warning("%s의 가격이 설정에 없어 %s 가격으로 추정합니다", model, self.model)
            return self._prices[self.model]
        return price


def _retry_after(exc: anthropic.APIStatusError) -> float | None:
    try:
        return float(exc.response.headers["retry-after"])
    except (KeyError, ValueError):
        return None
