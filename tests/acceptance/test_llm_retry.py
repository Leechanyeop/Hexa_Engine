"""MVP 1-2 공개 계약: RetryingLLMClient의 재시도 횟수와 대기."""

from __future__ import annotations

import asyncio
import importlib

import acceptance_llm_wire as w
import pytest
from pydantic import BaseModel


class Answer(BaseModel):
    value: int


def errors():
    return w.client_module()


class Sleeps:
    """RetryingLLMClient에 넘기는 비동기 sleep. 실제로 기다리지 않고 요청값만 모은다."""

    def __init__(self) -> None:
        self.values: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.values.append(seconds)


def retrying(provider: str, wire: w.Wire, sleeps: Sleeps):
    inner = w.make_adapter(provider, wire)
    cls = importlib.import_module("app.ai.retry").RetryingLLMClient
    return cls(inner, sleep=sleeps)


def generate(client, **kwargs):
    return asyncio.run(
        client.generate(system="s", messages=w.user_messages("질문"), **kwargs)
    )


PROVIDERS = ["anthropic", "openai"]


@pytest.mark.parametrize("provider", PROVIDERS)
def test_transient_errors_are_called_at_most_four_times_with_growing_backoff(provider):
    wire, sleeps = w.Wire(w.http_error(503)), Sleeps()
    with pytest.raises(errors().LLMTransientError):
        generate(retrying(provider, wire, sleeps))
    assert wire.calls == 4
    assert len(sleeps.values) == 3
    assert all(0 < value <= 120 for value in sleeps.values)
    assert sleeps.values[0] < sleeps.values[1] < sleeps.values[2], sleeps.values


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("failures", [1, 2, 3])
def test_success_after_transient_errors_returns_result(provider, failures):
    script = [w.http_error(500)] * failures + [w.text("성공", input_tokens=11, output_tokens=3)]
    wire, sleeps = w.Wire(*script), Sleeps()
    result = generate(retrying(provider, wire, sleeps))
    assert result.text == "성공"
    assert (result.input_tokens, result.output_tokens) == (11, 3)
    assert wire.calls == failures + 1
    assert len(sleeps.values) == failures


@pytest.mark.parametrize("provider", PROVIDERS)
def test_network_errors_are_retried(provider):
    wire, sleeps = w.Wire(w.network_error(), w.network_error(), w.text("ok")), Sleeps()
    assert generate(retrying(provider, wire, sleeps)).text == "ok"
    assert wire.calls == 3


@pytest.mark.parametrize("provider", PROVIDERS)
def test_longer_retry_after_is_followed(provider):
    wire, sleeps = w.Wire(w.http_error(429, {"retry-after": "100"}), w.text("ok")), Sleeps()
    assert generate(retrying(provider, wire, sleeps)).text == "ok"
    assert sleeps.values == [100]


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("status", [429, 503])
def test_retry_after_wait_is_capped_at_120_seconds(provider, status):
    wire = w.Wire(w.http_error(status, {"retry-after": "100000"}), w.text("ok"))
    sleeps = Sleeps()
    assert generate(retrying(provider, wire, sleeps)).text == "ok"
    assert sleeps.values == [120]


@pytest.mark.parametrize("provider", PROVIDERS)
def test_schema_failure_is_requested_again_once(provider):
    wire, sleeps = w.Wire(w.text("JSON 아님"), w.text('{"value": 3}')), Sleeps()
    result = generate(retrying(provider, wire, sleeps), response_schema=Answer)
    assert result.parsed == Answer(value=3)
    assert wire.calls == 2


@pytest.mark.parametrize("provider", PROVIDERS)
def test_two_schema_failures_fail_after_two_calls(provider):
    wire, sleeps = w.Wire(w.text("JSON 아님")), Sleeps()
    with pytest.raises(errors().LLMSchemaError):
        generate(retrying(provider, wire, sleeps), response_schema=Answer)
    assert wire.calls == 2


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize(
    ("reply", "error"),
    [(w.refusal(), "LLMRefusalError"), (w.truncated(), "LLMTruncatedError"),
     (w.http_error(401), "LLMConfigError")],
    ids=["refusal", "truncated", "config"],
)  # fmt: skip
def test_refusal_truncation_and_config_errors_are_not_retried(provider, reply, error):
    wire, sleeps = w.Wire(reply, w.text("두 번째는 성공")), Sleeps()
    with pytest.raises(getattr(errors(), error)):
        generate(retrying(provider, wire, sleeps))
    assert wire.calls == 1
    assert sleeps.values == []


@pytest.mark.parametrize("provider", PROVIDERS)
def test_transient_then_schema_failure_then_success(provider):
    wire = w.Wire(w.http_error(503), w.text("JSON 아님"), w.text('{"value": 9}'))
    result = generate(retrying(provider, wire, Sleeps()), response_schema=Answer)
    assert result.parsed == Answer(value=9)
    assert wire.calls == 3


def test_each_generate_call_gets_a_fresh_retry_budget():
    script = [w.http_error(503)] * 3 + [w.text("1")] + [w.http_error(503)] * 3 + [w.text("2")]
    wire, sleeps = w.Wire(*script), Sleeps()
    client = retrying("anthropic", wire, sleeps)
    assert generate(client).text == "1"
    assert generate(client).text == "2"
    assert wire.calls == 8
