import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from app.models import Base

EXPECTED_TABLES = {
    "agent_runs",
    "agents",
    "ai_call_logs",
    "decisions",
    "design_docs",
    "phases",
    "pipeline_runs",
    "projects",
    "task_dependencies",
    "task_logs",
    "tasks",
}


@pytest.fixture
def alembic_config(tmp_path):
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", f"sqlite:///{tmp_path / 'nested' / 'migrate.db'}")
    return config


def inspect_database(config):
    engine = create_engine(config.get_main_option("sqlalchemy.url"))
    return inspect(engine)


def test_upgrade_creates_all_tables(alembic_config):
    command.upgrade(alembic_config, "head")

    tables = set(inspect_database(alembic_config).get_table_names())

    assert tables - {"alembic_version"} == EXPECTED_TABLES
    assert EXPECTED_TABLES == set(Base.metadata.tables)


def test_models_match_migrations(alembic_config):
    command.upgrade(alembic_config, "head")

    command.check(alembic_config)


def test_circular_foreign_key_between_project_and_design_doc_exists(alembic_config):
    command.upgrade(alembic_config, "head")

    foreign_keys = inspect_database(alembic_config).get_foreign_keys("projects")

    assert [(fk["constrained_columns"], fk["referred_table"]) for fk in foreign_keys] == [
        (["current_design_id"], "design_docs")
    ]


def test_downgrade_removes_all_tables(alembic_config):
    command.upgrade(alembic_config, "head")

    command.downgrade(alembic_config, "base")

    assert set(inspect_database(alembic_config).get_table_names()) == {"alembic_version"}


def test_attempt_migration_keeps_existing_rows_and_downgrades(alembic_config):
    command.upgrade(alembic_config, "314c8f912cf4")
    engine = create_engine(alembic_config.get_main_option("sqlalchemy.url"))
    now = "2026-11-05 00:00:00"
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO projects (id, name, goal, status, created_at, updated_at) "
            "VALUES ('p', 'n', 'g', 'active', ?, ?)",
            (now, now),
        )
        connection.exec_driver_sql(
            "INSERT INTO pipeline_runs (id, project_id, kind, status, rounds, budget_tokens, "
            "used_tokens, created_at, updated_at) "
            "VALUES ('r', 'p', 'design', 'running', 0, 1, 0, ?, ?)",
            (now, now),
        )
        connection.exec_driver_sql(
            "INSERT INTO ai_call_logs (id, run_id, step, provider, model, prompt_hash, "
            "input_tokens, output_tokens, cost_usd, created_at, updated_at) "
            "VALUES ('a', 'r', 'draft', 'x', 'm', 'h', 1, 1, 0.0, ?, ?)",
            (now, now),
        )

    command.upgrade(alembic_config, "head")
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT attempt FROM ai_call_logs").scalar_one() == 1

    command.downgrade(alembic_config, "314c8f912cf4")
    assert "attempt" not in {
        column["name"] for column in inspect(engine).get_columns("ai_call_logs")
    }
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT count(*) FROM ai_call_logs").scalar_one() == 1
    engine.dispose()
