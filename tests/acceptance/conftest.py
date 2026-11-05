"""MVP 1-1, 1-2 인수 테스트 공용 픽스처.

docs/design.md에 적힌 경로와 이름만 사용한다.
- 모델 위치와 컬럼명: 2장 Database ERD, 9장 Directory Structure
- 마이그레이션 위치: 9장 `migrations/`

마이그레이션은 env.py를 거치지 않고 임시 SQLite에 직접 적용한다. 설계 문서에 DB URL 설정 이름이
없어서, 테스트가 개발 DB(data/aos.db)를 건드리지 않도록 하는 유일한 방법이기 때문이다.
"""

import importlib
import uuid
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

REPO_ROOT = Path(__file__).resolve().parents[2]

MODEL_MODULES = {
    "Project": "app.models.project",
    "Phase": "app.models.project",
    "Task": "app.models.task",
    "TaskDependency": "app.models.task",
    "TaskLog": "app.models.task",
    "Decision": "app.models.decision",
    "DesignDoc": "app.models.decision",
    "PipelineRun": "app.models.ai_log",
    "AICallLog": "app.models.ai_log",
    "Agent": "app.models.agent",
    "AgentRun": "app.models.agent",
}


@pytest.fixture
def models():
    """설계 문서 9장의 모듈에서 11개 모델 클래스를 이름으로 가져온다."""
    return {
        name: getattr(importlib.import_module(module), name)
        for name, module in MODEL_MODULES.items()
    }


@pytest.fixture
def migration_script():
    config = Config()
    config.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    return config, ScriptDirectory.from_config(config)


@pytest.fixture
def migrated_engine(tmp_path, migration_script):
    """빈 임시 SQLite에 `migrations/`의 head까지 적용한 엔진."""
    config, script = migration_script
    engine = create_engine(f"sqlite:///{tmp_path / 'acceptance.db'}")

    def upgrade(rev, context):
        return script._upgrade_revs("head", rev)

    with engine.begin() as connection:
        with EnvironmentContext(config, script, fn=upgrade, destination_rev="head") as env:
            env.configure(connection=connection)
            with env.begin_transaction():
                env.run_migrations()

    yield engine
    engine.dispose()


class RowFactory:
    """2장의 컬럼을 모두 채워 행을 만든다. 부모 행은 필요할 때 함께 만든다."""

    def __init__(self, session, models):
        self.session = session
        self.models = models
        self._serial = 0
        self._agent_id = None

    def _next_serial(self):
        # 설계 문서에 없는 유일 제약이 있어도 표본 행끼리 충돌하지 않게 값을 다르게 둔다.
        self._serial += 1
        return self._serial

    def _shared_agent_id(self):
        if self._agent_id is None:
            self._agent_id = self._id("Agent")
        return self._agent_id

    def create_with_values(self, name, **overrides):
        """행을 만들고 (행, 넣은 값)을 돌려준다. 값에는 공통 컬럼과 2장의 컬럼이 모두 들어 있다."""
        now = datetime.now(UTC)
        values = {"id": str(uuid.uuid4()), "created_at": now, "updated_at": now}
        values.update(getattr(self, f"_{name}")())
        values.update(overrides)
        row = self.models[name](**values)
        self.session.add(row)
        self.session.flush()
        return row, values

    def create(self, name, **overrides):
        return self.create_with_values(name, **overrides)[0]

    def _id(self, name):
        return self.create(name).id

    def _Project(self):
        serial = self._next_serial()
        return {
            "name": f"ROS2 로봇 {serial}",
            "goal": "ROS2 자율주행 로봇 만들기",
            "status": "draft",
            "vault_path": f"01_Projects/ros2-robot-{serial}",
            "current_design_id": None,
            "summary": "요약",
        }

    def _Phase(self):
        return {
            "project_id": self._id("Project"),
            "order": 1,
            "name": "개발환경 구축",
            "goal": "단계 목표",
            "exit_criteria": "단계 완료 기준",
            "status": "pending",
        }

    def _Task(self):
        phase = self.create("Phase")
        return {
            "phase_id": phase.id,
            "project_id": phase.project_id,
            "code": f"T-{self._next_serial():04d}",
            "title": "ROS2 Publisher",
            "description": "설명",
            "type": "implement",
            "priority": 2,
            "estimate_min": 60,
            "actual_min": 55,
            "due_date": date(2026, 11, 10),
            "done_criteria": {"kind": "command", "check": "ros2 --version"},
            "status": "todo",
            "note_path": "01_Projects/ros2-robot/Tasks/T-0012 ROS2 Publisher.md",
            "executor": "human_learning",
            "assigned_agent_id": self._shared_agent_id(),
        }

    def _TaskDependency(self):
        return {"task_id": self._id("Task"), "depends_on_id": self._id("Task")}

    def _TaskLog(self):
        return {
            "task_id": self._id("Task"),
            "from_status": "todo",
            "to_status": "ready",
            "channel": "api",
            "note": "메모",
            "failure_category": "env",
            "failure_detail": "원인 설명",
        }

    def _Decision(self):
        return {
            "project_id": self._id("Project"),
            "title": "Humble 사용",
            "context": "배경",
            "rationale": "이유",
            "status": "accepted",
            "superseded_by": None,
            "source": "user",
        }

    def _DesignDoc(self):
        run = self.create("PipelineRun")
        return {
            "project_id": run.project_id,
            "version": 1,
            "content": {"overview": "개요", "phases": []},
            "review": {"verdict": "approve", "issues": []},
            "status": "draft",
            "pipeline_run_id": run.id,
        }

    def _PipelineRun(self):
        return {
            "project_id": self._id("Project"),
            "kind": "design",
            "status": "running",
            "rounds": 1,
            "budget_tokens": 60000,
            "used_tokens": 1200,
        }

    def _AICallLog(self):
        agent_run = self.create("AgentRun")
        return {
            "run_id": agent_run.pipeline_run_id,
            "step": "draft",
            "agent_run_id": agent_run.id,
            "provider": "anthropic",
            "model": "fake-model",
            "prompt_hash": "abc123",
            "input_tokens": 100,
            "output_tokens": 50,
            "cost_usd": 0.25,
            "latency_ms": 1500,
            "error": "timeout",
        }

    def _Agent(self):
        return {
            "key": "planner",
            "role": "설계 초안 작성",
            "prompt_path": "app/agents/prompts/planner.md",
            "model_ref": "designer",
            "reviewer_ref": "reviewer",
            "tools": ["read_context", "submit_design"],
            "memory_scope": "project",
            "enabled": True,
        }

    def _AgentRun(self):
        task = self.create("Task")
        return {
            "agent_id": self._shared_agent_id(),
            "project_id": task.project_id,
            "task_id": task.id,
            "pipeline_run_id": self.create("PipelineRun", project_id=task.project_id).id,
            "input_ref": "context-pack.json",
            "output_ref": "design.json",
            "status": "queued",
            "verdict": {"tests": "passed"},
            "agent_version": "abc123",
        }


@pytest.fixture
def db_session(migrated_engine):
    with Session(migrated_engine) as session:
        yield session


@pytest.fixture
def rows(db_session, models):
    return RowFactory(db_session, models)
