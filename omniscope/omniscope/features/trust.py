"""바이낸스 metrics 실시간 값 "믿을 수 있음" 판정 상태 (설계안 §10-1-3, 2026-11-09).

규칙 (지표마다 따로):
  - 하루 판정(pass) = 그날 맞춘 행 ≥ 100 + 불일치율 ≤ 0.1% + offset 실측 = 설정값 + revision 0  (metrics_daily)
  - **처음 trusted가 되려면 3일 연속(달력 날짜가 이어져야 함) pass.** 하루 빠진 날(판정 없음)도 연속을 끊는다.
  - trusted 뒤 하루라도 fail → **그날부터** trusted 해제: 그날·그 뒤 실시간 구간 _ok=0 + ALERT.
    회복은 다시 3일 연속 pass.
  - offset 실측이 설정값과 다르면 그날 fail이고, 이유가 offset이면 CRITICAL로 즉시 해제를 알린다.
  - 그래서 "어떤 날 D의 실시간 값을 써도 되는가" = D까지의 연속 pass ≥ 3 (D의 판정 직후 상태).
  - 아직 판정 안 된 최근 날(오늘 등)은 "마지막 판정 날의 상태"를 따르되, 마지막 판정 날로부터
    valid_days(기본 2일) 안에서만. 매일 작업이 멈추면 실시간 구간은 자동으로 _ok=0이 된다.

상태 파일: data/features/_state/binance_metrics_trust.json  (같은 날을 다시 판정하면 그날 결과만 바뀌고 전체를 다시 계산)
"""
from __future__ import annotations

from datetime import date, timedelta

REQUIRED_DAYS = 3
VALID_DAYS = 2
VERSION = 2


def _d(s: str) -> date:
    return date.fromisoformat(s)


def recompute(days: dict[str, dict], required: int = REQUIRED_DAYS) -> dict[str, dict]:
    """days[날짜] = {"pass": bool, ...} → 날짜별 {"streak", "trusted_after"} (날짜 순)."""
    out: dict[str, dict] = {}
    streak, prev = 0, None
    for ds in sorted(days):
        d = _d(ds)
        if days[ds].get("pass"):
            streak = streak + 1 if (prev is not None and d - prev == timedelta(days=1) and streak > 0) else 1
        else:
            streak = 0
        prev = d
        out[ds] = {"streak": streak, "trusted_after": streak >= required}
    return out


def empty_state() -> dict:
    return {"version": VERSION, "required_days": REQUIRED_DAYS, "valid_days": VALID_DAYS, "metrics": {}}


def normalize(state: dict | None) -> dict:
    """옛 형식(하루 판정만 있던 0.2판 초안)도 받아 준다 — 옛 trusted는 쓰지 않는다(이력이 없으므로)."""
    if not state or state.get("version") != VERSION:
        base = empty_state()
        if state and "live_ts_offset_sec" in state:
            base["live_ts_offset_sec"] = state["live_ts_offset_sec"]
        return base
    state.setdefault("metrics", {})
    return state


def update(state: dict | None, day: str, results: dict[str, dict], offset_measured, offset_cfg,
           required: int = REQUIRED_DAYS) -> tuple[dict, list[dict]]:
    """하루 판정 결과를 넣고 상태를 다시 계산. 바뀐 점(events)을 돌려준다.

    results[지표] = {"pass": bool, "why_not": [...], ...그날 숫자}
    """
    st = normalize(state)
    st["required_days"] = required
    st["live_ts_offset_sec"] = offset_measured
    st["configured_offset_sec"] = offset_cfg
    events: list[dict] = []
    for m, info in results.items():
        ms = st["metrics"].setdefault(m, {"days": {}, "trusted": False})
        before = bool(ms.get("trusted"))
        ms["days"][day] = {k: v for k, v in info.items() if k != "trusted"}
        calc = recompute(ms["days"], required)
        for ds, c in calc.items():
            ms["days"][ds].update(c)
        last = max(ms["days"])
        ms["last_judged"] = last
        ms["trusted"] = bool(calc[last]["trusted_after"])
        ms["streak"] = calc[last]["streak"]
        ms["trusted_days"] = sorted(ds for ds, c in calc.items() if c["trusted_after"])
        after = ms["trusted"]
        if before and not after:
            offset_bad = offset_measured != offset_cfg
            events.append({"severity": "critical" if offset_bad else "alert", "type": "trust_revoked",
                           "metric": m, "day": day, "why": info.get("why_not"),
                           "note": "그날부터 실시간 구간 _ok=0. 다시 3일 연속 통과해야 회복"})
        elif after and not before:
            events.append({"severity": "info", "type": "trust_granted", "metric": m, "day": day,
                           "streak": ms["streak"]})
    return st, events


def live_ok_dates(state: dict | None, metric: str, valid_days: int = VALID_DAYS):
    """날짜(date) → 그날 실시간 값을 _ok=1로 써도 되는지 판단하는 함수."""
    st = normalize(state)
    ms = st["metrics"].get(metric)
    if not ms or not ms.get("days"):
        return lambda d: False
    tdays = {_d(x) for x in ms.get("trusted_days", [])}
    judged = {_d(x) for x in ms["days"]}
    last = _d(ms["last_judged"])
    now_trusted = bool(ms.get("trusted"))

    def ok(d: date) -> bool:
        if d in judged:
            return d in tdays
        if d > last:
            return now_trusted and (d - last).days <= valid_days
        return False   # 판정이 빠진 과거 날짜
    return ok
