import pytest

from app.models import PipelineRun
from app.models.enums import PipelineKind
from tests.conftest import add_phase


@pytest.fixture
def run_id(write_session_factory):
    with write_session_factory.begin() as session:
        phase = add_phase(session)
        run = PipelineRun(
            project_id=phase.project_id, kind=PipelineKind.DESIGN, budget_tokens=60_000
        )
        session.add(run)
    return run.id
