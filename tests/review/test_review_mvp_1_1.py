"""리뷰(L3): MVP 1-1 task_service와 작업 API의 결함.

기준 조항
- docs/design.md 2장 TaskDependency, 3장 Tasks 표
- docs/design.md 3장 공통 규칙 "응답은 {data, error} 형식으로 통일"
- docs/decisions.md "진행 중 작업에 미완료 선행 작업을 추가할 수 없다"
  (이유: 상태와 의존성 불일치 방지)
- docs/decisions.md "skipped를 선행 완료로 인정하고 건너뛰기 전에 확인받는다"
  (이유: 뒤 작업이 의도치 않게 열리는 것 방지)
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.config import Settings, get_settings
from app.db import get_session, get_write_session, make_engine, make_session_factory
from app.main import create_app
from app.models import Base
from app.models.enums import TaskLogChannel, TaskStatus, TaskType
from app.schemas.api import TaskCompleteIn
from app.services import task_service
from tests.conftest import add_phase

API_KEY = "test-key"
HEADERS = {"X-API-Key": API_KEY}
CHANNEL = TaskLogChannel.API


def build_client(read: sessionmaker, write: sessionmaker) -> TestClient:
    app = create_app()

    def override_session():
        with read() as session:
            yield session

    def override_write_session():
        with write() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    app.dependency_overrides[get_write_session] = override_write_session
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None, api_key=API_KEY)
    # 처리되지 않은 예외도 실제 서버처럼 응답으로 받는다.
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def client(session_factory, write_session_factory):
    return build_client(session_factory, write_session_factory)


def make_tasks(write_session_factory, count: int) -> list[str]:
    with write_session_factory.begin() as session:
        phase = add_phase(session)
        tasks = [
            task_service.create_task(session, phase, title=f"작업{i}", type=TaskType.SETUP)
            for i in range(count)
        ]
        task_service.promote_ready_tasks(session, phase.project_id, CHANNEL)
    return [task.id for task in tasks]


@pytest.mark.parametrize("finished", ["done", "skipped"])
def test_finished_task_rejects_unfinished_prerequisite(client, write_session_factory, finished):
    """끝난 작업에 미완료 선행 작업을 붙이면 '완료인데 선행이 안 끝난' 상태가 된다. 409여야 한다."""
    task_id, prerequisite_id = make_tasks(write_session_factory, 2)
    with write_session_factory.begin() as session:
        if finished == "done":
            task_service.complete_task(session, task_id, CHANNEL)
        else:
            task_service.skip_task(session, task_id, CHANNEL, confirmed_affected_ids=[])

    response = client.post(
        f"/api/v1/tasks/{task_id}/dependencies",
        json={"depends_on_id": prerequisite_id},
        headers=HEADERS,
    )

    assert response.status_code == 409


def test_skip_rejected_when_confirmed_preview_no_longer_holds(client, write_session_factory):
    """미리보기가 '안 열린다'고 알린 뒤 조건이 바뀌면, ID 목록이 같아도 열리면 안 된다."""
    target, other, successor = make_tasks(write_session_factory, 3)
    with write_session_factory.begin() as session:
        task_service.add_dependency(session, successor, target, CHANNEL)
        task_service.add_dependency(session, successor, other, CHANNEL)
    preview = client.get(f"/api/v1/tasks/{target}/skip-preview", headers=HEADERS).json()["data"]
    assert [(item["id"], item["will_become_ready"]) for item in preview] == [(successor, False)]
    with write_session_factory.begin() as session:
        task_service.complete_task(session, other, CHANNEL)

    response = client.post(
        f"/api/v1/tasks/{target}/skip",
        json={"confirmed_affected_ids": [successor]},
        headers=HEADERS,
    )

    with write_session_factory() as session:
        status = task_service.get_task(session, successor).status
    assert response.status_code != 200 or status != TaskStatus.READY


def test_actual_min_too_large_for_database_is_rejected(client, write_session_factory):
    """상한이 없어 SQLite 정수 범위를 넘는 actual_min이 422가 아니라 500이 된다."""
    (task_id,) = make_tasks(write_session_factory, 1)

    response = client.post(
        f"/api/v1/tasks/{task_id}/complete", json={"actual_min": 10**30}, headers=HEADERS
    )

    assert response.status_code == 422


@pytest.mark.parametrize(
    "route, field",
    [("complete", "note"), ("skip", "note"), ("dependencies", "depends_on_id")],
)
def test_lone_surrogate_string_is_rejected(client, write_session_factory, route, field):
    """제약 없는 str 필드는 짝 없는 서로게이트를 통과시켜 저장·조회 때 422가 아니라 500이 된다."""
    (task_id,) = make_tasks(write_session_factory, 1)
    body = f'{{"confirmed_affected_ids": [], "{field}": "\\ud800"}}'

    response = client.post(
        f"/api/v1/tasks/{task_id}/{route}",
        content=body,
        headers={**HEADERS, "content-type": "application/json"},
    )

    assert response.status_code == 422


def test_unhandled_error_keeps_response_envelope(tmp_path):
    """DB 잠금 시간 초과 같은 처리되지 않은 오류가 {data, error}가 아닌 평문 500으로 나간다."""
    engine = make_engine(f"sqlite:///{tmp_path / 'locked.db'}", busy_timeout_ms=50)
    Base.metadata.create_all(engine)
    read, write = make_session_factory(engine), make_session_factory(engine, write=True)
    (task_id,) = make_tasks(write, 1)
    client = build_client(read, write)

    with write() as holder:  # 다른 쓰기 트랜잭션이 잠금을 쥐고 있는 상태
        holder.connection()
        response = client.post(f"/api/v1/tasks/{task_id}/start", headers=HEADERS)
    engine.dispose()

    assert response.status_code == 500  # 전제: 실제로 잠금 오류가 났다
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["data"] is None
    assert response.json()["error"]


def test_blank_block_reason_is_rejected(client, write_session_factory):
    """3장 POST /tasks/{id}/block은 'blocked + 사유'다. 공백만 있는 사유는 사유가 아니다."""
    (task_id,) = make_tasks(write_session_factory, 1)

    response = client.post(
        f"/api/v1/tasks/{task_id}/block", json={"reason": "   "}, headers=HEADERS
    )

    assert response.status_code == 422


def test_complete_request_accepts_verification_result():
    """3장 complete 요청은 (actual_min, 메모, 검증 결과)를 받는데 검증 결과 필드가 없다."""
    assert set(TaskCompleteIn.model_fields) - {"actual_min", "note"}
