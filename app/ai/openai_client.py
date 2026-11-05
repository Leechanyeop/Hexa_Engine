from typing import Any

import httpx2
import openai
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


class OpenAIClient:
    provider = "openai"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        price: ModelPrice,
        timeout_sec: float,
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        self.model = model
        self._price = price
        # 재시도는 RetryingLLMClient가 맡는다. SDK가 재시도하면 시도별 기록이 빠진다.
        self._client = openai.AsyncOpenAI(
            api_key=api_key, timeout=timeout_sec, max_retries=0, http_client=http_client
        )

    async def generate(
        self,
        system: str,
        messages: list[Message],
        response_schema: type[BaseModel] | None = None,
        max_tokens: int = 4000,
    ) -> LLMResult:
        options: dict[str, Any] = {}
        if response_schema:
            options["text"] = {"format": _text_format(response_schema)}
        try:
            response = await self._client.responses.create(
                **options,
                model=self.model,
                instructions=system,
                input=[message.model_dump() for message in messages],
                max_output_tokens=max_tokens,
                # 맥락은 DB에서 조립하므로 OpenAI 쪽에 응답을 저장할 필요가 없다.
                store=False,
            )
        except openai.RateLimitError as exc:
            raise LLMTransientError(str(exc), retry_after=_retry_after(exc)) from exc
        except openai.APIStatusError as exc:
            if exc.status_code >= 500:
                raise LLMTransientError(str(exc)) from exc
            raise LLMError(str(exc)) from exc
        except openai.APIConnectionError as exc:
            raise LLMTransientError(str(exc)) from exc

        input_tokens = response.usage.input_tokens if response.usage else 0
        output_tokens = response.usage.output_tokens if response.usage else 0
        cost_usd = self._price.cost(input_tokens, output_tokens)
        usage = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": cost_usd,
            "model": response.model,
        }

        if response.status == "failed":
            detail = response.error.message if response.error else "원인 미상"
            raise LLMError(f"응답 생성 실패: {detail}", **usage)
        if response.status == "incomplete":
            details = response.incomplete_details
            if details and details.reason == "content_filter":
                raise LLMRefusalError("콘텐츠 필터로 응답이 중단되었습니다", **usage)
            raise LLMTruncatedError(f"max_tokens({max_tokens})에 걸려 응답이 잘렸습니다", **usage)
        for item in response.output:
            for content in getattr(item, "content", None) or []:
                if content.type == "refusal":
                    raise LLMRefusalError(f"모델이 요청을 거절했습니다: {content.refusal}", **usage)

        text = response.output_text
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


def _text_format(schema: type[BaseModel]) -> dict[str, Any]:
    return {
        "type": "json_schema",
        "name": schema.__name__,
        "schema": openai.pydantic_function_tool(schema)["function"]["parameters"],
        "strict": True,
    }


def _retry_after(exc: openai.APIStatusError) -> float | None:
    try:
        return float(exc.response.headers["retry-after"])
    except (KeyError, ValueError):
        return None
