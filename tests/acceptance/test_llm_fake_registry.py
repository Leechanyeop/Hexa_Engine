"""MVP 1-2 공개 계약: FakeLLMClient와 모델 설정(load_model_config)."""

from __future__ import annotations

import asyncio
import importlib
import json
import math

import acceptance_llm_wire as w
import pytest
from pydantic import BaseModel


class Plan(BaseModel):
    steps: list[str]


def fake_class():
    return importlib.import_module("app.ai.fake").FakeLLMClient


def generate(client, **kwargs):
    return asyncio.run(client.generate(system="s", messages=w.user_messages("q"), **kwargs))


def test_fake_returns_responses_in_order_and_records_calls():
    fake = fake_class()(responses=["첫째", "둘째"])
    assert generate(fake).text == "첫째"
    assert generate(fake).text == "둘째"
    assert len(fake.calls) == 2


def test_fake_reports_configured_usage_and_model():
    fake = fake_class()(
        responses=["ok"], input_tokens=123, output_tokens=45, cost_usd=0.5, model="fake-model-x"
    )
    result = generate(fake)
    assert (result.input_tokens, result.output_tokens) == (123, 45)
    assert math.isclose(result.cost_usd, 0.5)
    assert result.model == "fake-model-x"


def test_fake_basemodel_response_is_text_and_parsed():
    fake = fake_class()(responses=[Plan(steps=["설치", "시험"])])
    result = generate(fake, response_schema=Plan)
    assert json.loads(result.text) == {"steps": ["설치", "시험"]}
    assert result.parsed == Plan(steps=["설치", "시험"])


def test_fake_raises_exception_items_as_is():
    boom = RuntimeError("대역 고장")
    fake = fake_class()(responses=[boom, "다음"])
    with pytest.raises(RuntimeError) as caught:
        generate(fake)
    assert caught.value is boom
    assert generate(fake).text == "다음"


VALID = """
[roles]
designer = "anthropic/model-a"
reviewer = "openai/model-b"

[prices."model-a"]
input = 3
output = 15.5
source = "https://example.invalid/pricing"
checked = "2026-11-01"
cache_read = 0.3

[prices."model-b"]
input = 0
output = 0.0
"""


def load(tmp_path, text):
    path = tmp_path / "models.toml"
    path.write_text(text)
    return importlib.import_module("app.ai.registry").load_model_config(path)


def test_load_model_config_reads_roles_and_prices(tmp_path):
    config = load(tmp_path, VALID)
    assert (config.roles["designer"].provider, config.roles["designer"].model) == (
        "anthropic", "model-a",
    )  # fmt: skip
    assert (config.roles["reviewer"].provider, config.roles["reviewer"].model) == (
        "openai", "model-b",
    )  # fmt: skip
    assert (config.prices["model-a"].input, config.prices["model-a"].output) == (3, 15.5)
    assert (config.prices["model-b"].input, config.prices["model-b"].output) == (0, 0)


BROKEN = {
    "role-without-slash": ('designer = "anthropic/model-a"', 'designer = "model-a"'),
    "role-not-string": ('designer = "anthropic/model-a"', "designer = 5"),
    "role-empty-model": ('designer = "anthropic/model-a"', 'designer = "anthropic/"'),
    "role-without-price": ('reviewer = "openai/model-b"', 'reviewer = "openai/model-c"'),
    "price-missing-input": ("input = 3\n", ""),
    "price-missing-output": ("output = 15.5\n", ""),
    "price-negative": ("input = 3\n", "input = -1\n"),
    "price-string": ("output = 15.5\n", 'output = "15.5"\n'),
    "price-bool": ("input = 3\n", "input = true\n"),
    "not-toml": ("[roles]", "[roles"),
}


@pytest.mark.parametrize("case", BROKEN)
def test_invalid_model_config_is_config_error(tmp_path, case):
    old, new = BROKEN[case]
    assert old in VALID
    with pytest.raises(w.client_module().LLMConfigError):
        load(tmp_path, VALID.replace(old, new, 1))


def test_missing_config_file_is_config_error(tmp_path):
    registry = importlib.import_module("app.ai.registry")
    with pytest.raises(w.client_module().LLMConfigError):
        registry.load_model_config(tmp_path / "no-such-models.toml")
