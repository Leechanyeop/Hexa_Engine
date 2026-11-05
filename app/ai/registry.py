import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import SecretStr
from sqlalchemy.orm import Session, sessionmaker

from app.ai.anthropic_client import AnthropicClient
from app.ai.client import LLMClient, LLMConfigError, ModelPrice
from app.ai.logged import LoggedLLMClient
from app.ai.openai_client import OpenAIClient
from app.ai.retry import RetryingLLMClient
from app.config import Settings
from app.models.enums import PipelineStep

SUPPORTED_PROVIDERS = ("anthropic", "openai")


@dataclass(frozen=True)
class RoleModel:
    provider: str
    model: str


@dataclass(frozen=True)
class ModelConfig:
    roles: dict[str, RoleModel]
    prices: dict[str, ModelPrice]
    anthropic_effort: str | None = None
    anthropic_fallbacks: str | None = None


def load_model_config(path: Path) -> ModelConfig:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise LLMConfigError(f"모델 설정을 읽을 수 없습니다: {path}: {exc}") from exc

    roles: dict[str, RoleModel] = {}
    for role, target in raw.get("roles", {}).items():
        if not isinstance(target, str):
            raise LLMConfigError(f"역할 {role}의 값이 '제공사/모델' 형식이 아닙니다: {target}")
        provider, separator, model = target.partition("/")
        if not separator or not model or provider not in SUPPORTED_PROVIDERS:
            raise LLMConfigError(f"역할 {role}의 값이 '제공사/모델' 형식이 아닙니다: {target}")
        roles[role] = RoleModel(provider, model)

    prices = {model: _parse_price(model, price) for model, price in raw.get("prices", {}).items()}
    for role, target in roles.items():
        if target.model not in prices:
            raise LLMConfigError(f"역할 {role}의 모델 {target.model} 가격이 없습니다")

    anthropic_options = raw.get("anthropic", {})
    return ModelConfig(
        roles=roles,
        prices=prices,
        anthropic_effort=anthropic_options.get("effort"),
        anthropic_fallbacks=anthropic_options.get("fallbacks"),
    )


def _parse_price(model: str, price: object) -> ModelPrice:
    values = [price.get(key) for key in ("input", "output")] if isinstance(price, dict) else [None]
    # bool은 int의 하위 타입이라 따로 거른다.
    if len(values) != 2 or not all(
        isinstance(value, int | float) and not isinstance(value, bool) and value >= 0
        for value in values
    ):
        raise LLMConfigError(f"모델 {model}의 가격은 0 이상의 숫자 input, output이어야 합니다")
    return ModelPrice(input=values[0], output=values[1])


@dataclass
class LLMRegistry:
    """역할 이름으로 클라이언트를 만든다. 어댑터는 역할별로 하나를 재사용한다."""

    settings: Settings
    config: ModelConfig
    write_session_factory: sessionmaker[Session]
    _adapters: dict[str, AnthropicClient | OpenAIClient] = field(default_factory=dict)

    def client(
        self,
        role: str,
        *,
        run_id: str,
        step: PipelineStep,
        agent_run_id: str | None = None,
    ) -> LLMClient:
        """재시도가 로그 바깥에 있어 재시도한 호출도 시도마다 AICallLog에 남는다."""
        logged = LoggedLLMClient(
            self._adapter(role),
            self.write_session_factory,
            self.settings.prompt_log_dir,
            run_id=run_id,
            step=step,
            agent_run_id=agent_run_id,
        )
        return RetryingLLMClient(logged)

    async def aclose(self) -> None:
        for adapter in self._adapters.values():
            await adapter.aclose()
        self._adapters.clear()

    def _adapter(self, role: str) -> AnthropicClient | OpenAIClient:
        if role not in self._adapters:
            self._adapters[role] = self._create_adapter(role)
        return self._adapters[role]

    def _create_adapter(self, role: str) -> AnthropicClient | OpenAIClient:
        target = self.config.roles.get(role)
        if target is None:
            raise LLMConfigError(f"설정에 없는 역할입니다: {role}")
        if target.provider == "anthropic":
            return AnthropicClient(
                api_key=_require_key(self.settings.anthropic_api_key, "ANTHROPIC_API_KEY"),
                model=target.model,
                prices=self.config.prices,
                timeout_sec=self.settings.llm_timeout_sec,
                effort=self.config.anthropic_effort,
                fallbacks=self.config.anthropic_fallbacks,
            )
        return OpenAIClient(
            api_key=_require_key(self.settings.openai_api_key, "OPENAI_API_KEY"),
            model=target.model,
            price=self.config.prices[target.model],
            timeout_sec=self.settings.llm_timeout_sec,
        )


def _require_key(key: SecretStr | None, name: str) -> str:
    if key is None:
        raise LLMConfigError(f"{name}가 설정되지 않았습니다")
    return key.get_secret_value()
