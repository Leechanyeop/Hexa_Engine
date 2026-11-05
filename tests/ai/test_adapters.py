import asyncio
import json

import httpx2
import pytest
from pydantic import BaseModel

from app.ai.anthropic_client import FALLBACK_BETA, AnthropicClient
from app.ai.client import (
    LLMError,
    LLMRefusalError,
    LLMResult,
    LLMSchemaError,
    LLMTransientError,
    LLMTruncatedError,
    Message,
    ModelPrice,
)
from app.ai.openai_client import OpenAIClient

MESSAGES = [Message(role="user", content="목표")]
PRICES = {"test-model": ModelPrice(input=4.0, output=20.0), "backup": ModelPrice(5.0, 25.0)}
GOOD = '{"name": "a", "count": 1}'


class Sample(BaseModel):
    name: str
    count: int


class Recorder:
    def __init__(self, status=200, body=None, headers=None, error=None):
        self.status, self.body, self.headers, self.error = status, body, headers, error
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        if self.error:
            raise self.error
        return httpx2.Response(self.status, json=self.body, headers=self.headers)

    @property
    def payload(self):
        return json.loads(self.requests[-1].content)


def http_client(recorder):
    return httpx2.AsyncClient(transport=httpx2.MockTransport(recorder))


def anthropic_body(text=GOOD, stop_reason="end_turn", usage=None, model="test-model", **extra):
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [
            {"type": "thinking", "thinking": "", "signature": "s"},
            {"type": "text", "text": text},
        ],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": usage or {"input_tokens": 1000, "output_tokens": 500},
        **extra,
    }


