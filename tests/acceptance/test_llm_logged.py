"""MVP 1-2 공개 계약: 모든 호출이 시도마다 AICallLog 한 행으로 남는다."""

from __future__ import annotations

import asyncio
import importlib
import json
import math
import uuid

import acceptance_llm_wire as w
import pytest
from acceptance_support import plain
from pydantic import BaseModel


class Answer(BaseModel):
    value: int


async def _no_wait(_seconds: float) -> None:
    return None


@pytest.fixture
def run_id(db):
    project = db.add(
        "Project", name="llm", goal="g", status="designing",
        vault_path=f"01_Projects/{uuid.uuid4()}",
    )  # fmt: skip
    return db.add(
        "PipelineRun", project_id=project, kind="design", status="running", rounds=0,
        budget_tokens=60000, used_tokens=0,
    )  # fmt: skip


@pytest.fixture
def logged(db, run_id, tmp_path):
    """LoggedLLMClient를 계약의 생성자로 만든다. retry=True면 RetryingLLMClient로 감싼다."""
    app_db = importlib.import_module("app.db")
    step_enum = importlib.import_module("app.models.enums").PipelineStep
    factory = app_db.make_session_factory(app_db.make_engine(db.url), write=True)
    prompt_dir = tmp_path / "prompts"

    def make(inner, *, step="draft", retry=False, agent_run_id=None):
        cls = importlib.import_module("app.ai.logged").LoggedLLMClient
        client = cls(
            inner, factory, prompt_dir, run_id=run_id, step=step_enum(step),
            agent_run_id=agent_run_id,
        )  # fmt: skip
        if retry:
            client = importlib.import_module("app.ai.retry").RetryingLLMClient(
                client, sleep=_no_wait
            )
        return client

    make.prompt_dir = prompt_dir
    return make


def rows(db, run_id):
    from sqlalchemy import select

    log = importlib.import_module("app.models").AICallLog
    with db.session() as session:
        found = session.scalars(
            select(log).where(log.run_id == run_id).order_by(log.created_at, log.attempt)
        ).all()
        return [
            {
                "attempt": r.attempt, "model": r.model, "provider": plain(r.provider),
                "error": r.error, "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens, "cost_usd": r.cost_usd,
                "step": plain(r.step), "agent_run_id": r.agent_run_id,
                "prompt_hash": r.prompt_hash, "latency_ms": r.latency_ms,
            }
            for r in found
        ]  # fmt: skip


def generate(client, **kwargs):
    return asyncio.run(
        client.generate(
            system=kwargs.pop("system", "설계 시스템 지시"),
            messages=w.user_messages(kwargs.pop("prompt", "로봇 설계해줘")),
            **kwargs,
        )
    )


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
def test_successful_call_leaves_one_row_and_saves_prompt(db, run_id, logged, provider):
    wire = w.Wire(w.text("초안", model="model-actual", input_tokens=1000, output_tokens=500))
    result = generate(logged(w.make_adapter(provider, wire), step="review"),
                      system="고유-시스템-문구", prompt="고유-사용자-문구")  # fmt: skip
    assert result.text == "초안"
    [row] = rows(db, run_id)
    assert row["attempt"] == 1
    assert row["error"] is None
    assert row["provider"] == provider
    assert row["model"] == "model-actual"
    assert row["step"] == "review"
    assert (row["input_tokens"], row["output_tokens"]) == (1000, 500)
    assert math.isclose(row["cost_usd"], result.cost_usd, rel_tol=1e-9)
    assert row["agent_run_id"] is None
    saved = logged.prompt_dir / f"{row['prompt_hash']}.json"
    assert saved.is_file()
    content = json.dumps(json.loads(saved.read_text()), ensure_ascii=False)
    assert "고유-시스템-문구" in content
    assert "고유-사용자-문구" in content


def test_transient_retries_leave_one_row_per_attempt(db, run_id, logged):
    wire = w.Wire(
        w.http_error(503), w.network_error(),
        w.text("ok", model="model-actual", input_tokens=20, output_tokens=5),
    )  # fmt: skip
    generate(logged(w.make_adapter("anthropic", wire), retry=True))
    found = rows(db, run_id)
    assert [r["attempt"] for r in found] == [1, 2, 3]
    assert [r["error"] is None for r in found] == [False, False, True]
    assert all(r["error"].strip() for r in found[:2])
    # 응답이 없는 시도는 요청한 모델과 사용량 0.
    assert [r["model"] for r in found] == [w.MODEL, w.MODEL, "model-actual"]
    assert [(r["input_tokens"], r["output_tokens"]) for r in found] == [(0, 0), (0, 0), (20, 5)]
    assert [r["cost_usd"] for r in found[:2]] == [0, 0]


