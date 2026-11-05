import pytest
from pydantic import ValidationError

from app.config import Settings


@pytest.fixture(autouse=True)
def clear_env(monkeypatch):
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


def test_values_are_loaded_from_env_file(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("APP_ENV=prod\nTELEGRAM_ALLOWED_CHAT_ID=42\nVAULT_PATH=/vault\n")

    settings = Settings(_env_file=env_file)

    assert settings.app_env == "prod"
    assert settings.telegram_allowed_chat_id == 42
    assert str(settings.vault_path) == "/vault"


def test_blank_values_and_compose_only_keys_are_ignored(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("TELEGRAM_ALLOWED_CHAT_ID=\nANTHROPIC_API_KEY=\nAOS_PORT=8020\n")

    settings = Settings(_env_file=env_file)

    assert settings.telegram_allowed_chat_id is None
    assert settings.anthropic_api_key is None


def test_invalid_app_env_is_rejected():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, app_env="staging")


def test_secrets_are_masked_in_repr():
    settings = Settings(_env_file=None, anthropic_api_key="sk-secret")

    assert "sk-secret" not in repr(settings)
