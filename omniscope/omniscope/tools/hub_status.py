"""관제판(Hub) OMNISCOPE "일일 점검" 카드용 상태 파일 (HEXAD_HUB_STATUS_FORMAT.md §3, json_file 출처).

python -m omniscope.tools.hub_status [--feat-root data/features] [--out data/status/omniscope_daily.json]

가장 최근 일일 보고(바이낸스 metrics 대조, HL 펀딩 대조)를 읽어 한 줄 요약을 쓴다. 읽기만 하고 판정은 바꾸지 않는다.
  - warn: 백필 규칙 경고(실시간이 백필 규칙보다 늦게 옴 — D-027: 주인 OMNISCOPE 세션) /
          시각 offset 실측 ≠ 설정 / 사용 중인 지표가 그날 대조 실패 / 최근 보고가 2일 넘게 없음
  - ok: 그 밖
금액·잔고·포지션·키는 넣지 않는다 (판정 11-14 §2). summary는 80자 안.
매일 작업(daily.sh) 끝에서 부른다 → 관제판 쪽 lights.stale_after_s는 26시간(93600초)으로 등록.
"""
from __future__ import annotations

import argparse
import json
from datetime import UTC, date, datetime
from pathlib import Path

from ..raw_collector.rawfile import write_json_atomic

STALE_DAYS = 2


def _latest(feat_root: Path, prefix: str) -> dict | None:
    files = sorted((Path(feat_root) / "_reports").glob(f"{prefix}_????-??-??.json"))
    for f in reversed(files):
        try:
            return json.loads(f.read_text())
        except (OSError, json.JSONDecodeError):
            continue
    return None


def build(feat_root: Path, today: date | None = None) -> dict:
    today = today or datetime.now(UTC).date()
    warns: list[str] = []
    parts: list[str] = []
    detail: dict = {}

    m = _latest(feat_root, "metrics_daily")
    if m is None:
        warns.append("바이낸스 대조 보고 없음")
    else:
        used = {k: v for k, v in m.get("metrics", {}).items() if not v.get("disabled")}
        npass = sum(1 for v in used.values() if v.get("pass"))
        ntrust = sum(1 for v in used.values() if v.get("trusted"))
        parts.append(f"바이낸스 {m['date'][5:]} 통과 {npass}/{len(used)}·신뢰 {ntrust}")
        detail["binance"] = {"date": m["date"], "pass": npass, "trusted": ntrust, "metrics": len(used),
                             "best_offset_sec": m.get("best_offset_sec"),
                             "configured_offset_sec": m.get("configured_offset_sec"),
                             "backfill_rule_review_needed": bool(m.get("backfill_rule_review_needed")),
                             "backfill_rule_late_metrics": m.get("backfill_rule_late_metrics") or {}}
        if m.get("backfill_rule_review_needed"):
            warns.append("백필 규칙 경고")
        if m.get("best_offset_sec") is not None and m.get("best_offset_sec") != m.get("configured_offset_sec"):
            warns.append("바이낸스 offset 다름")
        if used and npass < len(used):
            warns.append("바이낸스 대조 실패")
        if (today - date.fromisoformat(m["date"])).days > STALE_DAYS:
            warns.append("바이낸스 보고 멈춤")

    h = _latest(feat_root, "hl_funding_daily")
    if h is None:
        warns.append("HL 펀딩 대조 보고 없음")
    else:
        r = h.get("result", {})
        parts.append(f"HL펀딩 {h['date'][5:]} {'통과' if r.get('pass') else '실패'}·{'신뢰' if r.get('trusted') else '대기'}")
        detail["hl_funding"] = {"date": h["date"], "pass": bool(r.get("pass")), "trusted": bool(r.get("trusted")),
                                "best_offset_h": h.get("best_offset_h"), "matched": r.get("matched"),
                                "mismatch_rate": r.get("mismatch_rate")}
        if not r.get("pass"):
            warns.append("HL 펀딩 대조 실패")
        if (today - date.fromisoformat(h["date"])).days > STALE_DAYS:
            warns.append("HL 펀딩 보고 멈춤")

    summary = " / ".join(parts) if parts else "일일 보고 없음"
    summary += " — " + ("⚠ " + ", ".join(warns) if warns else "백필 규칙 경고 없음")
    return {"status": "warn" if warns else "ok", "summary": summary[:80],
            "updated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "warnings": warns, "detail": detail}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="omniscope.tools.hub_status")
    ap.add_argument("--feat-root", default="data/features")
    ap.add_argument("--out", default="data/status/omniscope_daily.json")
    a = ap.parse_args(argv)
    st = build(Path(a.feat_root))
    write_json_atomic(Path(a.out), st)
    print(json.dumps(st, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
