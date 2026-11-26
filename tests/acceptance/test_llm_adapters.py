"""MVP 1-2 공개 계약: Anthropic, OpenAI 어댑터가 같은 LLMResult와 오류를 쓴다.

실제 API는 호출하지 않는다. `http_client`에 정해진 응답을 돌려주는 대역을 넣는다.
"""

from __future__ import annotations

import asyncio
import json
import math

import acceptance_llm_wire as w
import httpx2
import pytest
from pydantic import BaseModel

PROVIDERS = ["anthropic", "openai"]


class Answer(BaseModel):
    value: int
    label: str


def run(coro):
    return asyncio.run(coro)


def errors():
    return w.client_module()


async def _generate(provider, wire, **kwargs):
    adapter = w.make_adapter(provider, wire, **kwargs.pop("adapter", {}))
    return adapter, await adapter.generate(
        system=kwargs.pop("system", "너는 설계자다"),
        messages=w.user_messages(*kwargs.pop("prompts", ["목표를 설계하라"])),
        **kwargs,
    )


@pytest.mark.parametrize("provider", PROVIDERS)
def test_text_response_becomes_common_llm_result_with_cost(provider):
    wire = w.Wire(w.text("설계 초안", input_tokens=1000, output_tokens=500))
    adapter, result = run(_generate(provider, wire))
    assert adapter.provider == provider
    assert result.text == "설계 초안"
    assert result.parsed is None
    assert result.input_tokens == 1000
    assert result.output_tokens == 500
    # (1000 × 3 + 500 × 15) / 1,000,000
    assert math.isclose(result.cost_usd, 0.0105, rel_tol=1e-9)
    assert result.model == w.MODEL
    assert wire.calls == 1


@pytest.mark.parametrize("provider", PROVIDERS)
def test_result_model_is_the_model_that_actually_responded(provider):
    wire = w.Wire(w.text("ok", model="model-actual-2026", input_tokens=10, output_tokens=10))
    _, result = run(_generate(provider, wire))
    assert result.model == "model-actual-2026"


def test_anthropic_prices_by_the_model_that_actually_responded():
    wire = w.Wire(w.text("ok", model="model-other", input_tokens=1_000_000, output_tokens=0))
    _, result = run(
        _generate("anthropic", wire, adapter={"extra_prices": {"model-other": (1.0, 2.0)}})
    )
    assert result.model == "model-other"
    assert math.isclose(result.cost_usd, 1.0, rel_tol=1e-9)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_request_carries_model_system_prompt_max_tokens_and_key(provider):
    wire = w.Wire(w.text("ok"))
    run(
        _generate(
            provider,
            wire,
            system="시스템-지시-문구",
            prompts=["사용자-질문-문구"],
            max_tokens=1234,
            adapter={"api_key": "sk-test-77"},
        )
    )
    [body], [headers] = wire.requests, wire.headers
    dumped = json.dumps(body, ensure_ascii=False)
    assert body["model"] == w.MODEL
    assert "시스템-지시-문구" in dumped
    assert "사용자-질문-문구" in dumped
    limits = {body.get(k) for k in ("max_tokens", "max_completion_tokens", "max_output_tokens")}
    assert 1234 in limits
    # 어느 인증 헤더를 쓸지는 계약에 없다. 키가 요청에 실려 가는지만 본다.
    sent = {headers.get("x-api-key"), headers.get("authorization")}
    assert "sk-test-77" in sent or "Bearer sk-test-77" in sent, dict(headers)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_schema_response_is_parsed_into_the_schema(provider):
    wire = w.Wire(w.text('{"value": 7, "label": "일곱"}'))
    _, result = run(_generate(provider, wire, response_schema=Answer))
    assert isinstance(result.parsed, Answer)
    assert result.parsed == Answer(value=7, label="일곱")
    assert json.loads(result.text) == {"value": 7, "label": "일곱"}


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize(
    "reply", ['{"value": "x", "label": 1}', "이건 JSON이 아니다", '{"value": 1}'],
    ids=["wrong-types", "not-json", "missing-field"],
)  # fmt: skip
def test_schema_violation_is_llm_schema_error_with_usage(provider, reply):
    wire = w.Wire(w.text(reply, input_tokens=40, output_tokens=8))
    with pytest.raises(errors().LLMSchemaError) as caught:
        run(_generate(provider, wire, response_schema=Answer))
    error = caught.value
    assert isinstance(error, errors().LLMError)
    assert (error.input_tokens, error.output_tokens) == (40, 8)
    assert math.isclose(error.cost_usd, w.cost_of(40, 8), rel_tol=1e-9)
    assert error.model == w.MODEL
    assert wire.calls == 1


