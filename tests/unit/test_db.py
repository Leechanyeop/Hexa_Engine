import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError

from app.db import make_engine, make_session_factory
from app.models import Base, Phase, Project, Task
from app.models.enums import TaskType
from tests.conftest import add_phase


def test_foreign_keys_are_enforced(session):
    session.add(Phase(project_id="missing", order=1, name="단계"))

    with pytest.raises(IntegrityError):
        session.flush()


def test_priority_range_is_enforced(session):
    phase = add_phase(session)
    session.add(
        Task(
            phase_id=phase.id,
            project_id=phase.project_id,
            code="T-0001",
            title="작업",
            type=TaskType.SETUP,
            priority=9,
        )
    )

    with pytest.raises(IntegrityError):
        session.flush()


def test_enums_are_stored_as_lowercase_values(session):
    project = Project(name="p", goal="g")
    session.add(project)
    session.flush()

    stored = session.execute(
        text("SELECT status FROM projects WHERE id = :id"), {"id": project.id}
    ).scalar_one()

    assert stored == "draft"


def test_id_and_timestamps_are_filled(session):
    project = Project(name="p", goal="g")
    session.add(project)
    session.flush()

    assert len(project.id) == 36
    assert project.created_at is not None
    assert project.updated_at is not None


def test_transactions_take_the_write_lock_up_front(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'lock.db'}", busy_timeout_sec=0.05)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)

    with factory() as first, factory() as second:
        first.execute(text("SELECT 1"))

        with pytest.raises(OperationalError, match="locked"):
            second.execute(text("SELECT 1"))

    engine.dispose()
