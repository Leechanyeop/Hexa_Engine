"""MVP 1-1 공개 계약: skip-preview의 영향 목록과 skip의 확인 규칙."""

from __future__ import annotations

import pytest
from acceptance_support import failed, ok


def _graph(world):
    """S를 건너뛸 때의 영향을 시험하는 그래프.

    a: S만 기다림 → 건너뛰면 ready
    b: S와 아직 안 끝난 x를 기다림 → ready 안 됨
    c: a와 b를 기다림(다이아몬드, 전이적) → ready 안 됨, 한 번만 나와야 함
    f: S와 이미 끝난 y를 기다림 → ready
    h: S를 기다리는 blocked 작업 → 영향은 받지만 ready 안 됨
    d: S를 기다리던 이미 끝난 작업 → 목록에 없음, 그 뒤 e도 없음
    """
    t = {name: world.task(status) for name, status in [
        ("s", "ready"), ("a", "todo"), ("b", "todo"), ("c", "todo"), ("f", "todo"),
        ("h", "blocked"), ("d", "done"), ("e", "todo"), ("x", "ready"), ("y", "done"),
    ]}  # fmt: skip
    for later, earlier in [
        ("a", "s"), ("b", "s"), ("b", "x"), ("c", "a"), ("c", "b"),
        ("f", "s"), ("f", "y"), ("h", "s"), ("d", "s"), ("e", "d"),
    ]:  # fmt: skip
        world.link(t[later], t[earlier])
    return t


def test_preview_lists_unfinished_dependents_transitively_with_ready_flags(api, world):
    t = _graph(world)
    items = ok(api.preview(t["s"]))
    by_id = {item["id"]: item for item in items}
    assert len(items) == len(by_id), "같은 작업이 두 번 나오면 안 된다"
    expected = {"a": True, "b": False, "c": False, "f": True, "h": False}
    assert set(by_id) == {t[name].id for name in expected}
    for name, ready in expected.items():
        item = by_id[t[name].id]
        assert item["code"] == t[name].code
        assert item["title"] == t[name].title
        assert item["status"] == ("blocked" if name == "h" else "todo")
        assert item["will_become_ready"] is ready


def test_preview_of_task_without_dependents_is_empty(api, world):
    assert ok(api.preview(world.task("ready"))) == []


def test_preview_changes_nothing(api, world):
    t = _graph(world)
    before = world.snapshot()
    ok(api.preview(t["s"]))
    assert world.snapshot() == before


def test_skip_with_matching_confirmation_skips_and_releases_dependents(api, db, world):
    t = _graph(world)
    affected = [t[n].id for n in ("h", "f", "c", "b", "a")]  # 순서는 상관없다.
    ready = [t[n].id for n in ("f", "a")]
    data = ok(api.skip(t["s"], affected, ready, note="범위 밖"))
    assert data["id"] == t["s"].id
    assert data["status"] == "skipped"
    assert db.transitions(t["s"].id) == [("ready", "skipped", "api")]
    assert db.transitions(t["a"].id) == [("todo", "ready", "api")]
    assert db.transitions(t["f"].id) == [("todo", "ready", "api")]
    for name in ("b", "c", "h", "e"):
        assert db.transitions(t[name].id) == []
    assert ok(api.start(t["a"]))["status"] == "in_progress"
    failed(api.start(t["b"]), 409)


@pytest.mark.parametrize(
    "case",
    ["missing-affected", "extra-affected", "missing-ready", "extra-ready", "ready-omitted",
     "finished-listed", "empty"],
)  # fmt: skip
def test_skip_with_confirmation_different_from_current_impact_is_409(api, world, case):
    t = _graph(world)
    affected = {t[n].id for n in ("a", "b", "c", "f", "h")}
    ready: set[str] | None = {t[n].id for n in ("a", "f")}
    if case == "missing-affected":
        affected.discard(t["c"].id)
    elif case == "extra-affected":
        affected.add(t["x"].id)
    elif case == "missing-ready":
        ready.discard(t["f"].id)
    elif case == "extra-ready":
        ready.add(t["b"].id)
    elif case == "ready-omitted":
        ready = None
    elif case == "finished-listed":
        affected.add(t["d"].id)
    elif case == "empty":
        affected, ready = set(), set()
    before = world.snapshot()
    failed(api.skip(t["s"], sorted(affected), None if ready is None else sorted(ready)), 409)
    assert world.snapshot() == before


def test_confirmation_goes_stale_when_impact_changes(api, world):
    s, a, b = world.task("ready"), world.task("todo"), world.task("todo")
    world.link(a, s)
    stale = ok(api.preview(s))
    ok(api.depend(b, s))
    before = world.snapshot()
    failed(
        api.skip(s, [i["id"] for i in stale], [i["id"] for i in stale if i["will_become_ready"]]),
        409,
    )
    assert world.snapshot() == before
    assert ok(api.skip_confirmed(s))["status"] == "skipped"


def test_confirmed_ready_ids_defaults_to_empty(api, db, world):
    s, a, x = world.task("in_progress"), world.task("todo"), world.task("todo")
    world.link(a, s)
    world.link(a, x)
    # a는 x가 남아 ready가 되지 않으므로 confirmed_ready_ids를 생략해도 된다.
    assert ok(api.skip(s, [a.id]))["status"] == "skipped"
    assert db.transitions(s.id) == [("in_progress", "skipped", "api")]
    assert db.transitions(a.id) == []


@pytest.mark.parametrize("state", ["todo", "blocked"])
def test_skipping_frees_dependents_like_done(api, db, world, state):
    s, a = world.task(state), world.task("todo")
    world.link(a, s)
    assert ok(api.skip(s, [a.id], [a.id]))["status"] == "skipped"
    assert db.transitions(a.id) == [("todo", "ready", "api")]


@pytest.mark.parametrize(
    "body",
    [
        {"confirmed_affected_ids": "id"},
        {"confirmed_affected_ids": [1]},
        {"confirmed_affected_ids": [], "confirmed_ready_ids": "id"},
        {"confirmed_affected_ids": [], "note": 1},
        {"confirmed_ready_ids": []},
    ],
    ids=["affected-string", "affected-number", "ready-string", "note-number", "no-affected"],
)
def test_skip_rejects_invalid_body_with_422(api, world, body):
    task = world.task("ready")
    before = world.snapshot()
    failed(api.call(task.id, "skip", body), 422)
    assert world.snapshot() == before
