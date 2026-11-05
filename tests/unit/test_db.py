import pytest
from sqlalchemy import select, text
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


def test_wal_and_busy_timeout_are_applied(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'pragma.db'}", busy_timeout_ms=1234)

    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
        assert connection.exec_driver_sql("PRAGMA busy_timeout").scalar() == 1234

    engine.dispose()


@pytest.fixture
def factories(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'lock.db'}", busy_timeout_ms=50)
    Base.metadata.create_all(engine)
    yield make_session_factory(engine), make_session_factory(engine, write=True)
    engine.dispose()


def test_second_write_transaction_is_locked_out(factories):
    _, write_factory = factories

    with write_factory() as first, write_factory() as second:
        first.execute(text("SELECT 1"))

        with pytest.raises(OperationalError, match="locked"):
            second.execute(text("SELECT 1"))


def test_read_transaction_does_not_wait_for_writer_and_sees_last_commit(factories):
    read_factory, write_factory = factories
    with write_factory.begin() as setup:
        setup.add(Project(name="committed", goal="g"))

    with write_factory() as writer, read_factory() as reader:
        writer.add(Project(name="uncommitted", goal="g"))
        writer.flush()

        names = reader.scalars(select(Project.name)).all()

    assert names == ["committed"]


def test_read_transaction_does_not_block_writer(factories):
    read_factory, write_factory = factories

    with read_factory() as reader, write_factory() as writer:
        reader.scalars(select(Project)).all()

        writer.add(Project(name="p", goal="g"))
        writer.commit()
