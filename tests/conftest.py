import pytest
from sqlalchemy.orm import Session

from app.db import make_engine, make_session_factory
from app.models import Base, Phase, Project


@pytest.fixture
def session_factory(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    yield make_session_factory(engine)
    engine.dispose()


@pytest.fixture
def write_session_factory(session_factory):
    return make_session_factory(session_factory.kw["bind"], write=True)


@pytest.fixture
def session(write_session_factory):
    with write_session_factory() as session:
        yield session


def add_phase(session: Session, order: int = 1) -> Phase:
    project = Project(name="ros2-robot", goal="ROS2 자율주행 로봇 만들기")
    session.add(project)
    session.flush()
    phase = Phase(project_id=project.id, order=order, name="개발환경 구축")
    session.add(phase)
    session.flush()
    return phase
