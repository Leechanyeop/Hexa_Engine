import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings, get_settings
from app.db import get_session, get_write_session
from app.main import create_app
from app.models import TaskDependency, TaskLog
from app.models.enums import TaskLogChannel, TaskStatus, TaskType
from app.services import task_service
from tests.conftest import add_phase

API_KEY = "test-key"
HEADERS = {"X-API-Key": API_KEY}


@pytest.fixture
def client(session_factory, write_session_factory):
    def override_session():
        with session_factory() as session:
            yield session

    app = create_app()

    def override_write_session():
        with write_session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    app.dependency_overrides[get_write_session] = override_write_session
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None, api_key=API_KEY)
    return TestClient(app)


@pytest.fixture
def chain(write_session_factory):
    """first → second 순서의 작업 두 개. first는 ready, second는 todo."""
    with write_session_factory.begin() as session:
        phase = add_phase(session)
        first = task_service.create_task(session, phase, title="설치", type=TaskType.SETUP)
        second = task_service.create_task(session, phase, title="실습", type=TaskType.LEARN)
        task_service.add_dependency(session, second.id, first.id, TaskLogChannel.API)
        task_service.promote_ready_tasks(session, phase.project_id, TaskLogChannel.API)
    return first.id, second.id


def test_start_with_unfinished_prerequisite_returns_409(client, chain):
    _, second = chain

    response = client.post(f"/api/v1/tasks/{second}/start", headers=HEADERS)

    assert response.status_code == 409
    body = response.json()
    assert body["data"] is None
    assert "T-0001" in body["error"]


def test_dependency_cycle_returns_409_and_stores_nothing(client, chain, session_factory):
    first, second = chain

    response = client.post(
        f"/api/v1/tasks/{first}/dependencies", json={"depends_on_id": second}, headers=HEADERS
    )

    assert response.status_code == 409
    with session_factory() as session:
        assert len(session.scalars(select(TaskDependency)).all()) == 1


def test_start_complete_flow_promotes_successor(client, chain):
    first, second = chain

    started = client.post(f"/api/v1/tasks/{first}/start", headers=HEADERS)
    assert started.status_code == 200
    assert started.json()["data"]["status"] == "in_progress"

    completed = client.post(
        f"/api/v1/tasks/{first}/complete",
        json={"actual_min": 30, "note": "설치 확인"},
        headers=HEADERS,
    )
    assert completed.json()["data"]["status"] == "done"
    assert completed.json()["data"]["actual_min"] == 30

    assert client.post(f"/api/v1/tasks/{second}/start", headers=HEADERS).status_code == 200


def test_changes_are_committed_and_logged_with_api_channel(client, chain, session_factory):
    first, _ = chain

    client.post(f"/api/v1/tasks/{first}/start", headers=HEADERS)

    with session_factory() as session:
        log = session.scalars(
            select(TaskLog).where(
                TaskLog.task_id == first, TaskLog.to_status == TaskStatus.IN_PROGRESS
            )
        ).one()
    assert log.channel == TaskLogChannel.API


def test_block_records_reason(client, chain, session_factory):
    first, _ = chain

    response = client.post(
        f"/api/v1/tasks/{first}/block",
        json={"reason": "LiDAR 미도착", "failure_category": "hardware"},
        headers=HEADERS,
    )

    assert response.json()["data"]["status"] == "blocked"
    with session_factory() as session:
        log = session.scalars(select(TaskLog).where(TaskLog.to_status == TaskStatus.BLOCKED)).one()
    assert log.failure_detail == "LiDAR 미도착"


def test_unknown_task_returns_404(client):
    response = client.post("/api/v1/tasks/missing/start", headers=HEADERS)

    assert response.status_code == 404
    assert response.json()["data"] is None


def test_invalid_body_uses_common_envelope(client, chain):
    first, _ = chain

    response = client.post(f"/api/v1/tasks/{first}/block", json={}, headers=HEADERS)

    assert response.status_code == 422
    assert response.json()["data"] is None
    assert "reason" in response.json()["error"]


@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong"}])
def test_missing_or_wrong_api_key_returns_401(client, chain, headers):
    first, _ = chain

    response = client.post(f"/api/v1/tasks/{first}/start", headers=headers)

    assert response.status_code == 401
    assert response.json()["data"] is None


def test_server_without_api_key_rejects_requests(client, chain):
    first, _ = chain
    client.app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None)

    response = client.post(f"/api/v1/tasks/{first}/start", headers=HEADERS)

    assert response.status_code == 401


def test_health_does_not_require_api_key(client):
    assert client.get("/api/v1/health").status_code == 200


def test_skip_requires_confirming_affected_tasks(client, chain):
    first, second = chain

    preview = client.get(f"/api/v1/tasks/{first}/skip-preview", headers=HEADERS)

    assert preview.status_code == 200
    assert [
        (item["id"], item["code"], item["status"], item["will_become_ready"])
        for item in preview.json()["data"]
    ] == [(second, "T-0002", "todo", True)]

    unconfirmed = client.post(
        f"/api/v1/tasks/{first}/skip", json={"confirmed_affected_ids": []}, headers=HEADERS
    )
    assert unconfirmed.status_code == 409
    assert "T-0002" in unconfirmed.json()["error"]

    skipped = client.post(
        f"/api/v1/tasks/{first}/skip",
        json={
            "confirmed_affected_ids": [second],
            "confirmed_ready_ids": [second],
            "note": "이미 설치됨",
        },
        headers=HEADERS,
    )
    assert skipped.status_code == 200
    assert skipped.json()["data"]["status"] == "skipped"
    assert client.post(f"/api/v1/tasks/{second}/start", headers=HEADERS).status_code == 200


def test_skip_without_confirmation_field_is_rejected(client, chain):
    first, _ = chain

    response = client.post(f"/api/v1/tasks/{first}/skip", json={}, headers=HEADERS)

    assert response.status_code == 422


def test_adding_unfinished_prerequisite_to_in_progress_task_returns_409(
    client, write_session_factory
):
    with write_session_factory.begin() as session:
        phase = add_phase(session)
        running = task_service.create_task(session, phase, title="실행", type=TaskType.SETUP)
        other = task_service.create_task(session, phase, title="기타", type=TaskType.SETUP)
        task_service.promote_ready_tasks(session, phase.project_id, TaskLogChannel.API)
    client.post(f"/api/v1/tasks/{running.id}/start", headers=HEADERS)

    response = client.post(
        f"/api/v1/tasks/{running.id}/dependencies",
        json={"depends_on_id": other.id},
        headers=HEADERS,
    )

    assert response.status_code == 409
    assert "진행 중" in response.json()["error"]
