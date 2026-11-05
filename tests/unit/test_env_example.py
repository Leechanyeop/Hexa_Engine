from pathlib import Path

from app.config import Settings

ENV_EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"
SECRET_KEYS = ("API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "TELEGRAM_BOT_TOKEN")


def read_env_example() -> dict[str, str]:
    lines = ENV_EXAMPLE.read_text().splitlines()
    pairs = (line.split("=", 1) for line in lines if line and not line.startswith("#"))
    return dict(pairs)


def test_env_example_covers_every_setting():
    assert {name.upper() for name in Settings.model_fields} <= read_env_example().keys()


def test_env_example_has_no_secret_values():
    values = read_env_example()
    assert all(values[key] == "" for key in SECRET_KEYS)
