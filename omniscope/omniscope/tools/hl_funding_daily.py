"""HL 펀딩 일일 대조: 실시간 값(metaAndAssetCtxs의 정산 직전 funding) vs 정산 이력(fundingHistory 백필).

python -m omniscope.tools.hl_funding_daily [--date 2026-11-09] [--json]

1) 그날 정산된 (코인, 정산 시각)마다 실시간 추정값과 정산값을 맞춰 절대 차이 분포를 낸다.
2) 실시간 값이 어느 정산에 해당하는지(offset −1h·0·+1h)는 **값이 맞는 수로 실측** (`[확인 필요]`를 실측으로 푸는 장치)
3) 판정(pass) = 맞춘 수 ≥ 100 + 불일치(절대 차이 > tol) 비율 ≤ 1% + offset 실측 = 설정
   → trust.py로 "믿을 수 있음" 다시 계산 (처음 3일 연속, 실패한 날부터 해제·ALERT, offset 다르면 CRITICAL)
   상태 파일: data/features/_state/hl_funding_trust.json
기준 숫자는 [제안] — 1주 실측 뒤 설계 세션이 조정.
전제: 그날 정산 이력이 백필 원본에 있어야 함 (daily.sh가 대조 전에 HL 펀딩 백필을 이어받기로 돌림).
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from ..features import trust as trustmod
from ..features.hl_funding import METRIC, TRUST_FILE, HLBuildConfig, load_backfill, load_live, load_trust
from ..raw_collector.rawfile import append_jsonl, write_json_atomic

OFFSETS_H = (-1, 0, 1)


def run(raw_root: Path, feat_root: Path, day: str, tol_abs: float = 5e-7, offset_cfg_h: int = 0,
        min_matched: int = 100, max_mismatch_rate: float = 0.01) -> dict:
    raw_root, feat_root = Path(raw_root), Path(feat_root)
    d0 = pd.Timestamp(day, tz="UTC")
    d1 = d0 + pd.Timedelta(days=1)
    bg, bst = load_backfill(raw_root)
    parts = [g[(g["settle_time"] >= d0) & (g["settle_time"] < d1)].assign(coin=c) for c, g in bg.items()]
    del bg
    b = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=["coin", "settle_time", "rate"])
    b["hour"] = b["settle_time"].dt.floor("1h")
    days = {(d0 - pd.Timedelta(days=1)).strftime("%Y-%m-%d"), day, d1.strftime("%Y-%m-%d")}
    live, lst = load_live(raw_root, HLBuildConfig(live_offset_h=0), days)
    live = live.copy()
    live["hour0"] = live["settle_time"].dt.floor("1h")
    rep = {"date": day, "generated_at": datetime.now(UTC).isoformat(), "backfill_rows_day": int(len(b)),
           "live_rows": int(len(live)), "tol_abs": tol_abs, "offsets": {}}
    best, best_score = None, -1
    for off in OFFSETS_H:
        lv = live.assign(hour=live["hour0"] + pd.Timedelta(hours=off))
        j = b.merge(lv[["coin", "hour", "rate"]], on=["coin", "hour"], suffixes=("_set", "_live"))
        diff = (j["rate_set"] - j["rate_live"]).abs()
        agree = int((diff <= tol_abs).sum())
        rep["offsets"][str(off)] = {"matched": int(len(j)), "agree": agree}
        if agree > best_score or (agree == best_score and off == offset_cfg_h):
            best, best_score = off, agree
    lv = live.assign(hour=live["hour0"] + pd.Timedelta(hours=best))
    j = b.merge(lv[["coin", "hour", "rate"]], on=["coin", "hour"], suffixes=("_set", "_live"))
    diff = (j["rate_set"] - j["rate_live"]).abs()
    mism = int((diff > tol_abs).sum())
    rate = mism / len(j) if len(j) else None
    info = {"matched": int(len(j)), "mismatches": mism, "mismatch_rate": round(rate, 6) if rate is not None else None,
            "abs_diff": {"p50": float(diff.quantile(.5)) if len(j) else None,
                         "p95": float(diff.quantile(.95)) if len(j) else None,
                         "max": float(diff.max()) if len(j) else None},
            "coins_matched": int(j["coin"].nunique()) if len(j) else 0,
            "backfill_without_live": int(len(b) - len(j)), "why_not": []}
    if len(j) < min_matched:
        info["why_not"].append(f"맞춘 수 {len(j)} < {min_matched}")
    if rate is None or rate > max_mismatch_rate:
        info["why_not"].append(f"불일치율 {rate} > {max_mismatch_rate}")
    if best != offset_cfg_h:
        info["why_not"].append(f"offset 실측 {best}h ≠ 설정 {offset_cfg_h}h")
    info["pass"] = not info["why_not"]
    rep["best_offset_h"] = best
    state, events = trustmod.update(load_trust(feat_root), day, {METRIC: info}, best * 3600, offset_cfg_h * 3600)
    state["updated_at"] = rep["generated_at"]
    ms = state["metrics"][METRIC]
    rep["result"] = {**info, "trusted": ms["trusted"], "streak": ms["streak"], "need_days": state["required_days"]}
    rep["trust_events"] = events
    rep["note"] = ("HL 펀딩 '공개 지연'(정산 → 이력 API에 뜨기까지)은 0단계 수집기가 fundingHistory를 실시간으로 "
                   "부르지 않아 실측하지 않음 — 출구 파일은 명세 §12 규칙(정산 + 1분)을 씀")
    for e in events:
        append_jsonl(raw_root / "_alerts.jsonl", {"at": rep["generated_at"], "component": "hl_funding_trust", **e})
    write_json_atomic(feat_root / "_reports" / f"hl_funding_daily_{day}.json", rep)
    write_json_atomic(feat_root / "_state" / TRUST_FILE, state)
    return rep


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="omniscope.tools.hl_funding_daily")
    ap.add_argument("--date", default=(datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d"))
    ap.add_argument("--raw-root", default="data/raw")
    ap.add_argument("--feat-root", default="data/features")
    ap.add_argument("--tol-abs", type=float, default=5e-7)
    ap.add_argument("--offset-h", type=int, default=0)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    r = run(Path(a.raw_root), Path(a.feat_root), a.date, a.tol_abs, a.offset_h)
    if a.json:
        print(json.dumps(r, ensure_ascii=False, indent=1, default=str))
        return 0
    x = r["result"]
    print(f"HL 펀딩 일일 대조 {r['date']}  (그날 정산 이력 {r['backfill_rows_day']}행, 실시간 추정 {r['live_rows']}행)")
    print(f"  offset 실측 {r['best_offset_h']}h  후보별 {r['offsets']}")
    print(f"  맞춘 {x['matched']} (코인 {x['coins_matched']})  불일치 {x['mismatches']} ({x['mismatch_rate']})  "
          f"절대 차이 p50 {x['abs_diff']['p50']} p95 {x['abs_diff']['p95']} 최대 {x['abs_diff']['max']}")
    mark = "믿을 수 있음" if x["trusted"] else f"아직 아님 (연속 통과 {x['streak']}/{x['need_days']}일)"
    print(f"  → 오늘 {'통과' if x['pass'] else '실패'}, {mark}  {'; '.join(x['why_not'])}")
    for e in r["trust_events"]:
        print(f"  [{e['severity']}] {e['type']} — {e.get('note', '')}")
    print(f"  {r['note']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
