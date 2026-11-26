"""바이낸스 metrics 일일 보고: 공개 지연 분포 + 다음 날 파일과 실시간 값 대조 (설계안 O-6 조건 2·3).

python -m omniscope.tools.metrics_daily [--date 2026-11-08] [--json]

1) 공개 지연: 실시간으로 처음 받은 시각 − 행 시각(응답 timestamp) 분포 (지표별 중간값·95%·최대)
   + "백필 create_time 기준으로 몇 초 뒤에 알려졌나"(= 지연 − offset 설정) → 95%가 백필 규칙
   (available_at = create_time + backfill_lag_min)을 넘는 지표가 있으면 규칙을 다시 봐야 한다고 표시
2) 대조: 그날 백필 파일 행과 실시간 행을 (심볼, create_time)으로 맞춰 값 비교
   - 상대 오차 기준은 지표별 (기본 0.01%, 계정 수 롱숏 비율 2개는 반올림 차이 때문에 0.05% — [제안])
   - 시각 맞춤(offset)은 **지표마다** 후보(−30분 ~ +10분, 5분 간격) 중 값이 가장 잘 맞는 것을 실측.
     전체 offset = 사용 중인 지표들의 일치 수 합이 가장 큰 후보
   - 실시간 값이 나중에 바뀐 횟수(revision)도 보고 → 바뀌는 지표는 실시간 피처로 부적합 표시
   - 사용 중지 지표(taker_ratio)는 숫자만 보고하고 판정은 항상 실패 (대응을 찾기 위한 진단용)
3) 그날 판정(pass)을 data/features/_state/binance_metrics_trust.json의 이력에 넣고 "믿을 수 있음"을 다시 계산
   (규칙은 features/trust.py: 처음은 3일 연속 통과, 한 번 실패하면 그날부터 해제·ALERT, 다시 3일 연속이면 회복,
    offset 실측이 설정과 다르면 즉시 해제·CRITICAL). 출구 파일은 그 날짜에 믿을 수 있던 지표만 실시간 구간 _ok=1.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd

from ..features import trust as trustmod
from ..features.binance_metrics import (BACKFILL_LAG_MIN, DISABLED_METRICS, LIVE_TS_OFFSET_SEC, METRICS,
                                        BuildConfig, load_backfill, load_live, load_trust)
from ..raw_collector.rawfile import append_jsonl, write_json_atomic

OFFSETS = tuple(range(-1800, 601, 300))
TOL_BY_METRIC = {"ls_top_acct": 5e-4, "ls_global_acct": 5e-4}   # [제안] 파일 쪽 반올림 차이(실측 최대 3.3e-4)
TIE_RATE = 0.005   # 설정 offset의 일치율이 최고와 이만큼 안이면 설정값을 고른다 (값이 잘 안 변하는 지표의 동률 처리)


def q(s: pd.Series) -> dict:
    if s.empty:
        return {"n": 0}
    return {"n": int(len(s)), "p50": round(float(s.quantile(0.5)), 1), "p95": round(float(s.quantile(0.95)), 1),
            "max": round(float(s.max()), 1), "min": round(float(s.min()), 1)}


def _pick_offset(table: dict[int, dict], offset_cfg: int, min_joined: int) -> int | None:
    """table[offset] = {"joined", "values_agree"} → 일치율이 가장 높은 offset (동률·근소 차이면 설정값)."""
    rates = {o: v["values_agree"] / v["joined"] for o, v in table.items() if v["joined"] >= max(min_joined, 1)}
    if not rates:
        return None
    top = max(rates.values())
    if offset_cfg in rates and rates[offset_cfg] >= top - TIE_RATE:
        return offset_cfg
    return max(rates, key=lambda o: (rates[o], table[o]["joined"], -abs(o - offset_cfg)))


def run(raw_root: Path, feat_root: Path, day: str, tol: float = 1e-4, offset_cfg: int = LIVE_TS_OFFSET_SEC,
        min_matched: int = 100, max_mismatch_rate: float = 0.001, lag_min: int = BACKFILL_LAG_MIN,
        disabled: tuple = DISABLED_METRICS) -> dict:
    d0 = pd.Timestamp(day, tz="UTC")
    d1 = d0 + pd.Timedelta(days=1)
    live, lstats = load_live(raw_root, BuildConfig(live_ts_offset_sec=0))
    back = {}
    for sym in sorted(live):  # 그날 백필만, 코인 하나씩
        b, _ = load_backfill(raw_root, {sym}, days={day})
        back.update(b)
    rep = {"date": day, "generated_at": datetime.now(UTC).isoformat(), "tolerance_rel": tol,
           "tolerance_by_metric": {m: TOL_BY_METRIC.get(m, tol) for m in METRICS},
           "configured_offset_sec": offset_cfg, "backfill_lag_min": lag_min, "disabled_metrics": list(disabled),
           "delay_sec": {}, "known_after_create_sec": {}, "offset_matches": {}, "offset_by_metric": {},
           "metrics": {}, "revisions_all_time": lstats.get("revisions", {}), "live_rows_total": lstats.get("rows", 0)}

    # ---- 공개 지연 (그날 행만) ----
    lv_all = pd.concat([g.assign(symbol=s) for s, g in live.items()], ignore_index=True) if live else pd.DataFrame()
    if len(lv_all):
        lv_day = lv_all[(lv_all["ts_time"] >= d0) & (lv_all["ts_time"] < d1)].copy()
        lv_day["delay"] = (lv_day["available_at"] - lv_day["ts_time"]).dt.total_seconds()
        for m in METRICS:
            dm = lv_day.loc[lv_day["metric"] == m, "delay"]
            rep["delay_sec"][m] = q(dm)
            rep["known_after_create_sec"][m] = q(dm - offset_cfg)   # 백필 create_time 기준 (offset 설정이 맞다는 가정)
        rep["delay_sec"]["all"] = q(lv_day["delay"])
    else:
        lv_day = pd.DataFrame()
    late = {m: v["p95"] for m, v in rep["known_after_create_sec"].items()
            if m not in disabled and v.get("p95") is not None and v["p95"] > lag_min * 60}
    rep["backfill_rule_review_needed"] = bool(late)
    rep["backfill_rule_late_metrics"] = late

    # ---- 대조 ----
    bk = []
    for s_, b in back.items():
        b = b[(b["create_time"] >= d0) & (b["create_time"] < d1)]
        if len(b):
            bk.append(b.melt(id_vars=["create_time"], value_vars=METRICS, var_name="metric", value_name="file_value")
                      .assign(symbol=s_))
    bk = pd.concat(bk, ignore_index=True) if bk else pd.DataFrame(columns=["create_time", "metric", "file_value", "symbol"])
    joined: dict[int, pd.DataFrame] = {}
    per_metric: dict[str, dict[int, dict]] = {m: {} for m in METRICS}
    if len(lv_day) and len(bk):
        tolmap = pd.Series({m: TOL_BY_METRIC.get(m, tol) for m in METRICS})
        # 날짜 경계: offset만큼 밀린 행도 맞출 수 있게 앞뒤 1시간까지 본다 (맞추는 기준은 그날 백필 행)
        pad = pd.Timedelta(hours=1)
        lv_win = lv_all[(lv_all["ts_time"] >= d0 - pad) & (lv_all["ts_time"] < d1 + pad)]
        for off in OFFSETS:
            lv = lv_win.assign(create_time=(lv_win["ts_time"] + pd.Timedelta(seconds=off)).dt.ceil("5min"))
            j = lv.merge(bk, on=["symbol", "metric", "create_time"], how="inner")
            fv = j["file_value"].astype(float)
            j["rel"] = (j["value"].astype(float) - fv).abs() / fv.abs().clip(lower=1e-12)
            j["agree"] = j["rel"] <= j["metric"].map(tolmap)
            joined[off] = j
            g = j.groupby("metric")["agree"].agg(["size", "sum"])
            for m in METRICS:
                n, a = (int(g.loc[m, "size"]), int(g.loc[m, "sum"])) if m in g.index else (0, 0)
                per_metric[m][off] = {"joined": n, "values_agree": a}
            used = j[~j["metric"].isin(disabled)]
            rep["offset_matches"][str(off)] = {"joined": int(len(used)), "values_agree": int(used["agree"].sum())}
    best_off = _pick_offset({int(k): v for k, v in rep["offset_matches"].items()}, offset_cfg, min_matched)
    rep["best_offset_sec"] = best_off
    results = {}
    for m in METRICS:
        info = {"pass": False}
        mbest = _pick_offset(per_metric[m], offset_cfg, min_matched)
        rep["offset_by_metric"][m] = {"best_offset_sec": mbest,
                                      "candidates": {str(o): v for o, v in per_metric[m].items()}}
        off_used = mbest if mbest is not None else (offset_cfg if offset_cfg in joined else None)
        if off_used is not None:
            j = joined[off_used]
            jm = j[j["metric"] == m]
            mism = int((~jm["agree"]).sum())
            n_file = int(((bk["metric"] == m)).sum())
            n_live = int((lv_day["metric"] == m).sum())
            rate = mism / len(jm) if len(jm) else None
            revs = int(lv_day.loc[lv_day["metric"] == m, "revised"].sum())   # 그날 행 중 나중에 값이 바뀐 행 수
            info.update({
                "matched": int(len(jm)), "mismatches": mism,
                "mismatch_rate": round(rate, 6) if rate is not None else None,
                "max_rel_diff": float(jm["rel"].max()) if len(jm) else None,
                "missing_in_live": max(n_file - len(jm), 0), "live_rows_day": n_live,
                "revisions": revs, "best_offset_sec": mbest, "tolerance_rel": TOL_BY_METRIC.get(m, tol),
            })
            reasons = []
            if m in disabled:
                reasons.append("사용 중지 지표 — 실시간·백필 대응 미확정 (숫자는 진단용)")
            if len(jm) < min_matched:
                reasons.append(f"맞춘 행 {len(jm)} < {min_matched}")
            if rate is not None and rate > max_mismatch_rate:
                reasons.append(f"불일치율 {rate:.4%} > {max_mismatch_rate:.2%}")
            if mbest != offset_cfg:
                reasons.append(f"시각 offset 실측 {mbest}s ≠ 설정 {offset_cfg}s")
            if revs:
                reasons.append(f"실시간 값이 나중에 바뀐 횟수 {revs} (실시간 피처 부적합 후보)")
            info["why_not"] = reasons
            info["pass"] = not reasons
        else:
            info["why_not"] = ["그날 실시간 행과 백필 행이 둘 다 있어야 대조 가능"]
        if m in disabled:
            info["disabled"] = True
        results[m] = info
    feat_root = Path(feat_root)
    state, events = trustmod.update(load_trust(feat_root), day, results, best_off, offset_cfg)
    state["updated_at"] = rep["generated_at"]
    for m in METRICS:
        ms = state["metrics"][m]
        rep["metrics"][m] = {**results[m], "trusted": ms["trusted"], "streak": ms["streak"],
                             "need_days": state["required_days"]}
    rep["trust_events"] = events
    for e in events:
        append_jsonl(Path(raw_root) / "_alerts.jsonl", {"at": rep["generated_at"], "component": "metrics_trust", **e})
    rp = feat_root / "_reports" / f"metrics_daily_{day}.json"
    write_json_atomic(rp, rep)
    write_json_atomic(feat_root / "_state" / "binance_metrics_trust.json", state)
    rep["report_file"] = str(rp)
    return rep


def print_human(r: dict) -> None:
    print(f"== 바이낸스 metrics 일일 보고 {r['date']} (생성 {r['generated_at']})")
    print("공개 지연(초, 처음 받은 시각 − 행 시각):")
    for m, v in r["delay_sec"].items():
        print(f"  {m:16s} {v}")
    print(f"백필 create_time 기준 알려진 시각(초) — 백필 규칙은 create_time + {r['backfill_lag_min']}분:")
    for m, v in r["known_after_create_sec"].items():
        print(f"  {m:16s} {v}")
    if r["backfill_rule_review_needed"]:
        print(f"  ⚠ 95%가 규칙을 넘는 지표 {r['backfill_rule_late_metrics']} → 백필 규칙 재검토 필요 (설계 세션)")
    print(f"시각 맞춤(사용 중 지표 합): 실측 offset {r['best_offset_sec']}초 (설정 {r['configured_offset_sec']}초)")
    for m, v in r["offset_by_metric"].items():
        c = {o: f"{x['values_agree']}/{x['joined']}" for o, x in v["candidates"].items() if x["values_agree"]}
        print(f"  {m:16s} 실측 {v['best_offset_sec']}초  후보별 일치/맞춤 {c}")
    print(f"대조 (상대 오차 기준 지표별 {r['tolerance_by_metric']}):")
    for m, v in r["metrics"].items():
        day_mark = "통과" if v["pass"] else "실패"
        mark = "믿을 수 있음" if v["trusted"] else f"아직 아님 (연속 통과 {v['streak']}/{v['need_days']}일)"
        print(f"  {m:16s} 맞춘 {v.get('matched')}  불일치 {v.get('mismatches')}  최대 상대차 {v.get('max_rel_diff')}  "
              f"수정 {v.get('revisions')}  → 오늘 {day_mark}, {mark}  {'; '.join(v.get('why_not') or [])}")
    for e in r.get("trust_events", []):
        print(f"  [{e['severity']}] {e['type']} {e['metric']} — {e.get('note', '')}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="omniscope.tools.metrics_daily")
    ap.add_argument("--date", default=None, help="UTC 날짜 (기본: 어제)")
    ap.add_argument("--raw-root", default="data/raw")
    ap.add_argument("--feat-root", default="data/features")
    ap.add_argument("--tolerance", type=float, default=1e-4)
    ap.add_argument("--live-ts-offset-sec", type=int, default=LIVE_TS_OFFSET_SEC)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    day = args.date or (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    r = run(Path(args.raw_root), Path(args.feat_root), day, args.tolerance, args.live_ts_offset_sec)
    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=1, default=str))
    else:
        print_human(r)
    return 0


if __name__ == "__main__":
    sys.exit(main())
