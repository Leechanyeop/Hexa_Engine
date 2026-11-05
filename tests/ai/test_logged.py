import asyncio
import json

import pytest
from pydantic import BaseModel
from sqlalchemy import select

from app.ai.client import LLMRefusalError, LLMTransientError, Message
from app.ai.fake import FakeLLMClient
from app.ai.logged import LoggedLLMClient
from app.ai.retry import RetryingLLMClient
from app.models import AICallLog, Project
from app.models.enums import PipelineStep

MESSAGES = [Message(role="user", content="목표: 로봇")]


class Sample(BaseModel):
    name: str


@pytest.fixture
def logged(write_session_factory, tmp_path, run_id):
    def build(inner, **kwargs):
        return LoggedLLMClient(
            inner,
            write_session_factory,
            tmp_path / "prompts",
            run_id=run_id,
            step=kwargs.pop("step", PipelineStep.DRAFT),
            **kwargs,
        )

    return build


def calls(session_factory):
    with session_factory() as session:
        return session.scalars(select(AICallLog).order_by(AICallLog.created_at)).all()


def test_success_is_logged(logged, session_factory, run_id):
    client = logged(FakeLLMClient(['{"name": "a"}']), step=PipelineStep.REVIEW)

    asyncio.run(client.generate("시스템", MESSAGES, Sample))

    [call] = calls(session_factory)
    assert call.run_id == run_id
    assert call.agent_run_id is None
    assert call.step == PipelineStep.REVIEW
    assert (call.provider, call.model) == ("fake", "fake-model")
    assert (call.input_tokens, call.output_tokens, call.cost_usd) == (100, 50, 0.001)
    assert call.latency_ms >= 0
    assert call.error is None


def test_prompt_text_goes_to_file_and_only_hash_to_db(logged, session_factory, tmp_path):
    client = logged(FakeLLMClient(["글"]))

    asyncio.run(client.generate("시스템 원문", MESSAGES))

    [call] = calls(session_factory)
    assert len(call.prompt_hash) == 64
    saved = json.loads((tmp_path / "prompts" / f"{call.prompt_hash}.json").read_text())
    assert saved["system"] == "시스템 원문"
    assert saved["messages"] == [{"role": "user", "content": "목표: 로봇"}]


def test_failure_with_usage_is_logged_and_reraised(logged, session_factory):
    error = LLMRefusalError(
        "거절", input_tokens=7, output_tokens=3, cost_usd=0.5, model="served-model"
    )
    client = logged(FakeLLMClient([error]))

    with pytest.raises(LLMRefusalError):
        asyncio.run(client.generate("시스템", MESSAGES))

    [call] = calls(session_factory)
    assert (call.input_tokens, call.output_tokens, call.cost_usd) == (7, 3, 0.5)
    assert call.model == "served-model"
    assert "LLMRefusalError" in call.error


def test_schema_failure_keeps_spent_tokens(logged, session_factory):
    client = logged(FakeLLMClient(["JSON 아님"]))

    with pytest.raises(Exception, match="스키마"):
        asyncio.run(client.generate("시스템", MESSAGES, Sample))

    [call] = calls(session_factory)
    assert call.input_tokens == 100
    assert call.cost_usd == 0.001
    assert "LLMSchemaError" in call.error


def test_every_retry_attempt_is_logged(logged, session_factory):
    async def no_sleep(_delay):
        pass

    inner = FakeLLMClient([LLMTransientError("429"), "JSON 아님", '{"name": "a"}'])
    client = RetryingLLMClient(logged(inner), sleep=no_sleep)

    asyncio.run(client.generate("시스템", MESSAGES, Sample))

    logs = calls(session_factory)
    assert len(logs) == 3
    assert ["LLMTransientError" in (c.error or "") for c in logs] == [True, False, False]
    assert ["LLMSchemaError" in (c.error or "") for c in logs] == [False, True, False]
    assert sum(c.input_tokens for c in logs) == 200


def test_no_transaction_is_open_during_llm_call(logged, write_session_factory):
    """호출 도중 다른 쓰기가 잠금 대기 없이 커밋되어야 한다."""

    class WritesDuringCall(FakeLLMClient):
        async def generate(self, *args, **kwargs):
            with write_session_factory.begin() as session:
                session.add(Project(name="동시 쓰기", goal="g"))
            return await super().generate(*args, **kwargs)

    client = logged(WritesDuringCall(["글"]))

    asyncio.run(client.generate("시스템", MESSAGES))

    with write_session_factory() as session:
        names = session.scalars(select(Project.name)).all()
    assert "동시 쓰기" in names
