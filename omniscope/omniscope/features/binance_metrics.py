"""바이낸스 metrics 피처 출구 파일 (설계안 R3, O-7).

출력: data/features/5m/binance/{COIN}/{YYYY-MM}.feather
컬럼:
  bar_time                  5분봉 시작 (UTC, AAS 캔들 date와 같은 기준)
  om_oi_coin, om_oi_usd, om_ls_top_acct, om_ls_top_pos, om_ls_global_acct, om_taker_ratio
  {각 피처}_ok              0/1 — 이 봉이 닫힐 때(bar_time+5분) 이 값을 정상적으로 알 수 있었는지
감사 컬럼 (AUDIT_COLUMNS — **피처가 아님. 모델 입력에 넣지 말 것**, 설계안 §10-1-2):
  om_metrics_available_at   이 봉에 쓴 값들이 실제로 알려진 시각 중 가장 늦은 것 (미래 누설 검사용)
  om_metrics_live           0 = 백필 파일 값, 1 = 실시간 수집 값 (최근 구간에만 1 → 모델이 "지금이 언제인지"
                            배우는 통로가 되므로 피처로 쓰면 시간 누설)
  AAS 피처 로더는 om_* 중 AUDIT_COLUMNS를 명시적으로 빼야 한다. 목록은 출구 폴더의 _schema.json에도 적어 둔다.

시점 규칙 (R3(b), 추가 답변 2~3 → **0.3판(2026-11-14) 실측으로 고침**, OMNISCOPE_METRICS_TIMING_FINDING.md):
  - 실측(서버 11-09~12): 백필 파일의 create_time = C 행 값 = 실시간 API의 timestamp = C+5분 행 값,
    그 행을 실시간으로 처음 받는 시각 = timestamp + 약 6분 → **C 값은 C + 약 11분에야 알 수 있다.**
    옛 규칙(C+5분)은 약 6분(1~2봉) 미래를 봤다.
  - 백필 행: available_at = ceil5(create_time) + **15분**(BuildConfig.backfill_lag_min). 5분 봉 격자에서는
    "C+11분"과 같은 봉에 쓰이므로 실시간과 같은 값이 같은 봉에 들어간다. 같은 create_time 여러 행이면 마지막 행.
  - 실시간 행: create_time = ceil5(timestamp − 5분) (live_ts_offset_sec = −300, 매일 대조가 실측),
    available_at = 그 행을 처음 받은 observed_at. 값도 처음 받은 값 (나중에 바뀌면 revision으로 집계).
  - 봉 t에는 available_at ≤ t+5분인 값 중 create_time이 가장 늦은 값을 쓴다 (마지막 값 유지).
    → 정상이면 봉 t의 값은 create_time = t−10분 행.
  - 신선도: bar_time − create_time ≤ 25분 (정상 10분 + 빠진 행 3칸까지). 넘으면 _ok=0, 값은 비움(NaN).
  - 사용 중지 지표(BuildConfig.disabled_metrics, 지금은 taker_ratio): 실시간 값과 백필 값의 대응이 확인되지 않아
    전 구간 _ok=0·값 비움. 컬럼은 규격 유지를 위해 남긴다.
  - 백필 구간(마지막 백필 날짜까지)은 백필 값만, 그 뒤는 실시간 값만 쓴다 (한 시각에 출처 하나).
  - 실시간 값은 그 날짜에 그 지표가 "믿을 수 있음" 상태였을 때만 _ok=1 (O-7, 규칙은 trust.py:
    처음 3일 연속 통과, 실패한 날부터 해제, 판정이 2일 넘게 멈추면 해제).
"""
from __future__ import annotations

import io
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from ..raw_collector.rawfile import iter_lines, iter_text_lines, write_json_atomic
from . import trust as trustmod

log = logging.getLogger("features.binance_metrics")

