"""LLM 어댑터 시험용 HTTP 대역. 제공사 공개 HTTP 형식으로 정해진 응답을 돌려준다.

계약은 어느 OpenAI 엔드포인트(chat/completions, responses)와 어느 스키마 강제 방식
(응답 형식, 강제 도구 호출)을 쓸지 정하지 않았다. 그래서 받은 요청에 맞춰 답하고,
이 차이가 시험 결과를 바꾸지 않게 한다. 실제 API는 호출하지 않는다.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from dataclasses import dataclass, field
from typing import Any

import httpx2

MODEL = "model-requested"
INPUT_PRICE = 3.0
OUTPUT_PRICE = 15.0


def cost_of(input_tokens: int, output_tokens: int) -> float:
    return (input_tokens * INPUT_PRICE + output_tokens * OUTPUT_PRICE) / 1_000_000


@dataclass
class Reply:
    kind: str
    text: str = ""
    input_tokens: int = 100
    output_tokens: int = 20
    model: str | None = None
    status: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    reason: str = ""
    error: type[Exception] | None = None


def text(body: str, **kwargs: Any) -> Reply:
    return Reply("text", text=body, **kwargs)


def refusal(**kwargs: Any) -> Reply:
    return Reply("refusal", **kwargs)


def truncated(body: str = "잘린 응답", reason: str = "max_tokens", **kwargs: Any) -> Reply:
    return Reply("truncated", text=body, reason=reason, **kwargs)


def http_error(status: int, headers: dict[str, str] | None = None) -> Reply:
    return Reply("status", status=status, headers=headers or {})


def network_error(error: type[Exception] = httpx2.ConnectError) -> Reply:
    return Reply("network", error=error)


def hang() -> Reply:
    """응답하지 않는다. 취소를 시험할 때 쓴다."""
    return Reply("hang")


def slow(body: str) -> Reply:
    """응답 전에 0.5초 걸린다. 그보다 짧은 읽기 타임아웃은 실제 전송처럼 시간 초과가 난다."""
    return Reply("slow", text=body)


class Wire:
    """script 를 차례로 답하고 마지막 항목을 반복한다. 받은 요청은 requests 에 쌓인다."""

    def __init__(self, *script: Reply) -> None:
        self.script = list(script)
        self.requests: list[dict[str, Any]] = []
        self.headers: list[httpx2.Headers] = []
        self.paths: list[str] = []

    def client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self))

    @property
    def calls(self) -> int:
        return len(self.requests)

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content) if request.content else {}
        reply = self.script[min(len(self.requests), len(self.script) - 1)]
        self.requests.append(body)
        self.headers.append(request.headers)
        self.paths.append(request.url.path)

        if reply.kind == "network":
            raise reply.error("대역의 네트워크 오류", request=request)
        if reply.kind == "status":
            return httpx2.Response(
                reply.status,
                headers=reply.headers,
                json=_error_body(request.url.path, reply.status),
            )
        if reply.kind == "hang":
            await asyncio.sleep(3600)
        if reply.kind == "slow":
            timeout = request.extensions.get("timeout", {}).get("read")
            if timeout is not None and timeout < 0.5:
                raise httpx2.ReadTimeout("대역의 읽기 시간 초과", request=request)
            await asyncio.sleep(0.5)
        return httpx2.Response(200, json=_render(request.url.path, body, reply))


def _error_body(path: str, status: int) -> dict[str, Any]:
    message = f"대역 오류 {status}"
    if path.endswith("/messages"):
        return {"type": "error", "error": {"type": "api_error", "message": message}}
    return {"error": {"message": message, "type": "api_error", "code": None, "param": None}}


def _render(path: str, body: dict[str, Any], reply: Reply) -> dict[str, Any]:
    model = reply.model or body.get("model") or MODEL
    if path.endswith("/messages"):
        return _anthropic(body, reply, model)
    if path.endswith("/chat/completions"):
        return _chat(body, reply, model)
    if path.endswith("/responses"):
        return _responses(body, reply, model)
    raise AssertionError(f"대역이 모르는 경로: {path}")


def _forced_tool(body: dict[str, Any]) -> str | None:
    choice = body.get("tool_choice")
    tools = body.get("tools") or []
    if not tools or choice in (None, "auto", "none"):
        return None
    if isinstance(choice, dict) and choice.get("type") == "auto":
        return None
    first = tools[0]
    return first.get("name") or first.get("function", {}).get("name")


def _as_object(raw: str) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return {"raw_text": raw}


def _anthropic(body: dict[str, Any], reply: Reply, model: str) -> dict[str, Any]:
    tool = _forced_tool(body)
    stop_reason = {"refusal": "refusal", "truncated": reply.reason}.get(reply.kind, "end_turn")
    if reply.kind == "refusal":
        content: list[dict[str, Any]] = []
    elif tool and reply.kind != "truncated":
        content = [
            {"type": "tool_use", "id": "toolu_1", "name": tool, "input": _as_object(reply.text)}
        ]
        stop_reason = "tool_use"
    else:
        content = [{"type": "text", "text": reply.text}]
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": reply.input_tokens, "output_tokens": reply.output_tokens},
    }


def _chat(body: dict[str, Any], reply: Reply, model: str) -> dict[str, Any]:
    tool = _forced_tool(body)
    message: dict[str, Any] = {"role": "assistant", "content": reply.text, "refusal": None}
    finish_reason = "stop"
    if reply.kind == "refusal":
        message.update(content=None, refusal="거절합니다")
    elif reply.kind == "truncated":
        finish_reason = "length"
    elif tool:
        message.update(
            content=None,
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": tool, "arguments": reply.text},
                }
            ],
        )
        finish_reason = "tool_calls"
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [
            {"index": 0, "finish_reason": finish_reason, "logprobs": None, "message": message}
        ],
        "usage": {
            "prompt_tokens": reply.input_tokens,
            "completion_tokens": reply.output_tokens,
            "total_tokens": reply.input_tokens + reply.output_tokens,
        },
    }


def _responses(body: dict[str, Any], reply: Reply, model: str) -> dict[str, Any]:
    tool = _forced_tool(body)
    status = "completed"
    incomplete = None
    if reply.kind == "refusal":
        part: dict[str, Any] = {"type": "refusal", "refusal": "거절합니다"}
    else:
        part = {"type": "output_text", "text": reply.text, "annotations": []}
    output: list[dict[str, Any]] = [
        {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "status": "completed",
            "content": [part],
        }
    ]
    if reply.kind == "truncated":
        status = "incomplete"
        incomplete = {"reason": "max_output_tokens"}
        output[0]["status"] = "incomplete"
    elif tool and reply.kind != "refusal":
        output = [
            {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_1",
                "name": tool,
                "arguments": reply.text,
                "status": "completed",
            }
        ]
    return {
        "id": "resp_1",
        "object": "response",
        "created_at": 0,
        "model": model,
        "status": status,
        "incomplete_details": incomplete,
        "error": None,
        "output": output,
        "parallel_tool_calls": False,
        "tool_choice": "auto",
        "tools": [],
        "usage": {
            "input_tokens": reply.input_tokens,
            "output_tokens": reply.output_tokens,
            "total_tokens": reply.input_tokens + reply.output_tokens,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
    }


def client_module() -> Any:
    return importlib.import_module("app.ai.client")


def make_adapter(
    provider: str,
    wire: Wire,
    *,
    model: str = MODEL,
    api_key: str = "test-key",
    timeout_sec: float = 30,
    extra_prices: dict[str, tuple[float, float]] | None = None,
) -> Any:
    """계약의 생성자로 어댑터를 만든다. 가격은 입력 3 USD, 출력 15 USD."""
    model_price = client_module().ModelPrice
    if provider == "anthropic":
        adapter = importlib.import_module("app.ai.anthropic_client").AnthropicClient
        prices = {model: model_price(input=INPUT_PRICE, output=OUTPUT_PRICE)}
        for name, (input_price, output_price) in (extra_prices or {}).items():
            prices[name] = model_price(input=input_price, output=output_price)
        return adapter(
            api_key=api_key,
            model=model,
            prices=prices,
            timeout_sec=timeout_sec,
            http_client=wire.client(),
        )
    adapter = importlib.import_module("app.ai.openai_client").OpenAIClient
    return adapter(
        api_key=api_key,
        model=model,
        price=model_price(input=INPUT_PRICE, output=OUTPUT_PRICE),
        timeout_sec=timeout_sec,
        http_client=wire.client(),
    )


def user_messages(*contents: str) -> list[Any]:
    message = client_module().Message
    return [message(role="user", content=content) for content in contents]
