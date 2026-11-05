import asyncio
import re
import tomllib
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select

from app.ai.anthropic_client import AnthropicClient
from app.ai.client import LLMConfigError, Message, ModelPrice
from app.ai.fake import FakeLLMClient
from app.ai.openai_client import OpenAIClient
from app.ai.registry import LLMRegistry, ModelConfig, RoleModel, load_model_config
from app.ai.retry import RetryingLLMClient
from app.config import Settings
from app.models import AICallLog
from app.models.enums import PipelineStep

ROOT = Path(__file__).resolve().parents[2]


def test_every_price_records_source_date_and_cache_prices():
    raw = tomllib.loads((ROOT / "config" / "models.toml").read_text(encoding="utf-8"))
    for price in raw["prices"].values():
        assert price["source"].startswith("https://")
        date.fromisoformat(price["checked_at"])
        assert price["cache_read"] > 0
        assert any(key.startswith("cache_write_") for key in price)


def write_config(tmp_path, text):
    path = tmp_path / "models.toml"
    path.write_text(text)
    return path


def test_project_config_is_valid():
    config = load_model_config(ROOT / "config" / "models.toml")

    assert config.roles["designer"].provider == "anthropic"
    assert config.roles["reviewer"].provider == "openai"
    assert all(price.input > 0 and price.output > 0 for price in config.prices.values())


def test_model_names_are_not_hardcoded_in_code():
    pattern = re.compile(r"(claude-[a-z]+-\d|gpt-\d)")
    offenders = [p for p in (ROOT / "app").rglob("*.py") if pattern.search(p.read_text())]

    assert offenders == []


@pytest.mark.parametrize(
    "text, message",
    [
        ('[roles]\ndesigner = "no-slash"\n', "형식"),
        ('[roles]\ndesigner = "unknown/m"\n', "형식"),
        ('[roles]\ndesigner = "anthropic/m"\n', "가격"),
        ("[roles\n", "읽을 수 없습니다"),
    ],
)
def test_invalid_config_is_rejected(tmp_path, text, message):
    with pytest.raises(LLMConfigError, match=message):
        load_model_config(write_config(tmp_path, text))


def test_missing_config_file_is_rejected(tmp_path):
    with pytest.raises(LLMConfigError):
        load_model_config(tmp_path / "없음.toml")


@pytest.fixture
def registry(write_session_factory, tmp_path):
    def build(**keys):
        return LLMRegistry(
            settings=Settings(_env_file=None, prompt_log_dir=tmp_path, **keys),
            config=ModelConfig(
                roles={
                    "designer": RoleModel("anthropic", "a-model"),
                    "reviewer": RoleModel("openai", "o-model"),
                },
                prices={"a-model": ModelPrice(1, 2), "o-model": ModelPrice(3, 4)},
            ),
            write_session_factory=write_session_factory,
        )

    return build


def test_registry_maps_roles_to_adapters(registry, run_id):
    llm = registry(anthropic_api_key="a", openai_api_key="o")

    designer = llm.client("designer", run_id=run_id, step=PipelineStep.DRAFT)
    reviewer = llm.client("reviewer", run_id=run_id, step=PipelineStep.REVIEW)

    assert isinstance(designer, RetryingLLMClient)
    assert (designer.provider, designer.model) == ("anthropic", "a-model")
    assert (reviewer.provider, reviewer.model) == ("openai", "o-model")
    assert isinstance(llm._adapter("designer"), AnthropicClient)
    assert isinstance(llm._adapter("reviewer"), OpenAIClient)
    assert llm._adapter("designer") is llm._adapter("designer")
    asyncio.run(llm.aclose())


def test_missing_api_key_is_reported(registry, run_id):
    with pytest.raises(LLMConfigError, match="ANTHROPIC_API_KEY"):
        registry().client("designer", run_id=run_id, step=PipelineStep.DRAFT)


def test_unknown_role_is_reported(registry, run_id):
    with pytest.raises(LLMConfigError, match="없는 역할"):
        registry().client("none", run_id=run_id, step=PipelineStep.DRAFT)


def test_client_from_registry_logs_every_call(registry, run_id, session_factory):
    llm = registry()
    llm._adapters["designer"] = FakeLLMClient(["글"])
    client = llm.client("designer", run_id=run_id, step=PipelineStep.DRAFT, agent_run_id=None)

    result = asyncio.run(client.generate("시스템", [Message(role="user", content="목표")]))

    assert result.text == "글"
    with session_factory() as session:
        [call] = session.scalars(select(AICallLog)).all()
    assert (call.run_id, call.step) == (run_id, PipelineStep.DRAFT)