def openai_body(text=GOOD, status="completed", model="test-model", content=None, **extra):
    return {
        "id": "resp_1",
        "object": "response",
        "created_at": 1,
        "model": model,
        "status": status,
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "output": [
            {
                "type": "message",
                "id": "m1",
                "role": "assistant",
                "status": "completed",
                "content": content or [{"type": "output_text", "text": text, "annotations": []}],
            }
        ],
        "usage": {
            "input_tokens": 1000,
            "output_tokens": 500,
            "total_tokens": 1500,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
        **extra,
    }


def anthropic_client(recorder, **kwargs):
    return AnthropicClient(
        api_key="k",
        model="test-model",
        prices=PRICES,
        timeout_sec=120,
        http_client=http_client(recorder),
        **kwargs,
    )


def openai_client(recorder):
    return OpenAIClient(
        api_key="k",
        model="test-model",
        price=PRICES["test-model"],
        timeout_sec=120,
        http_client=http_client(recorder),
    )


def call(client, schema=Sample, max_tokens=4000):
    return asyncio.run(client.generate("시스템", MESSAGES, schema, max_tokens))


@pytest.mark.parametrize(
    "build, body", [(anthropic_client, anthropic_body()), (openai_client, openai_body())]
)
def test_both_adapters_return_the_same_result(build, body):
    result = call(build(Recorder(body=body)))

    assert result == LLMResult(
        text=GOOD,
        parsed=Sample(name="a", count=1),
        input_tokens=1000,
        output_tokens=500,
        cost_usd=pytest.approx(0.014),
        model="test-model",
    )


def test_anthropic_request_shape():
    recorder = Recorder(body=anthropic_body())

    call(anthropic_client(recorder, effort="high", fallbacks="default"), max_tokens=1234)

    payload = recorder.payload
    assert payload["model"] == "test-model"
    assert payload["system"] == "시스템"
    assert payload["messages"] == [{"role": "user", "content": "목표"}]
    assert payload["max_tokens"] == 1234
    assert payload["thinking"] == {"type": "adaptive"}
    assert payload["fallbacks"] == "default"
    assert payload["output_config"]["effort"] == "high"
    assert payload["output_config"]["format"]["type"] == "json_schema"
    assert payload["output_config"]["format"]["schema"]["additionalProperties"] is False
    assert FALLBACK_BETA in recorder.requests[-1].headers["anthropic-beta"]


def test_anthropic_omits_optional_settings():
    recorder = Recorder(body=anthropic_body(text="글"))

    result = call(anthropic_client(recorder), schema=None)

    assert result.parsed is None
    assert "output_config" not in recorder.payload
    assert "fallbacks" not in recorder.payload
    assert "anthropic-beta" not in recorder.requests[-1].headers


def test_openai_request_shape():
    recorder = Recorder(body=openai_body())

    call(openai_client(recorder), max_tokens=1234)

    payload = recorder.payload
    assert payload["instructions"] == "시스템"
    assert payload["input"] == [{"role": "user", "content": "목표"}]
    assert payload["max_output_tokens"] == 1234
    assert payload["store"] is False
    text_format = payload["text"]["format"]
    assert (text_format["type"], text_format["name"], text_format["strict"]) == (
        "json_schema",
        "Sample",
        True,
    )
    assert set(text_format["schema"]["required"]) == {"name", "count"}


def test_anthropic_fallback_sums_attempts_at_each_model_price():
    usage = {
        "input_tokens": 1000,
        "output_tokens": 500,
        "iterations": [
            {"type": "message", "input_tokens": 200, "output_tokens": 100, "model": "test-model"},
            {
                "type": "fallback_message",
                "input_tokens": 1000,
                "output_tokens": 500,
                "model": "backup",
            },
        ],
    }
    body = anthropic_body(usage=usage, model="backup")

    result = call(anthropic_client(Recorder(body=body), fallbacks="default"))

    assert (result.input_tokens, result.output_tokens) == (1200, 600)
    assert result.model == "backup"
    assert result.cost_usd == pytest.approx(0.0028 + 0.0175)
    assert [(item.model, item.input_tokens) for item in result.attempts] == [
        ("test-model", 200),
        ("backup", 1000),
    ]


def test_anthropic_unknown_fallback_price_is_estimated(caplog):
    usage = {
        "input_tokens": 1000,
        "output_tokens": 500,
        "iterations": [
            {
                "type": "fallback_message",
                "input_tokens": 1000,
                "output_tokens": 500,
                "model": "unlisted",
            },
        ],
    }

    result = call(anthropic_client(Recorder(body=anthropic_body(usage=usage, model="unlisted"))))

    assert result.cost_usd == pytest.approx(0.014)
    assert "unlisted" in caplog.text


@pytest.mark.parametrize(
    "build, body",
    [
        (anthropic_client, anthropic_body(text="JSON 아님")),
        (openai_client, openai_body(text="JSON 아님")),
    ],
)
def test_schema_failure_keeps_usage(build, body):
    with pytest.raises(LLMSchemaError) as caught:
        call(build(Recorder(body=body)))

    assert caught.value.input_tokens == 1000
    assert caught.value.cost_usd == pytest.approx(0.014)
    assert caught.value.model == "test-model"


def test_anthropic_refusal():
    body = anthropic_body(
        stop_reason="refusal", stop_details={"type": "refusal", "category": "cyber"}
    )

    with pytest.raises(LLMRefusalError, match="cyber") as caught:
        call(anthropic_client(Recorder(body=body)))

    assert caught.value.input_tokens == 1000


def test_openai_refusal():
    body = openai_body(content=[{"type": "refusal", "refusal": "불가"}])

    with pytest.raises(LLMRefusalError, match="불가"):
        call(openai_client(Recorder(body=body)))


def test_openai_content_filter_is_refusal():
    body = openai_body(status="incomplete", incomplete_details={"reason": "content_filter"})

    with pytest.raises(LLMRefusalError):
        call(openai_client(Recorder(body=body)))


@pytest.mark.parametrize(
    "build, body",
    [
        (anthropic_client, anthropic_body(stop_reason="max_tokens")),
        (
            openai_client,
            openai_body(status="incomplete", incomplete_details={"reason": "max_output_tokens"}),
        ),
    ],
)
def test_truncation_is_reported_with_usage(build, body):
    with pytest.raises(LLMTruncatedError) as caught:
        call(build(Recorder(body=body)))

    assert caught.value.output_tokens == 500


def test_openai_failed_status():
    body = openai_body(status="failed", error={"code": "server_error", "message": "터짐"})

    with pytest.raises(LLMError, match="터짐"):
        call(openai_client(Recorder(body=body)))


@pytest.mark.parametrize("build", [anthropic_client, openai_client])
class TestErrorMapping:
    ERROR = {"type": "error", "error": {"type": "x", "message": "오류"}}

    def test_rate_limit_is_transient_with_retry_after(self, build):
        recorder = Recorder(status=429, body=self.ERROR, headers={"retry-after": "7"})

        with pytest.raises(LLMTransientError) as caught:
            call(build(recorder))

        assert caught.value.retry_after == 7.0
        assert len(recorder.requests) == 1

    @pytest.mark.parametrize("status", [500, 503, 529])
    def test_server_errors_are_transient(self, build, status):
        recorder = Recorder(status=status, body=self.ERROR)

        with pytest.raises(LLMTransientError):
            call(build(recorder))

        assert len(recorder.requests) == 1

    @pytest.mark.parametrize("status", [400, 401, 403, 404])
    def test_client_errors_are_permanent(self, build, status):
        with pytest.raises(LLMError) as caught:
            call(build(Recorder(status=status, body=self.ERROR)))

        assert not isinstance(caught.value, LLMTransientError)

    @pytest.mark.parametrize(
        "error", [httpx2.ConnectError("끊김"), httpx2.ReadTimeout("시간 초과")]
    )
    def test_network_errors_are_transient(self, build, error):
        recorder = Recorder(error=error)

        with pytest.raises(LLMTransientError):
            call(build(recorder))

        assert len(recorder.requests) == 1
