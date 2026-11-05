"""MVP 1-1 데이터 모델 인수 테스트.

근거: docs/design.md 10장 MVP 1-1 완료 조건, 2장 Database ERD, 9장 Directory Structure.
task_service의 동작(상태 전이, 순환 검사, ready 자동 전환)은 설계 문서에 호출 방법이 없어
여기서 검증하지 않는다. 모듈이 있는지만 확인한다.
"""

import importlib
from decimal import Decimal
from enum import Enum

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

COMMON_COLUMNS = {"id", "created_at", "updated_at"}

DESIGN_COLUMNS = {
    "Project": {"name", "goal", "status", "vault_path", "current_design_id", "summary"},
    "Phase": {"project_id", "order", "name", "goal", "exit_criteria", "status"},
    "Task": {
        "phase_id",
        "project_id",
        "code",
        "title",
        "description",
        "type",
        "priority",
        "estimate_min",
        "actual_min",
        "due_date",
        "done_criteria",
        "status",
        "note_path",
        "executor",
        "assigned_agent_id",
    },
    "TaskDependency": {"task_id", "depends_on_id"},
    "TaskLog": {
        "task_id",
        "from_status",
        "to_status",
        "channel",
        "note",
        "failure_category",
        "failure_detail",
    },
    "Decision": {
        "project_id",
        "title",
        "context",
        "rationale",
        "status",
        "superseded_by",
        "source",
    },
    "DesignDoc": {"project_id", "version", "content", "review", "status", "pipeline_run_id"},
    "PipelineRun": {"project_id", "kind", "status", "rounds", "budget_tokens", "used_tokens"},
    "AICallLog": {
        "run_id",
        "step",
        "agent_run_id",
        "provider",
        "model",
        "prompt_hash",
        "input_tokens",
        "output_tokens",
        "cost_usd",
        "latency_ms",
        "error",
    },
    "Agent": {
        "key",
        "role",
        "prompt_path",
        "model_ref",
        "reviewer_ref",
        "tools",
        "memory_scope",
        "enabled",
    },
    "AgentRun": {
        "agent_id",
        "project_id",
        "task_id",
        "pipeline_run_id",
        "input_ref",
        "output_ref",
        "status",
        "verdict",
        "agent_version",
    },
}

MODEL_NAMES = sorted(DESIGN_COLUMNS)

DESIGN_FOREIGN_KEYS = [
    ("Project", "current_design_id", "DesignDoc"),
    ("Phase", "project_id", "Project"),
    ("Task", "phase_id", "Phase"),
    ("Task", "project_id", "Project"),
    ("Task", "assigned_agent_id", "Agent"),
    ("TaskDependency", "task_id", "Task"),
    ("TaskDependency", "depends_on_id", "Task"),
    ("TaskLog", "task_id", "Task"),
    ("Decision", "project_id", "Project"),
    ("Decision", "superseded_by", "Decision"),
    ("DesignDoc", "project_id", "Project"),
    ("DesignDoc", "pipeline_run_id", "PipelineRun"),
    ("PipelineRun", "project_id", "Project"),
    ("AICallLog", "run_id", "PipelineRun"),
    ("AICallLog", "agent_run_id", "AgentRun"),
    ("AgentRun", "agent_id", "Agent"),
    ("AgentRun", "project_id", "Project"),
    ("AgentRun", "task_id", "Task"),
    ("AgentRun", "pipeline_run_id", "PipelineRun"),
]

TASK_STATUSES = ["todo", "ready", "in_progress", "blocked", "done", "skipped"]

DESIGN_ENUMS = {
    ("Project", "status"): ["draft", "designing", "awaiting_approval", "active", "paused", "done"],
    ("Phase", "status"): ["pending", "active", "done"],
    ("Task", "type"): ["setup", "learn", "implement", "hardware", "document"],
    ("Task", "status"): TASK_STATUSES,
    ("Task", "executor"): ["ai", "human_learning", "human"],
    ("TaskLog", "from_status"): TASK_STATUSES,
    ("TaskLog", "to_status"): TASK_STATUSES,
    ("TaskLog", "channel"): ["telegram", "api", "scheduler"],
    ("TaskLog", "failure_category"): [
        "spec",
        "env",
        "bug",
        "design",
        "hardware",
        "knowledge",
        "other",
    ],
    ("Decision", "status"): ["proposed", "accepted", "superseded"],
    ("Decision", "source"): ["user", "ai_pipeline"],
    ("DesignDoc", "status"): ["draft", "approved", "rejected"],
    ("PipelineRun", "kind"): ["design", "revise"],
    ("PipelineRun", "status"): ["running", "done", "failed", "over_budget"],
    ("AICallLog", "step"): ["draft", "review", "revise"],
    ("AICallLog", "provider"): ["anthropic", "openai"],
    ("Agent", "memory_scope"): ["project", "task"],
    ("AgentRun", "status"): ["queued", "running", "submitted", "accepted", "rejected", "failed"],
}