PERIOD = pd.Timedelta(minutes=5)
BACKFILL_LAG_MIN = 15          # [제안] 실측: create_time + 약 11분에 알려짐 → 5분 격자로 올림
LIVE_TS_OFFSET_SEC = -300      # 실측(11-09~12): 실시간 timestamp − 5분 = 백필 create_time
FRESHNESS_MIN = 25             # 정상 나이 10분 + 빠진 행 3칸
DISABLED_METRICS = ("taker_ratio",)   # 대응 미확정 — 전 구간 _ok=0
METRICS = ["oi_coin", "oi_usd", "ls_top_acct", "ls_top_pos", "ls_global_acct", "taker_ratio"]
FEATURE_COLUMNS = [f"om_{m}" for m in METRICS]
OK_COLUMNS = [f"om_{m}_ok" for m in METRICS]
AUDIT_COLUMNS = ["om_metrics_available_at", "om_metrics_live"]   # 피처 아님 — 모델 입력 금지
SCHEMA = {
    "schema": "omniscope.features.5m.binance", "version": "0.3.0",
    "time_column": "bar_time", "feature_columns": FEATURE_COLUMNS, "ok_columns": OK_COLUMNS,
    "audit_columns": AUDIT_COLUMNS,
    "rules": {
        "audit_columns": "피처가 아님. 모델 입력·학습에 넣지 말 것 (om_metrics_live는 시간 누설 통로)",
        "ok": "_ok=0이면 값은 비어 있음(NaN). 0으로 채우지 말 것",
        "time": "봉 t의 값은 bar_time+5분까지 알려진 값만 (om_metrics_available_at ≤ bar_time+5분)",
        "backfill_available_at": f"create_time + {BACKFILL_LAG_MIN}분 (0.3.0: 실측으로 +5분에서 고침 — 0.2.x 파일은 약 6분 미래 누설)",
        "live_create_time": f"ceil5(timestamp {LIVE_TS_OFFSET_SEC:+d}초)",
        "freshness": f"bar_time − create_time ≤ {FRESHNESS_MIN}분",
        "disabled_metrics": "대응 미확정 지표는 전 구간 _ok=0, 값 비움",
    },
    "disabled_metrics": list(DISABLED_METRICS),
    "changes": {"0.3.0": "2026-11-14 백필 available_at +5분→+15분, 실시간 offset 0→−300초, 신선도 15→25분, "
                         "taker_ratio 사용 중지. 0.2.x로 만든 파일은 전부 다시 만들 것"},
}
CSV_COL = {
    "sum_open_interest": "oi_coin",
    "sum_open_interest_value": "oi_usd",
    "count_toptrader_long_short_ratio": "ls_top_acct",
    "sum_toptrader_long_short_ratio": "ls_top_pos",
    "count_long_short_ratio": "ls_global_acct",
    "sum_taker_long_short_vol_ratio": "taker_ratio",
}
# 실시간 엔드포인트 응답 필드 → 지표  [추정 — 매일 대조로 검증]
LIVE_FIELD = {
    ("openInterestHist", "sumOpenInterest"): "oi_coin",
    ("openInterestHist", "sumOpenInterestValue"): "oi_usd",
    ("topLongShortAccountRatio", "longShortRatio"): "ls_top_acct",
    ("topLongShortPositionRatio", "longShortRatio"): "ls_top_pos",
    ("globalLongShortAccountRatio", "longShortRatio"): "ls_global_acct",
    ("takerlongshortRatio", "buySellRatio"): "taker_ratio",
}


@dataclass
class BuildConfig:
    freshness_min: int = FRESHNESS_MIN
    live_ts_offset_sec: int = LIVE_TS_OFFSET_SEC   # 실시간 timestamp + offset = 백필 create_time (매일 대조가 실측)
    backfill_lag_min: int = BACKFILL_LAG_MIN       # 백필 행 available_at = create_time + 이 값
    disabled_metrics: tuple = DISABLED_METRICS


def coin_of(symbol: str) -> str:
    return symbol[:-4] if symbol.endswith("USDT") else symbol


