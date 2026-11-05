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