ENUM_CASES = [
    (model, column, value) for (model, column), values in DESIGN_ENUMS.items() for value in values
]

# 설계 문서가 값이 없는 경우를 직접 말한 컬럼.
DESIGN_NULLABLE = [
    ("Project", "current_design_id"),  # 생성 시 status = draft, 확정된 설계안이 아직 없음
    ("Task", "actual_min"),  # 완료 시 입력
    ("Task", "due_date"),  # 선택
    ("Task", "assigned_agent_id"),  # ai 작업일 때만, MVP 2부터 사용
    ("Decision", "superseded_by"),  # 대체된 경우
    ("AICallLog", "agent_run_id"),  # nullable로 명시
    ("Agent", "reviewer_ref"),  # 없으면 null
]


def _normalize(value):
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Decimal):
        return float(value)
    return value


def _reload(engine, row):
    model = type(row)
    with Session(engine) as session:
        return session.execute(select(model).where(model.id == row.id)).scalar_one()


@pytest.mark.parametrize("name", MODEL_NAMES)
def test_model_class_is_defined_in_designed_module(models, name):
    assert models[name].__name__ == name


def test_models_map_to_exactly_eleven_tables(models):
    tables = {model.__table__.name for model in models.values()}
    assert len(tables) == 11
    assert set(models["Project"].metadata.tables) == tables


@pytest.mark.parametrize("name", MODEL_NAMES)
def test_model_has_all_designed_columns(models, name):
    columns = set(models[name].__table__.columns.keys())
    assert DESIGN_COLUMNS[name] | COMMON_COLUMNS <= columns


@pytest.mark.parametrize("name", MODEL_NAMES)
def test_model_id_is_uuid_string_primary_key(models, name):
    column = models[name].__table__.columns["id"]
    assert column.primary_key
    assert column.type.python_type is str


@pytest.mark.parametrize(("name", "column", "target"), DESIGN_FOREIGN_KEYS)
def test_model_foreign_key_targets_designed_table(models, name, column, target):
    foreign_keys = models[name].__table__.columns[column].foreign_keys
    assert {fk.column.table.name for fk in foreign_keys} == {models[target].__table__.name}


def test_first_migration_has_single_root_and_head(migration_script):
    _, script = migration_script
    assert len(script.get_bases()) == 1
    assert len(script.get_heads()) == 1


def test_migration_creates_exactly_the_model_tables(models, migrated_engine):
    tables = set(inspect(migrated_engine).get_table_names()) - {"alembic_version"}
    assert tables == {model.__table__.name for model in models.values()}


@pytest.mark.parametrize("name", MODEL_NAMES)
def test_migrated_columns_match_model(models, migrated_engine, name):
    table = models[name].__table__
    migrated = {column["name"] for column in inspect(migrated_engine).get_columns(table.name)}
    assert migrated == set(table.columns.keys())


@pytest.mark.parametrize(("name", "column", "target"), DESIGN_FOREIGN_KEYS)
def test_migrated_foreign_key_targets_designed_table(models, migrated_engine, name, column, target):
    foreign_keys = inspect(migrated_engine).get_foreign_keys(models[name].__table__.name)
    referred = {
        fk["referred_table"] for fk in foreign_keys if fk["constrained_columns"] == [column]
    }
    assert referred == {models[target].__table__.name}


@pytest.mark.parametrize("name", MODEL_NAMES)
def test_row_with_all_designed_columns_round_trips_through_migrated_schema(
    db_session, migrated_engine, rows, name
):
    row, values = rows.create_with_values(name)
    db_session.commit()

    loaded = _reload(migrated_engine, row)

    for column in DESIGN_COLUMNS[name] | {"id"}:
        assert _normalize(getattr(loaded, column)) == values[column], column


@pytest.mark.parametrize(("name", "column", "value"), ENUM_CASES)
def test_designed_enum_value_round_trips(db_session, migrated_engine, rows, name, column, value):
    row = rows.create(name, **{column: value})
    db_session.commit()

    assert _normalize(getattr(_reload(migrated_engine, row), column)) == value


@pytest.mark.parametrize(("name", "column"), DESIGN_NULLABLE)
def test_column_designed_as_optional_accepts_null(db_session, migrated_engine, rows, name, column):
    row = rows.create(name, **{column: None})
    db_session.commit()

    assert getattr(_reload(migrated_engine, row), column) is None


def test_task_dependency_pair_is_unique(db_session, rows):
    first = rows.create("TaskDependency")

    with pytest.raises(IntegrityError):
        rows.create("TaskDependency", task_id=first.task_id, depends_on_id=first.depends_on_id)
        db_session.commit()


def test_task_service_module_exists():
    importlib.import_module("app.services.task_service")
