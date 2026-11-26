"""MVP 1-1 공개 계약: 인증과 응답 봉투, 404·422 (design.md 3장 "공개 계약: 작업 API")."""

from __future__ import annotations

import pytest
from acceptance_support import API_KEY, failed, ok

TASK_ACTIONS = ["start", "complete", "block", "dependencies", "skip-preview", "skip"]


def _body(action: str, other_id: str) -> dict | None:
    return {
        "block": {"reason": "막힘"},
        "dependencies": {"depends_on_id": other_id},
        "skip": {"confirmed_affected_ids": []},
    }.get(action)


def test_health_answers_ok_without_key(api):
    data = ok(api.request("GET", "/api/v1/health", key=None))
    assert data["status"] == "ok"
    assert "env" in data


@pytest.mark.parametrize("action", TASK_ACTIONS)
@pytest.mark.parametrize(
    "key",
    [None, "wrong-key", API_KEY.lower(), API_KEY[:-1], API_KEY + "x"],
    ids=["none", "wrong", "case", "prefix", "longer"],
)
def test_task_routes_reject_missing_or_wrong_key_with_401_and_change_nothing(
    api, world, action, key
):
    task, other = world.task("ready"), world.task("todo")
    before = world.snapshot()
    failed(api.call(task.id, action, _body(action, other.id), key=key), 401)
    assert world.snapshot() == before
    # 같은 요청을 올바른 키로 보내면 처리된다. 401이 인증 때문이었음을 보인다.
    assert api.call(task.id, action, _body(action, other.id)).status_code == 200


@pytest.mark.parametrize("server_key", [None, ""], ids=["unset", "empty"])
def test_without_configured_api_key_every_task_route_is_401(spawn_server, server_key):
    server, db = spawn_server(server_key)
    world = db.world()
    task = world.task("ready")
    before = world.snapshot()
    for sent in (None, "", API_KEY, "anything"):
        failed(server.call(task.id, "start", key=sent), 401)
    assert world.snapshot() == before
    # /health는 인증이 필요 없다.
    assert ok(server.request("GET", "/api/v1/health", key=None))["status"] == "ok"


@pytest.mark.parametrize("action", TASK_ACTIONS)
def test_unknown_task_is_404_with_error_envelope(api, world, action):
    other = world.task("todo")
    failed(api.call("no-such-task-id", action, _body(action, other.id)), 404)


@pytest.mark.parametrize(
    ("action", "payload"),
    [
        ("block", b"{}"),
        ("block", b'{"reason": "   "}'),
        ("block", b'{"reason": 5}'),
        ("block", b'{"reason": "x", "failure_category": "not-a-category"}'),
        ("dependencies", b"{}"),
        ("dependencies", b'{"depends_on_id": 5}'),
        ("skip", b"{}"),
        ("skip", b'{"confirmed_affected_ids": "x"}'),
        ("complete", b'{"actual_min": -1}'),
        ("block", b"not json"),
    ],
)
def test_invalid_body_is_422_with_error_envelope_and_changes_nothing(api, world, action, payload):
    task = world.task("ready")
    before = world.snapshot()
    failed(api.raw(task.id, action, payload), 422)
    assert world.snapshot() == before
    # 같은 작업에 올바른 요청은 처리된다. 422가 본문 때문이었음을 보인다.
    assert ok(api.block(task))["status"] == "blocked"


@pytest.mark.parametrize(
    ("action", "payload"),
    [
        ("block", b'{"reason": "\\ud800"}'),
        ("complete", b'{"note": "a\\udc00b"}'),
        ("complete", b'{"verification_result": "\\ud83d"}'),
        ("skip", b'{"confirmed_affected_ids": [], "note": "\\udfff"}'),
    ],
)
def test_lone_surrogate_in_string_is_422_and_changes_nothing(api, world, action, payload):
    task = world.task("ready")
    before = world.snapshot()
    failed(api.raw(task.id, action, payload), 422)
    assert world.snapshot() == before
    assert ok(api.complete(task))["status"] == "done"