@pytest.mark.parametrize("provider", PROVIDERS)
def test_refusal_is_llm_refusal_error(provider):
    wire = w.Wire(w.refusal(input_tokens=30, output_tokens=2))
    with pytest.raises(errors().LLMRefusalError) as caught:
        run(_generate(provider, wire))
    assert isinstance(caught.value, errors().LLMError)
    assert (caught.value.input_tokens, caught.value.output_tokens) == (30, 2)
    assert wire.calls == 1


@pytest.mark.parametrize(
    ("provider", "reason"),
    [("anthropic", "max_tokens"), ("anthropic", "model_context_window_exceeded"),
     ("openai", "length")],
)  # fmt: skip
def test_truncation_is_llm_truncated_error(provider, reason):
    wire = w.Wire(w.truncated(reason=reason, input_tokens=50, output_tokens=4000))
    with pytest.raises(errors().LLMTruncatedError) as caught:
        run(_generate(provider, wire))
    assert isinstance(caught.value, errors().LLMError)
    assert caught.value.output_tokens == 4000
    assert wire.calls == 1


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("status", [429, 500, 502, 503, 529])
def test_rate_limit_and_server_errors_are_transient_and_not_retried_by_sdk(provider, status):
    wire = w.Wire(w.http_error(status))
    with pytest.raises(errors().LLMTransientError) as caught:
        run(_generate(provider, wire))
    assert isinstance(caught.value, errors().LLMError)
    assert caught.value.retry_after is None
    assert (caught.value.input_tokens, caught.value.output_tokens) == (0, 0)
    assert wire.calls == 1, "SDK 자체 재시도는 꺼져 있어야 한다"


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize(
    ("header", "expected"),
    [("7", 7.0), ("1.5", 1.5), ("0", None), ("-3", None), ("inf", None), ("nan", None),
     ("abc", None)],
)  # fmt: skip
def test_transient_error_reads_finite_positive_retry_after(provider, header, expected):
    wire = w.Wire(w.http_error(429, {"retry-after": header}))
    with pytest.raises(errors().LLMTransientError) as caught:
        run(_generate(provider, wire))
    assert caught.value.retry_after == expected
    assert wire.calls == 1


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("failure", [httpx2.ConnectError, httpx2.ReadTimeout])
def test_network_failure_is_transient(provider, failure):
    wire = w.Wire(w.network_error(failure))
    with pytest.raises(errors().LLMTransientError):
        run(_generate(provider, wire))
    assert wire.calls == 1


@pytest.mark.parametrize("provider", PROVIDERS)
def test_timeout_sec_limits_a_slow_response(provider):
    wire = w.Wire(w.slow("늦은 응답"))
    with pytest.raises(errors().LLMTransientError):
        run(_generate(provider, wire, adapter={"timeout_sec": 0.1}))
    _, result = run(_generate(provider, w.Wire(w.slow("늦은 응답")), adapter={"timeout_sec": 5}))
    assert result.text == "늦은 응답"


@pytest.mark.parametrize("provider", PROVIDERS)
def test_rejected_api_key_is_config_error(provider):
    wire = w.Wire(w.http_error(401))
    with pytest.raises(errors().LLMConfigError):
        run(_generate(provider, wire))


@pytest.mark.parametrize("provider", PROVIDERS)
def test_empty_api_key_is_config_error_without_sending_request(provider):
    wire = w.Wire(w.text("ok"))
    with pytest.raises(errors().LLMConfigError):
        run(_generate(provider, wire, adapter={"api_key": ""}))
    assert wire.calls == 0