def test_four_transient_failures_leave_four_error_rows(db, run_id, logged):
    wire = w.Wire(w.http_error(429))
    with pytest.raises(w.client_module().LLMTransientError):
        generate(logged(w.make_adapter("openai", wire), retry=True))
    found = rows(db, run_id)
    assert [r["attempt"] for r in found] == [1, 2, 3, 4]
    assert all(r["error"] for r in found)


def test_schema_retry_shares_attempt_numbers_and_keeps_usage_of_failed_attempt(
    db, run_id, logged
):
    wire = w.Wire(
        w.text("JSON 아님", input_tokens=40, output_tokens=8),
        w.text('{"value": 1}', input_tokens=45, output_tokens=6),
    )
    result = generate(logged(w.make_adapter("anthropic", wire), retry=True),
                      response_schema=Answer)  # fmt: skip
    assert result.parsed == Answer(value=1)
    first, second = rows(db, run_id)
    assert (first["attempt"], second["attempt"]) == (1, 2)
    assert first["error"] and second["error"] is None
    assert (first["input_tokens"], first["output_tokens"]) == (40, 8)
    assert math.isclose(first["cost_usd"], w.cost_of(40, 8), rel_tol=1e-9)
    assert (second["input_tokens"], second["output_tokens"]) == (45, 6)


def test_transient_and_schema_retries_use_one_numbering(db, run_id, logged):
    wire = w.Wire(w.http_error(500), w.text("JSON 아님"), w.text('{"value": 2}'))
    generate(logged(w.make_adapter("openai", wire), retry=True), response_schema=Answer)
    assert [r["attempt"] for r in rows(db, run_id)] == [1, 2, 3]


def test_next_generate_call_starts_again_at_attempt_one(db, run_id, logged):
    wire = w.Wire(w.http_error(503), w.text("a"), w.text("b"))
    client = logged(w.make_adapter("anthropic", wire), retry=True)
    generate(client)
    generate(client)
    assert [r["attempt"] for r in rows(db, run_id)] == [1, 2, 1]


def test_refusal_row_keeps_error_and_usage(db, run_id, logged):
    wire = w.Wire(w.refusal(input_tokens=30, output_tokens=2))
    with pytest.raises(w.client_module().LLMRefusalError):
        generate(logged(w.make_adapter("anthropic", wire), retry=True))
    [row] = rows(db, run_id)
    assert row["error"]
    assert (row["input_tokens"], row["output_tokens"]) == (30, 2)


def test_unexpected_exception_is_logged_with_zero_usage_and_reraised(db, run_id, logged):
    fake = importlib.import_module("app.ai.fake").FakeLLMClient(
        responses=[RuntimeError("예상 밖 고장")], input_tokens=99, output_tokens=99, cost_usd=1.0
    )
    with pytest.raises(RuntimeError, match="예상 밖 고장"):
        generate(logged(fake))
    [row] = rows(db, run_id)
    assert row["error"]
    assert (row["input_tokens"], row["output_tokens"], row["cost_usd"]) == (0, 0, 0)


def test_cancelled_call_is_logged_as_cancelled(db, run_id, logged):
    wire = w.Wire(w.hang())
    client = logged(w.make_adapter("anthropic", wire))

    async def scenario():
        task = asyncio.create_task(
            client.generate(system="s", messages=w.user_messages("q"))
        )
        for _ in range(500):
            if wire.calls:
                break
            await asyncio.sleep(0.01)
        assert wire.calls == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    [row] = rows(db, run_id)
    assert row["error"] == "cancelled"
    assert (row["input_tokens"], row["output_tokens"], row["cost_usd"]) == (0, 0, 0)


def test_agent_run_id_is_recorded(db, run_id, logged):
    project = db.read("PipelineRun", run_id, ["project_id"])["project_id"]
    agent = db.add(
        "Agent", key=f"planner-{uuid.uuid4()}", role="r", prompt_path="p.md", model_ref="designer",
        tools=[], memory_scope="project", enabled=True,
    )  # fmt: skip
    agent_run = db.add(
        "AgentRun", agent_id=agent, project_id=project, pipeline_run_id=run_id, status="running",
        agent_version="v-test",
    )
    generate(logged(w.make_adapter("anthropic", w.Wire(w.text("ok"))), agent_run_id=agent_run))
    [row] = rows(db, run_id)
    assert row["agent_run_id"] == agent_run
