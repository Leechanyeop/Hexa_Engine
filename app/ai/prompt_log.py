import hashlib
import json
import os
import tempfile
from pathlib import Path

from pydantic import BaseModel

from app.ai.client import Message


def save_prompt(
    directory: Path,
    *,
    provider: str,
    model: str,
    system: str,
    messages: list[Message],
    response_schema: type[BaseModel] | None,
    max_tokens: int,
) -> str:
    """프롬프트 원문을 파일로 남기고 해시를 돌려준다. DB에는 해시만 저장한다."""
    payload = json.dumps(
        {
            "provider": provider,
            "model": model,
            "system": system,
            "messages": [message.model_dump() for message in messages],
            "response_schema": response_schema.__name__ if response_schema else None,
            "max_tokens": max_tokens,
        },
        ensure_ascii=False,
        sort_keys=True,
        indent=2,
    )
    prompt_hash = hashlib.sha256(payload.encode()).hexdigest()
    path = directory / f"{prompt_hash}.json"
    if not path.exists():
        directory.mkdir(parents=True, exist_ok=True)
        descriptor, temp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(payload)
        os.replace(temp_path, path)
    return prompt_hash
