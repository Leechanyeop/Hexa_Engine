from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # env_ignore_empty: .env.example을 그대로 복사한 빈 값은 미설정으로 취급한다.
    model_config = SettingsConfigDict(env_file=".env", env_ignore_empty=True, extra="ignore")

    app_env: Literal["dev", "prod"] = "dev"
    api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    telegram_bot_token: SecretStr | None = None
    telegram_allowed_chat_id: int | None = None
    database_url: str = "sqlite:///data/aos.db"
    sqlite_busy_timeout_ms: int = 5000
    vault_path: Path = Path("vault-test")
    models_config_path: Path = Path("config/models.toml")
    prompt_log_dir: Path = Path("data/prompts")
    llm_timeout_sec: float = 120.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
