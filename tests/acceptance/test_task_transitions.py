"""MVP 1-1 공개 계약: 상태 전이 표, complete·block 본문, TaskLog 기록."""

from __future__ import annotations

import pytest
from acceptance_support import failed, ok

STATES = ["todo", "ready", "in_progress", "blocked", "done", "skipped"]

# (요청, 허용되는 현재 상태, 결과). 선행 작업이 없는 blocked는 "선행 작업이 모두 끝난 blocked"다.
RULES = {
    "start": ({"ready", "blocked"}, "in_progress"),
    "complete": ({"ready", "in_progress"}, "done"),
    "block": ({"todo", "ready", "in_progress"}, "blocked"),
    "skip": ({"todo", "ready", "in_progress", "blocked"}, "skipped"),
}
CASES = [(action, state) for action in RULES for state in STATES]


def _send(api, task, action):
    if action == "block":
        return api.block(task)
    if action == "skip":
        return api.skip(task, [])
    return api.call(task.id, action)


@pytest.mark.parametrize(("action", "state"), [c for c in CASES if c[1] in RULES[c[0]][0]])
def test_allowed_transition_returns_task_and_logs_one_api_change(api, db, world, action, state):
    task = world.task(state)
    data = ok(_send(api, task, action))
    expected = RULES[action][1]
    assert data["id"] == task.id
    assert data["code"] == task.code
    assert data["status"] == expected
    assert "actual_min" in data
    assert db.transitions(task.id) == [(state, expected, "api")]


@pytest.mark.parametrize(("action", "state"), [c for c in CASES if c[1] not in RULES[c[0]][0]])
def test_disallowed_transition_is_409_and_changes_nothing(api, world, action, state):
    task = world.task(state)
    before = world.snapshot()
    failed(_send(api, task, action), 409)
    assert world.snapshot() == before


def test_start_with_unfinished_prerequisite_is_409(api, world):
    """MVP 1-1 완료 조건: 선행 미완료 작업 start 시 409."""
    first, second = world.task("ready"), world.task("todo")
    world.link(second, first)
    before = world.snapshot()
    failed(api.start(second), 409)
    assert world.snapshot() == before


@pytest.mark.parametrize("prerequisite", ["todo", "ready", "in_progress", "blocked"])
def test_blocked_task_with_unfinished_prerequisite_cannot_start(api, world, prerequisite):
    first, second = world.task(prerequisite), world.task("blocked")
    world.link(second, first)
    before = world.snapshot()
    failed(api.start(second), 409)
    assert world.snapshot() == before


@pytest.mark.parametrize("prerequisite", ["done", "skipped"])
def test_blocked_task_resumes_with_start_when_prerequisites_are_finished(
    api, db, world, prerequisite
):
    first, second = world.task(prerequisite), world.task("blocked")
    world.link(second, first)
    assert ok(api.start(second))["status"] == "in_progress"
    assert db.transitions(second.id) == [("blocked", "in_progress", "api")]


def test_ready_task_completes_without_start(api, db, world):
    task = world.task("ready")
    assert ok(api.complete(task, {"actual_min": 30}))["status"] == "done"
    assert db.transitions(task.id) == [("ready", "done", "api")]


def test_full_lifecycle_logs_every_change_in_order(api, db, world):
    task = world.task("ready")
    ok(api.start(task))
    ok(api.block(task, "부품 대기"))
    ok(api.start(task))
    ok(api.complete(task, {"actual_min": 45}))
    assert db.transitions(task.id) == [
        ("ready", "in_progress", "api"),
        ("in_progress", "blocked", "api"),
        ("blocked", "in_progress", "api"),
        ("in_progress", "done", "api"),
    ]


@pytest.mark.parametrize("minutes", [0, 1, 95, 2147483647])
def test_complete_stores_actual_min(api, world, minutes):
    task = world.task("in_progress")
    assert ok(api.complete(task, {"actual_min": minutes}))["actual_min"] == minutes


def test_complete_without_body_is_allowed(api, db, world):
    task = world.task("in_progress")
    data = ok(api.call(task.id, "complete"))
    assert data["status"] == "done"
    assert db.transitions(task.id) == [("in_progress", "done", "api")]


@pytest.mark.parametrize(
    "value",
    [-1, 2147483648, 1.5, "30", True, [30]],
    ids=["negative", "too-big", "float", "string", "bool", "list"],
)
def test_complete_rejects_actual_min_that_is_not_a_bounded_integer(api, world, value):
    task = world.task("in_progress")
    before = world.snapshot()
    failed(api.complete(task, {"actual_min": value}), 422)
    assert world.snapshot() == before


@pytest.mark.parametrize(
    "body", [{"note": 5}, {"verification_result": 5}, [1]], ids=["note", "verification", "list"]
)
def test_complete_rejects_non_string_fields(api, world, body):
    task = world.task("in_progress")
    before = world.snapshot()
    failed(api.complete(task, body), 422)
    assert world.snapshot() == before


def test_complete_records_note_and_verification_result_in_task_log(api, db, world):
    task = world.task("in_progress")
    ok(api.complete(task, {"note": "LED 점등 확인", "verification_result": "ros2 0.9 출력"}))
    [log] = db.task_logs(task.id)
    assert (log["from"], log["to"], log["channel"]) == ("in_progress", "done", "api")
    assert "LED 점등 확인" in log["note"]
    assert "검증 결과: ros2 0.9 출력" in log["note"]


def test_failing_verification_result_does_not_block_completion(api, db, world):
    task = world.task("ready")
    assert ok(api.complete(task, {"verification_result": "실패: 명령 없음"}))["status"] == "done"
    assert "검증 결과: 실패: 명령 없음" in db.task_logs(task.id)[0]["note"]


def test_block_records_reason_in_task_log(api, db, world):
    task = world.task("in_progress")
    ok(api.block(task, "센서 케이블 없음"))
    [log] = db.task_logs(task.id)
    assert (log["from"], log["to"], log["channel"]) == ("in_progress", "blocked", "api")
    assert "센서 케이블 없음" in f"{log['note'] or ''} {log['failure_detail'] or ''}"


@pytest.mark.parametrize(
    "category", ["spec", "env", "bug", "design", "hardware", "knowledge", "other"]
)
def test_block_stores_failure_category(api, db, world, category):
    task = world.task("ready")
    ok(api.block(task, "원인", failure_category=category))
    [log] = db.task_logs(task.id)
    assert log["to"] == "blocked"
    assert log["failure_category"] == category


@pytest.mark.parametrize("reason", ["", "   ", "\n\t"], ids=["empty", "spaces", "whitespace"])
def test_block_rejects_blank_reason(api, world, reason):
    task = world.task("ready")
    before = world.snapshot()
    failed(api.block(task, reason), 422)
    assert world.snapshot() == before


def test_rejected_transition_after_success_keeps_first_result(api, db, world):
    task = world.task("ready")
    ok(api.complete(task, {"actual_min": 10}))
    failed(api.complete(task, {"actual_min": 99}), 409)
    failed(api.start(task), 409)
    assert db.transitions(task.id) == [("ready", "done", "api")]
    assert db.read("Task", task.id, ["actual_min"])["actual_min"] == 10
