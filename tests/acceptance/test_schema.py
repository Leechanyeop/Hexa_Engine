"""MVP 1-1 완료 조건: 11개 테이블 모델과 첫 Alembic 마이그레이션 (design.md 2장).

`alembic upgrade head`로 만든 DB에 2장의 컬럼을 모두 넣고 그대로 읽히는지 본다.
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
from acceptance_support import Db, migrate, plain, sqlite_url

TABLES = [
    "Project", "Phase", "Task", "TaskDependency", "Decision", "DesignDoc",
    "PipelineRun", "AICallLog", "TaskLog", "Agent", "AgentRun",
]  # fmt: skip


def _fill(db):
    """11개 테이블에 한 행씩 넣고 (모델, id, 넣은 값)을 돌려준다."""
    rows: dict[str, tuple[str, dict]] = {}

    def add(model, /, **values):
        rows[model] = (db.add(model, **values), values)
        return rows[model][0]

    project = add(
        "Project", name="ROS2 로봇", goal="자율주행", status="active",
        vault_path=f"01_Projects/{uuid.uuid4()}", summary="요약",
    )  # fmt: skip
    phase = add(
        "Phase", project_id=project, order=1, name="개발환경 구축", goal="목표",
        exit_criteria="ros2 실행", status="active",
    )  # fmt: skip
    agent = add(
        "Agent", key="planner", role="설계", prompt_path="app/agents/prompts/planner.md",
        model_ref="designer", reviewer_ref="reviewer", tools=["read_context", "submit_design"],
        memory_scope="project", enabled=True,
    )  # fmt: skip
    first = db.add(
        "Task", project_id=project, phase_id=phase, code="T-9001", title="선행",
        type="setup", status="done",
    )  # fmt: skip
    task = add(
        "Task", phase_id=phase, project_id=project, code="T-9002", title="ROS2 설치",
        description="설명", type="learn", priority=2, estimate_min=60, actual_min=75,
        due_date=dt.date(2026, 12, 1), done_criteria={"kind": "command", "check": "ros2 --version"},
        status="ready", note_path="01_Projects/x/T-9002.md", executor="human_learning",
        assigned_agent_id=agent,
    )  # fmt: skip
    add("TaskDependency", task_id=task, depends_on_id=first)
    run = add(
        "PipelineRun", project_id=project, kind="design", status="over_budget", rounds=2,
        budget_tokens=60000, used_tokens=61234,
    )  # fmt: skip
    add(
        "DesignDoc", project_id=project, version=1, content={"overview": "개요", "phases": [1]},
        review={"verdict": "revise"}, status="approved", pipeline_run_id=run,
    )  # fmt: skip
    decision = db.add(
        "Decision", project_id=project, title="옛 결정", context="c", rationale="r",
        status="superseded", source="user",
    )  # fmt: skip
    add(
        "Decision", project_id=project, title="ROS2 Jazzy 사용", context="배경",
        rationale="이유", status="accepted", superseded_by=decision, source="ai_pipeline",
    )  # fmt: skip
    agent_run = add(
        "AgentRun", agent_id=agent, project_id=project, task_id=task, pipeline_run_id=run,
        input_ref="ctx.json", output_ref="draft.json", status="submitted",
        verdict={"tests": "pass"}, agent_version="abc123",
    )  # fmt: skip
    add(
        "AICallLog", run_id=run, step="review", agent_run_id=agent_run, attempt=2,
        provider="openai", model="m-reviewer", prompt_hash="f" * 64, input_tokens=1200,
        output_tokens=300, cost_usd=0.0123, latency_ms=850, error="timeout",
    )  # fmt: skip
    add(
        "TaskLog", task_id=task, from_status="in_progress", to_status="blocked",
        channel="telegram", note="메모", failure_category="hardware", failure_detail="모터 고장",
    )  # fmt: skip
    return rows


@pytest.fixture
def db(tmp_path):
    """테스트마다 `alembic upgrade head`로 새로 만든 DB."""
    url = sqlite_url(tmp_path / "schema.db")
    migrate(url)
    handle = Db(url)
    yield handle
    handle.engine.dispose()


@pytest.mark.parametrize("table", TABLES)
def test_every_documented_column_round_trips_through_migrated_schema(db, table):
    row_id, values = _fill(db)[table]
    stored = db.read(table, row_id, [*values, "id", "created_at", "updated_at"])
    for column, value in values.items():
        assert stored[column] == plain(value), column
    assert isinstance(stored["id"], str) and uuid.UUID(stored["id"])
    assert stored["created_at"] is not None
    assert stored["updated_at"] is not None


def test_dependency_pair_is_unique(db):
    from sqlalchemy.exc import IntegrityError

    rows = _fill(db)
    task_id, values = rows["TaskDependency"][1]["task_id"], rows["TaskDependency"][1]
    with pytest.raises(IntegrityError):
        db.add("TaskDependency", task_id=task_id, depends_on_id=values["depends_on_id"])
