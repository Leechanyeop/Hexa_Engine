"""MVP 1-1 공개 계약: 의존성 추가, 순환 거부, 선행 완료 시 ready 자동 전환."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from acceptance_support import failed, ok


def _pairs(world):
    return world.snapshot()["dependencies"]


def test_adding_dependency_returns_dependent_task_and_is_enforced(api, world):
    first, second = world.task("ready"), world.task("ready")
    data = ok(api.depend(second, first))
    assert data["id"] == second.id
    assert data["code"] == second.code
    assert _pairs(world) == [(second.id, first.id)]
    # 저장된 의존성이 실제로 start를 막는다.
    failed(api.start(second), 409)


def test_ready_task_returns_to_todo_when_unfinished_prerequisite_is_added(api, db, world):
    first, second = world.task("todo"), world.task("ready")
    assert ok(api.depend(second, first))["status"] == "todo"
    assert db.transitions(second.id) == [("ready", "todo", "api")]


def test_direct_cycle_is_409_and_stores_nothing(api, world):
    """MVP 1-1 완료 조건: 순환 거부."""
    first, second = world.task("todo"), world.task("todo")
    ok(api.depend(second, first))
    before = world.snapshot()
    failed(api.depend(first, second), 409)
    assert world.snapshot() == before


def test_self_dependency_is_409_and_stores_nothing(api, world):
    task = world.task("todo")
    before = world.snapshot()
    failed(api.depend(task, task), 409)
    assert world.snapshot() == before


@pytest.mark.parametrize("length", [3, 5])
def test_transitive_cycle_is_409_and_stores_nothing(api, world, length):
    chain = [world.task("todo") for _ in range(length)]
    for later, earlier in zip(chain[1:], chain, strict=False):
        ok(api.depend(later, earlier))
    before = world.snapshot()
    failed(api.depend(chain[0], chain[-1]), 409)
    assert world.snapshot() == before


def test_cycle_through_existing_fixture_edges_is_detected(api, world):
    a, b, c, d = (world.task("todo") for _ in range(4))
    world.link(b, a)
    world.link(c, b)
    world.link(d, b)
    before = world.snapshot()
    failed(api.depend(a, d), 409)
    assert world.snapshot() == before
    # 순환이 아닌 연결은 받는다.
    ok(api.depend(d, c))


def test_diamond_is_not_a_cycle(api, world):
    top, left, right, bottom = (world.task("todo") for _ in range(4))
    ok(api.depend(left, top))
    ok(api.depend(right, top))
    ok(api.depend(bottom, left))
    ok(api.depend(bottom, right))
    assert len(_pairs(world)) == 4


def test_duplicate_pair_is_409_and_stores_nothing(api, world):
    first, second = world.task("todo"), world.task("todo")
    ok(api.depend(second, first))
    before = world.snapshot()
    failed(api.depend(second, first), 409)
    assert world.snapshot() == before


def test_task_of_another_project_cannot_be_prerequisite(api, db, world):
    other_world = db.world()
    mine, theirs = world.task("todo"), other_world.task("done")
    before, before_other = world.snapshot(), other_world.snapshot()
    failed(api.depend(mine, theirs), 409)
    failed(api.depend(theirs, mine), 409)
    assert world.snapshot() == before
    assert other_world.snapshot() == before_other


@pytest.mark.parametrize("target", ["in_progress", "done", "skipped"])
@pytest.mark.parametrize("prerequisite", ["todo", "ready", "in_progress", "blocked"])
def test_unfinished_prerequisite_cannot_be_added_to_started_or_finished_task(
    api, world, target, prerequisite
):
    task, other = world.task(target), world.task(prerequisite)
    before = world.snapshot()
    failed(api.depend(task, other), 409)
    assert world.snapshot() == before


@pytest.mark.parametrize("prerequisite", ["done", "skipped"])
def test_finished_prerequisite_can_be_added_to_in_progress_task(api, db, world, prerequisite):
    task, other = world.task("in_progress"), world.task(prerequisite)
    data = ok(api.depend(task, other))
    assert data["status"] == "in_progress"
    assert _pairs(world) == [(task.id, other.id)]
    assert db.transitions(task.id) == []


def test_completing_last_prerequisite_makes_dependent_ready(api, db, world):
    first, second = world.task("todo"), world.task("todo")
    third = world.task("ready")
    ok(api.depend(first, third))
    ok(api.depend(second, first))
    failed(api.start(first), 409)
    ok(api.complete(third))
    # first는 선행이 모두 끝나 ready, second는 아직 first가 남아 todo.
    assert db.transitions(first.id)[-1] == ("todo", "ready", "api")
    failed(api.start(second), 409)
    ok(api.complete(first))
    assert db.transitions(second.id) == [("todo", "ready", "api")]
    assert ok(api.start(second))["status"] == "in_progress"


def test_dependent_with_two_prerequisites_waits_for_both(api, db, world):
    p1, p2, task = world.task("ready"), world.task("ready"), world.task("todo")
    world.link(task, p1)
    world.link(task, p2)
    ok(api.complete(p1))
    failed(api.start(task), 409)
    assert db.transitions(task.id) == []
    ok(api.skip_confirmed(p2))
    assert db.transitions(task.id) == [("todo", "ready", "api")]
    assert ok(api.start(task))["status"] == "in_progress"


def test_blocked_dependent_is_not_made_ready_automatically(api, db, world):
    first, second = world.task("ready"), world.task("blocked")
    world.link(second, first)
    ok(api.complete(first))
    assert db.transitions(second.id) == []
    assert ok(api.start(second))["status"] == "in_progress"


def test_concurrent_opposite_dependencies_never_both_succeed(api, world):
    for _ in range(5):
        first, second = world.task("todo"), world.task("todo")
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(
                pool.map(lambda pair: api.depend(*pair), [(first, second), (second, first)])
            )
        assert sorted(r.status_code for r in responses) == [200, 409]
        assert len([p for p in _pairs(world) if {first.id, second.id} == set(p)]) == 1