def ceil5(ts: pd.Series) -> pd.Series:
    return ts.dt.ceil("5min")


# ---------------- 읽기 ----------------
def load_backfill(raw_root: Path, symbols: set[str] | None = None, days: set[str] | None = None,
                  lag_min: int = BACKFILL_LAG_MIN) -> tuple[dict[str, pd.DataFrame], dict]:
    """백필 원본 → 심볼별 DataFrame[create_time, available_at, metric...]. 처리 통계도 돌려준다.

    symbols·days로 거르면 해당 줄만 CSV를 푼다 (메모리 절약: 코인 하나씩 부르는 것을 권장)."""
    parts: dict[str, list[pd.DataFrame]] = {}
    stats = {"files": 0, "days": 0, "rows": 0, "dup_rows": 0, "ceiled_rows": 0, "bad_csv": 0}
    last_day: dict[str, str] = {}
    for f in sorted((Path(raw_root) / "backfill" / "binance_metrics").glob("*.jsonl.zst")):
        stats["files"] += 1
        for text in iter_text_lines(f):
            if symbols and not any(f'"symbol":"{x}"' in text[:600] for x in symbols):
                continue
            try:
                ln = json.loads(text)
            except json.JSONDecodeError:
                stats["bad_csv"] += 1
                continue
            req = ln.get("request") or {}
            sym = req.get("symbol")
            if not sym or (symbols and sym not in symbols):
                continue
            if days and req.get("date") not in days:
                continue
            try:
                df = pd.read_csv(io.StringIO(ln["raw"]["csv"]))
            except Exception:  # noqa: BLE001
                stats["bad_csv"] += 1
                continue
            stats["days"] += 1
            df = df.rename(columns=CSV_COL)
            df["create_time"] = pd.to_datetime(df["create_time"], utc=True)
            parts.setdefault(sym, []).append(df[["create_time"] + METRICS])
            d = req.get("date")
            if d and d > last_day.get(sym, ""):
                last_day[sym] = d
    out = {}
    for sym, dfs in parts.items():
        df = pd.concat(dfs, ignore_index=True)
        stats["rows"] += len(df)
        before = len(df)
        df = df.drop_duplicates("create_time", keep="last")
        stats["dup_rows"] += before - len(df)
        c = ceil5(df["create_time"])
        stats["ceiled_rows"] += int((c != df["create_time"]).sum())
        df["create_time"] = c
        df = df.drop_duplicates("create_time", keep="last").sort_values("create_time")
        df["available_at"] = df["create_time"] + pd.Timedelta(minutes=lag_min)
        df.attrs["last_day"] = last_day.get(sym)
        out[sym] = df.reset_index(drop=True)
    stats["last_day"] = last_day
    return out, stats


