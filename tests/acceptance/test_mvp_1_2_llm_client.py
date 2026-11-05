"""MVP 1-2 LLMClient 인수 테스트.

근거: docs/design.md 10장 MVP 1-2 완료 조건, 4장 LLMClient 인터페이스, 9장 Directory Structure.
설계 문서에 어댑터와 FakeLLMClient의 생성자가 없으므로 인스턴스를 만들지 않고 클래스 정의만
확인한다. 따라서 실제 API, .env, API 키를 쓰지 않는다. 재시도, 파싱, 비용 계산, 호출 기록의 동작은
호출 방법이 설계 문서에 없어 여기서 검증하지 않는다.
"""

import importlib
import inspect

import pytest

CLIENT_CLASSES = [
    ("app.ai.client", "LLMClient"),
    ("app.ai.anthropic_client", "AnthropicClient"),
    ("app.ai.openai_client", "OpenAIClient"),
    ("app.ai.fake", "FakeLLMClient"),
]

IMPLEMENTATIONS = CLIENT_CLASSES[1:]

LLM_MODULES = ["app.ai.retry", "app.ai.logged", "app.services.ai_log_service"]

GENERATE_DEFAULTS = {
    "system": inspect.Parameter.empty,
    "messages": inspect.Parameter.empty,
    "response_schema": None,
    "max_tokens": 4000,
}


def _load(module, name):
    return getattr(importlib.import_module(module), name)


def _annotations(cls):
    merged = {}
    for klass in reversed(cls.__mro__):
        merged.update(vars(klass).get("__annotations__", {}))
    return merged


def test_llm_client_is_a_protocol_with_designed_members():
    llm_client = _load("app.ai.client", "LLMClient")

    assert getattr(llm_client, "_is_protocol", False)
    assert {"provider", "model"} <= set(_annotations(llm_client))
    assert callable(llm_client.generate)


def test_llm_result_has_designed_fields():
    llm_result = _load("app.ai.client", "LLMResult")

    fields = {"text", "parsed", "input_tokens", "output_tokens", "cost_usd"}
    assert fields <= set(_annotations(llm_result))


@pytest.mark.parametrize(("module", "name"), CLIENT_CLASSES)
def test_generate_is_async_with_designed_parameters(module, name):
    generate = _load(module, name).generate
    assert inspect.iscoroutinefunction(inspect.unwrap(generate))

    parameters = list(inspect.signature(generate).parameters.values())
    assert parameters[0].name == "self"
    designed = parameters[1 : 1 + len(GENERATE_DEFAULTS)]
    assert {p.name: p.default for p in designed} == GENERATE_DEFAULTS
    assert [p.name for p in designed] == list(GENERATE_DEFAULTS)
    # 설계에 없는 추가 인자가 있어도 LLMClient 호출 방식으로 부를 수 있어야 한다.
    for extra in parameters[1 + len(GENERATE_DEFAULTS) :]:
        assert extra.default is not inspect.Parameter.empty or extra.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ), extra.name


@pytest.mark.parametrize(("module", "name"), IMPLEMENTATIONS)
def test_generate_declares_llm_result_return_type(module, name):
    llm_result = _load("app.ai.client", "LLMResult")

    annotation = inspect.signature(_load(module, name).generate).return_annotation

    assert annotation is llm_result or annotation == "LLMResult"


@pytest.mark.parametrize("module", LLM_MODULES)
def test_designed_support_module_exists(module):
    importlib.import_module(module)