def load_live(raw_root: Path, cfg: BuildConfig, symbols: set[str] | None = None) -> tuple[dict[str, pd.DataFrame], dict]:
    """실시간 원본 → 심볼별 DataFrame[create_time, available_at(지표별), metric...].

    지표마다 다른 엔드포인트라 available_at도 지표마다 다르다 → 긴 형식(long)으로 돌려준다:
    columns = symbol, metric, ts(원래 timestamp), create_time, available_at, value, revised
    revised = 처음 받은 값과 다른 값이 나중에 한 번이라도 온 행 (일일 보고가 그날 행만 센다)
    """
    first: dict[tuple, tuple] = {}
    revisions: dict[str, int] = {m: 0 for m in METRICS}
    revised: set[tuple] = set()
    n_lines = 0
    for f in sorted((Path(raw_root) / "binance_metrics").rglob("*.jsonl.zst")):
        for ln in iter_lines(f):
            r = ln.get("raw") or {}
            if r.get("poll") != "binance_metrics" or r.get("status") != 200 or not isinstance(r.get("resp"), list):
                continue
            n_lines += 1
            obs = ln["observed_at"]
            ep = r.get("endpoint")
            for row in r["resp"]:
                sym = row.get("symbol") or r.get("symbol")
                if symbols and sym not in symbols:
                    continue
                for (e, fld), metric in LIVE_FIELD.items():
                    if e != ep or fld not in row:
                        continue
                    key = (sym, metric, int(row["timestamp"]))
                    val = float(row[fld])
                    if key not in first:
                        first[key] = (obs, val)
                    elif obs < first[key][0]:
                        if first[key][1] != val:
                            revisions[metric] += 1
                            revised.add(key)
                        first[key] = (obs, val)
                    elif first[key][1] != val:
                        revisions[metric] += 1
                        revised.add(key)
    if not first:
        return {}, {"lines": n_lines, "rows": 0, "revisions": revisions}
    df = pd.DataFrame([(k[0], k[1], k[2], v[0], v[1]) for k, v in first.items()],
                      columns=["symbol", "metric", "ts", "observed_at", "value"])
    df["revised"] = [k in revised for k in first]
    df["ts_time"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
    df["create_time"] = ceil5(df["ts_time"] + pd.Timedelta(seconds=cfg.live_ts_offset_sec))
    df["available_at"] = pd.to_datetime(df["observed_at"], utc=True, format="ISO8601")
    out = {s: g.drop(columns=["symbol"]).reset_index(drop=True) for s, g in df.groupby("symbol")}
    return out, {"lines": n_lines, "rows": len(df), "revisions": revisions}


# ---------------- 봉 맞추기 ----------------
def _asof_best(rec: pd.DataFrame, decision: pd.Series) -> pd.DataFrame:
    """rec[create_time, available_at, value] → 각 결정 시각에 알려진 값 중 create_time 최대인 행."""
    rec = rec.sort_values(["available_at", "create_time"]).reset_index(drop=True)
    ct = rec["create_time"].values.astype("datetime64[ns]").view("int64")
    runmax = np.maximum.accumulate(ct)
    # 알려진 순서대로 훑으면서 지금까지 본 것 중 create_time이 가장 늦은 행의 번호
    pick = np.maximum.accumulate(np.where(ct == runmax, np.arange(len(ct)), 0))
    keyed = pd.DataFrame({"available_at": rec["available_at"].values, "pick": pick})
    left = pd.DataFrame({"decision": decision.values}).reset_index()
    m = pd.merge_asof(left.sort_values("decision"), keyed.sort_values("available_at"),
                      left_on="decision", right_on="available_at", direction="backward")
    m = m.sort_values("index").reset_index(drop=True)
    got = rec.iloc[m["pick"].fillna(0).astype(int).values].reset_index(drop=True)
    has = m["pick"].notna().values
    return pd.DataFrame({
        "create_time": np.where(has, got["create_time"].values, np.datetime64("NaT", "ns")),
        "available_at": np.where(has, got["available_at"].values, np.datetime64("NaT", "ns")),
        "value": np.where(has, got["value"].values, np.nan),
    })


def build_symbol(bars: pd.DatetimeIndex, back: pd.DataFrame | None, live: pd.DataFrame | None,
                 cutoff: pd.Timestamp | None, trusted: dict[str, bool], cfg: BuildConfig) -> pd.DataFrame:
    decision = pd.Series(bars + PERIOD)
    out = pd.DataFrame({"bar_time": bars})
    avail_cols = []
    live_flag = np.zeros(len(bars), dtype=np.uint8)
    fresh = pd.Timedelta(minutes=cfg.freshness_min)
    for m in METRICS:
        recs = []
        if m in cfg.disabled_metrics:      # 대응 미확정 — 값도 주지 않는다
            out[f"om_{m}"] = np.nan
            out[f"om_{m}_ok"] = np.uint8(0)
            continue
        if back is not None and len(back):
            b = back[["create_time", "available_at", m]].rename(columns={m: "value"})
            if cutoff is not None:
                b = b[b["create_time"] < cutoff]
            b = b.assign(live=0)
            recs.append(b)
        if live is not None and len(live):
            l_ = live[live["metric"] == m][["create_time", "available_at", "value"]]
            if cutoff is not None:
                l_ = l_[l_["create_time"] >= cutoff]
            recs.append(l_.assign(live=1))
        col = f"om_{m}"
        if not recs:
            out[col] = np.nan
            out[f"{col}_ok"] = np.uint8(0)
            continue
        rec = pd.concat(recs, ignore_index=True).dropna(subset=["value"])
        rec["value"] = rec["value"].astype(float)
        islive = rec[["create_time", "live"]]
        best = _asof_best(rec[["create_time", "available_at", "value"]], decision)
        ct = pd.to_datetime(best["create_time"], utc=True)
        age = pd.Series(bars, dtype="datetime64[ns, UTC]") - ct
        ok = best["value"].notna() & (age <= fresh) & (age >= pd.Timedelta(0))
        lv = ct.isin(set(islive.loc[islive["live"] == 1, "create_time"]))
        spec = trusted.get(m, False)
        if callable(spec):
            ds = ct.dt.strftime("%Y-%m-%d")
            amap = {u: bool(spec(datetime.fromisoformat(u).date())) for u in ds.dropna().unique()}
            allow = ds.map(amap).fillna(False).astype(bool)
            ok = ok & (~lv | allow)
        elif not spec:
            ok = ok & ~lv
        out[col] = np.where(ok, best["value"], np.nan)
        out[f"{col}_ok"] = ok.astype(np.uint8).values
        av = pd.to_datetime(best["available_at"], utc=True).where(ok)
        out[f"_av_{m}"] = av.values
        avail_cols.append(f"_av_{m}")
        live_flag |= (lv & ok).astype(np.uint8).values
    out["om_metrics_available_at"] = out[avail_cols].max(axis=1) if avail_cols else pd.NaT
    out["om_metrics_live"] = live_flag
    out = out.drop(columns=avail_cols)
    out["om_metrics_available_at"] = pd.to_datetime(out["om_metrics_available_at"], utc=True)
    return out


def backfill_symbols(raw_root: Path) -> set[str]:
    """백필 상태 파일에서 심볼 목록 (원본을 다 풀지 않고)."""
    try:
        st = json.loads((Path(raw_root) / "backfill" / "_state" / "binance_metrics.json").read_text())
        return {k for k in st if k.endswith("USDT")}
    except (FileNotFoundError, json.JSONDecodeError):
        out = set()
        for f in sorted((Path(raw_root) / "backfill" / "binance_metrics").glob("*.jsonl.zst")):
            for ln in iter_lines(f):
                s = (ln.get("request") or {}).get("symbol")
                if s:
                    out.add(s)
        return out


def load_trust(feat_root: Path) -> dict:
    try:
        return json.loads((Path(feat_root) / "_state" / "binance_metrics_trust.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def build(raw_root: Path, feat_root: Path, cfg: BuildConfig, symbols: list[str] | None = None,
          end: datetime | None = None, months: list[str] | None = None) -> dict:
    raw_root, feat_root = Path(raw_root), Path(feat_root)
    want = set(symbols) if symbols else None
    live, lstats = load_live(raw_root, cfg, want)
    if want is None:
        want = set(live) | backfill_symbols(raw_root)
    bstats = {"files": 0, "days": 0, "rows": 0, "dup_rows": 0, "ceiled_rows": 0, "bad_csv": 0, "last_day": {}}
    trust = trustmod.normalize(load_trust(feat_root))
    trusted = {m: trustmod.live_ok_dates(trust, m) for m in METRICS}
    trusted_now = {m: bool(trust["metrics"].get(m, {}).get("trusted")) for m in METRICS}
    if trust.get("live_ts_offset_sec") is not None and trust["live_ts_offset_sec"] != cfg.live_ts_offset_sec:
        log.warning("대조 결과 offset=%s 인데 설정은 %s — 실시간 값을 믿지 않음", trust["live_ts_offset_sec"],
                    cfg.live_ts_offset_sec)
        trusted = {m: False for m in METRICS}
        trusted_now = {m: False for m in METRICS}
    end_ts = pd.Timestamp(end or datetime.now(UTC)).floor("5min") - PERIOD  # 마지막 닫힌 봉
    report = {"generated_at": datetime.now(UTC).isoformat(), "backfill": bstats,
              "live": lstats, "trusted": trusted_now, "symbols": {}, "schema_version": SCHEMA["version"],
              "config": {"backfill_lag_min": cfg.backfill_lag_min, "live_ts_offset_sec": cfg.live_ts_offset_sec,
                         "freshness_min": cfg.freshness_min, "disabled_metrics": list(cfg.disabled_metrics)},
              "months": months or "all"}
    write_json_atomic(feat_root / "5m" / "binance" / "_schema.json", SCHEMA)
    for sym in sorted(want):
        back, st1 = load_backfill(raw_root, {sym}, lag_min=cfg.backfill_lag_min)   # 코인 하나씩 (메모리 한도 안)
        for k in ("days", "rows", "dup_rows", "ceiled_rows", "bad_csv"):
            bstats[k] += st1[k]
        bstats["files"] = st1["files"]
        bstats["last_day"].update(st1["last_day"])
        b = back.get(sym)
        lv = live.get(sym)
        if b is None and lv is None:
            continue
        last_day = (b.attrs.get("last_day") if b is not None else None)
        cutoff = pd.Timestamp(last_day, tz="UTC") + pd.Timedelta(days=1) if last_day else None
        starts = [x for x in [b["create_time"].min() if b is not None and len(b) else None,
                              lv["create_time"].min() if lv is not None and len(lv) else None] if x is not None]
        start = min(starts).floor("5min")
        bars = pd.date_range(start, end_ts, freq="5min", tz="UTC")
        if months:
            bars = bars[bars.strftime("%Y-%m").isin(months)]
        if len(bars) == 0:
            continue
        df = build_symbol(bars, b, lv, cutoff, trusted, cfg)
        cdir = feat_root / "5m" / "binance" / coin_of(sym)
        cdir.mkdir(parents=True, exist_ok=True)
        written = 0
        for mon, g in df.groupby(df["bar_time"].dt.strftime("%Y-%m")):
            tmp = cdir / f".{mon}.feather.tmp"
            g.reset_index(drop=True).to_feather(tmp)
            tmp.replace(cdir / f"{mon}.feather")
            written += 1
        okr = {m: round(float(df[f"om_{m}_ok"].mean()), 4) for m in METRICS}
        report["symbols"][sym] = {"bars": len(df), "months_written": written, "cutoff": str(cutoff),
                                  "ok_rate": okr, "live_bars": int(df["om_metrics_live"].sum())}
    rp = feat_root / "_reports" / f"binance_metrics_build_{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
    write_json_atomic(rp, report)
    report["report_file"] = str(rp)
    return report


def main(argv=None) -> int:
    import argparse
    import sys

    ap = argparse.ArgumentParser(prog="omniscope.features.binance_metrics")
    ap.add_argument("--raw-root", default="data/raw")
    ap.add_argument("--feat-root", default="data/features")
    ap.add_argument("--symbols", default=None)
    ap.add_argument("--months", default=None, help="예: 2026-11 (쉼표 구분). 기본 전체")
    ap.add_argument("--live-ts-offset-sec", type=int, default=LIVE_TS_OFFSET_SEC)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    rep = build(Path(args.raw_root), Path(args.feat_root), BuildConfig(live_ts_offset_sec=args.live_ts_offset_sec),
                args.symbols.split(",") if args.symbols else None,
                months=args.months.split(",") if args.months else None)
    print(json.dumps({k: v for k, v in rep.items() if k != "symbols"}, ensure_ascii=False, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
