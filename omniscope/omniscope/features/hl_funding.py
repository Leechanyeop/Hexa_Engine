"""HL 펀딩 피처 출구 파일 (설계 세션 지시 11-10, `AAS_RULES_BACKTEST_RULING.md` 1번, D-020 규칙).

출력: data/features/1h/hl/{COIN}/{YYYY-MM}.feather   (서버 실제 위치 /srv/hexad-data/omniscope/features/1h/hl/…)
컬럼:
  bar_time                       1시간봉 시작 (UTC)
  om_hl_funding_rate             이 봉이 닫힐 때(bar_time+1시간) 알 수 있는 가장 최근 **정산된** 시간당 펀딩률
  om_hl_funding_ok               0/1 — 정상적으로 알 수 있었는지. 0이면 값은 비어 있음(NaN, 0으로 채우지 말 것)
감사 컬럼 (피처 아님 — 모델 입력 금지, `_schema.json`의 audit_columns):
  om_hl_funding_available_at     쓴 값이 실제로 알려진 시각 (항상 ≤ bar_time+1시간 — 테스트로 확인)
  source_kind                    "backfill" | "live" (최근 구간에만 live → 시간 누설 통로라 피처 금지)

시점 규칙:
  - HL 펀딩은 1시간마다 정산(백필 원본 `time`, 정각 + 수십 ms). **정산 시각 뒤에만 available**:
      available_at = 정산 시각 + publish_lag(기본 1분, 명세 v1.2 §12 "펀딩 이력 = 정산 시각 + 1분")
  - 봉 t(=t~t+1h)에는 available_at ≤ t+1h 인 정산값 중 가장 늦은 것 → 보통 "정각 t에 정산된 값"
  - 신선도: (t+1h) − 정산 시각 ≤ max_age(기본 1시간 5분). 정산이 한 번이라도 빠지면 그 봉은 _ok=0 (빈 칸 = _ok=0)
  - 백필 원본(fundingHistory) 구간은 백필 값만. 코인별 마지막 백필 정산 시각 뒤는 실시간 값만 (한 시각에 출처 하나)
  - 실시간 값: 0단계 수집기의 metaAndAssetCtxs(1분마다)에서 정산 시각 H 직전 5분 안의 마지막 `funding` 값을
    "H에 정산될 값"으로 본다 `[확인 필요: ctx.funding = 다음 정산 예정값인지 → 매일 대조로 실측, offset −1h·0·+1h]`.
    available_at = max(그 값을 받은 시각, H + publish_lag) (정산 전에 쓰지 않음)
  - 실시간 값은 그날 "믿을 수 있음" 판정(trust.py, 처음 3일 연속 통과, `_state/hl_funding_trust.json`)일 때만 _ok=1
  - 월 파일은 하루 1회(daily.sh)만 다시 쓴다. 임시 파일에 쓴 뒤 이름 바꾸기(원자적 교체) — 읽는 쪽은 반쪽 파일을 보지 않음
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from ..raw_collector.rawfile import iter_text_lines, write_json_atomic
from . import trust as trustmod

log = logging.getLogger("features.hl_funding")

BAR = pd.Timedelta(hours=1)
METRIC = "hl_funding"                        # trust 상태 키
FEATURE_COLUMNS = ["om_hl_funding_rate"]
OK_COLUMNS = ["om_hl_funding_ok"]
AUDIT_COLUMNS = ["om_hl_funding_available_at", "source_kind"]   # 피처 아님 — 모델 입력 금지
SCHEMA = {
    "schema": "omniscope.features.1h.hl", "version": "0.3.0",
    "time_column": "bar_time", "feature_columns": FEATURE_COLUMNS, "ok_columns": OK_COLUMNS,
    "audit_columns": AUDIT_COLUMNS,
    "units": {"om_hl_funding_rate": "시간당 펀딩률 (소수, 예 0.0000125 = 0.00125%/시간)"},
    "rules": {
        "audit_columns": "피처가 아님. 모델 입력·학습에 넣지 말 것 (source_kind는 시간 누설 통로)",
        "ok": "_ok=0이면 값은 비어 있음(NaN). 0으로 채우지 말 것",
        "time": "봉 t의 값은 bar_time+1시간까지 알려진 정산값만 (om_hl_funding_available_at ≤ bar_time+1시간)",
        "settlement": "정산 시각 뒤에만 available (정산 시각 + 1분)",
    },
}
TRUST_FILE = "hl_funding_trust.json"


@dataclass
class HLBuildConfig:
    publish_lag: pd.Timedelta = pd.Timedelta(minutes=1)
    max_age: pd.Timedelta = pd.Timedelta(hours=1, minutes=5)
    live_window: pd.Timedelta = pd.Timedelta(minutes=5)     # 정산 직전 몇 분 안의 ctx 값을 쓸지
    live_offset_h: int = 0                                  # 대조 실측 결과 (ctx 값이 어느 정산에 해당하는지)
    delisted_tail: pd.Timedelta = pd.Timedelta(hours=24)    # 마지막 정산 뒤 봉을 얼마나 더 만들지(상폐 코인)


def safe_name(coin: str) -> str:
    return coin.replace("/", "_").replace(":", "_").replace("\\", "_")


def hour_ceil(ts: pd.Series) -> pd.Series:
    return ts.dt.ceil("1h")


# ---------------- 원본 읽기 ----------------
def load_backfill(raw_root: Path, coins: set[str] | None = None) -> tuple[dict[str, pd.DataFrame], dict]:
    """백필 원본 전체를 한 번만 훑어 코인별 [ms, settle_time, rate] 표로. 같은 정산이 여러 번이면 마지막 줄.
    메모리: 코인별 numpy 배열로 모은다 (235코인 × 약 3.4만 정산 ≈ 800만 행에서 수백 MB 안)."""
    acc_t: dict[str, list[np.ndarray]] = {}
    acc_r: dict[str, list[np.ndarray]] = {}
    st = {"files": 0, "lines": 0, "bad_lines": 0, "rows": 0, "dup_rows": 0, "coins": 0}
    for f in sorted((Path(raw_root) / "backfill" / "hl_funding").glob("*.jsonl.zst")):
        st["files"] += 1
        for text in iter_text_lines(f):
            try:
                ln = json.loads(text)
            except json.JSONDecodeError:
                st["bad_lines"] += 1
                continue
            raw = ln.get("raw")
            if not isinstance(raw, list):
                continue
            st["lines"] += 1
            by: dict[str, tuple[list, list]] = {}
            for r in raw:
                c = r.get("coin") or (ln.get("request") or {}).get("coin")
                if coins and c not in coins:
                    continue
                try:
                    t, rate = int(r["time"]), float(r["fundingRate"])
                except (KeyError, TypeError, ValueError):
                    st["bad_lines"] += 1
                    continue
                tt, rr = by.setdefault(c, ([], []))
                tt.append(t)
                rr.append(rate)
            for c, (tt, rr) in by.items():
                acc_t.setdefault(c, []).append(np.asarray(tt, dtype=np.int64))
                acc_r.setdefault(c, []).append(np.asarray(rr, dtype=np.float64))
    out: dict[str, pd.DataFrame] = {}
    for c in acc_t:
        t = np.concatenate(acc_t[c])
        r = np.concatenate(acc_r[c])
        st["rows"] += len(t)
        # 마지막 줄 우선: 뒤집어서 처음 나온 것 = 원래 마지막
        rev_t, rev_r = t[::-1], r[::-1]
        u, idx = np.unique(rev_t, return_index=True)
        st["dup_rows"] += len(t) - len(u)
        out[c] = pd.DataFrame({"ms": u, "settle_time": pd.to_datetime(u, unit="ms", utc=True), "rate": rev_r[idx]})
        acc_t[c] = acc_r[c] = None
    st["coins"] = len(out)
    return out, st


def live_files(raw_root: Path, days: set[str] | None) -> list[Path]:
    base = Path(raw_root) / "hl_market"
    out = []
    for d in sorted(base.glob("????-??-??")):
        if days is None or d.name in days:
            out += sorted(d.glob("[0-2][0-9].jsonl.zst"))
    return out


def load_live(raw_root: Path, cfg: HLBuildConfig, days: set[str] | None = None,
              coins: set[str] | None = None) -> tuple[pd.DataFrame, dict]:
    """0단계 원본의 metaAndAssetCtxs 줄 → 정산 시각 H별 [coin, settle_time, rate, available_at, observed_at].
    정산 시각 H = 관측 시각을 위로 올린 정각 (+ live_offset_h). H 직전 live_window 안의 마지막 관측만 쓴다."""
    recs = []
    st = {"files": 0, "polls": 0, "bad": 0}
    for f in live_files(raw_root, days):
        st["files"] += 1
        for text in iter_text_lines(f):
            if "metaAndAssetCtxs" not in text[:200]:
                continue
            try:
                ln = json.loads(text)
                resp = ln["raw"]["resp"]
                uni, ctxs = resp[0]["universe"], resp[1]
                obs = ln["observed_at"]
            except (json.JSONDecodeError, KeyError, IndexError, TypeError):
                st["bad"] += 1
                continue
            st["polls"] += 1
            for u, c in zip(uni, ctxs):
                name = u.get("name")
                if (coins and name not in coins) or c is None or c.get("funding") is None:
                    continue
                try:
                    recs.append((name, obs, float(c["funding"])))
                except (TypeError, ValueError):
                    st["bad"] += 1
    if not recs:
        return pd.DataFrame(columns=["coin", "settle_time", "rate", "available_at", "observed_at"]), st
    df = pd.DataFrame(recs, columns=["coin", "observed_at", "rate"])
    df["observed_at"] = pd.to_datetime(df["observed_at"], utc=True, format="ISO8601")
    h = df["observed_at"].dt.ceil("1h")
    h = h.where(h != df["observed_at"], h + BAR)            # 정각에 받은 값은 다음 정산 예정값
    df = df[(h - df["observed_at"]) <= cfg.live_window].copy()
    df["settle_time"] = h[df.index] + pd.Timedelta(hours=cfg.live_offset_h)
    df = df.sort_values("observed_at").drop_duplicates(["coin", "settle_time"], keep="last")
    df["available_at"] = np.maximum(df["observed_at"], df["settle_time"] + cfg.publish_lag)
    st["rows"] = len(df)
    return df[["coin", "settle_time", "rate", "available_at", "observed_at"]].reset_index(drop=True), st


# ---------------- 봉 맞추기 ----------------
def build_coin(bars: pd.DatetimeIndex, back: pd.DataFrame, live: pd.DataFrame | None,
               cfg: HLBuildConfig, live_ok=False) -> pd.DataFrame:
    """한 코인의 1시간봉 표. back/live: [settle_time, rate, (available_at)]. live_ok: bool 또는 날짜→bool 함수."""
    parts = []
    cutoff = back["settle_time"].max() if len(back) else None
    if len(back):
        b = back[["settle_time", "rate"]].copy()
        b["available_at"] = b["settle_time"] + cfg.publish_lag
        b["source_kind"] = "backfill"
        parts.append(b)
    if live is not None and len(live):
        lv = live[["settle_time", "rate", "available_at"]].copy()
        if cutoff is not None:
            lv = lv[lv["settle_time"] > cutoff]
        lv["source_kind"] = "live"
        parts.append(lv)
    out = pd.DataFrame({"bar_time": bars})
    if not parts:
        out["om_hl_funding_rate"] = np.nan
        out["om_hl_funding_ok"] = 0
        out["om_hl_funding_available_at"] = pd.NaT
        out["source_kind"] = None
        return out
    rec = pd.concat(parts, ignore_index=True).sort_values("available_at")
    # 같은 정산이 둘 다 있을 수 없도록 위에서 자름. 결정 시각 = 봉이 닫히는 때
    rec = rec.sort_values(["available_at", "settle_time"])
    rec["best_settle"] = rec["settle_time"].cummax()
    keep = rec[rec["settle_time"] == rec["best_settle"]].drop(columns=["best_settle"])
    keep = keep.rename(columns={"available_at": "av"})
    dec = pd.DataFrame({"bar_time": bars, "decision": bars + BAR})
    m = pd.merge_asof(dec.sort_values("decision"), keep, left_on="decision", right_on="av", direction="backward")
    age = m["decision"] - m["settle_time"]
    ok = m["rate"].notna() & (age <= cfg.max_age)
    lvmask = m["source_kind"] == "live"
    if callable(live_ok):
        ds = m["settle_time"].dt.strftime("%Y-%m-%d")
        amap = {u: bool(live_ok(datetime.fromisoformat(u).date())) for u in ds[lvmask].dropna().unique()}
        allow = ds.map(amap).fillna(False).astype(bool)
        ok = ok & (~lvmask | allow)
    elif not live_ok:
        ok = ok & ~lvmask
    out["om_hl_funding_rate"] = m["rate"].where(ok)
    out["om_hl_funding_ok"] = ok.astype("int8")
    out["om_hl_funding_available_at"] = m["av"].where(ok)
    out["source_kind"] = m["source_kind"].where(ok)
    return out


def load_trust(feat_root: Path) -> dict:
    p = Path(feat_root) / "_state" / TRUST_FILE
    try:
        return json.loads(p.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def write_months(df: pd.DataFrame, cdir: Path, months: list[str] | None) -> int:
    cdir.mkdir(parents=True, exist_ok=True)
    n = 0
    for mon, g in df.groupby(df["bar_time"].dt.strftime("%Y-%m")):
        if months and mon not in months:
            continue
        tmp = cdir / f".{mon}.feather.tmp"
        g.reset_index(drop=True).to_feather(tmp)
        tmp.replace(cdir / f"{mon}.feather")             # 원자적 교체 — 읽는 쪽은 옛 파일이나 새 파일만 봄
        n += 1
    return n


def build(raw_root: Path, feat_root: Path, cfg: HLBuildConfig | None = None, coins: list[str] | None = None,
          end: datetime | None = None, months: list[str] | None = None, live_days: set[str] | None = None) -> dict:
    cfg = cfg or HLBuildConfig()
    raw_root, feat_root = Path(raw_root), Path(feat_root)
    want = set(coins) if coins else None
    bg, bst = load_backfill(raw_root, want)
    end_ts = pd.Timestamp(end or datetime.now(UTC)).floor("1h") - BAR       # 마지막으로 닫힌 봉
    if live_days is None:                                                   # 백필이 끝난 날 이후만 훑음 (속도)
        last = min((g["settle_time"].max() for g in bg.values() if len(g)), default=None)
        start_day = (last.normalize() if last is not None else end_ts.normalize() - pd.Timedelta(days=2))
        live_days = {d.strftime("%Y-%m-%d") for d in pd.date_range(start_day, end_ts.normalize(), freq="1D")}
    live, lst = load_live(raw_root, cfg, live_days, want)
    trust = trustmod.normalize(load_trust(feat_root))
    live_ok = trustmod.live_ok_dates(trust, METRIC)
    trusted_now = bool(trust["metrics"].get(METRIC, {}).get("trusted"))
    if trust.get("live_ts_offset_sec") is not None and trust["live_ts_offset_sec"] != cfg.live_offset_h * 3600:
        log.warning("대조 offset 실측 %s ≠ 설정 %s — 실시간 값을 믿지 않음", trust["live_ts_offset_sec"],
                    cfg.live_offset_h * 3600)
        live_ok, trusted_now = False, False
    out_root = feat_root / "1h" / "hl"
    write_json_atomic(out_root / "_schema.json", SCHEMA)
    report = {"generated_at": datetime.now(UTC).isoformat(), "backfill": bst, "live": lst,
              "trusted": trusted_now, "config": {k: str(v) for k, v in cfg.__dict__.items()}, "coins": {}}
    lg = dict(tuple(live.groupby("coin"))) if len(live) else {}
    all_coins = sorted(set(bg) | set(lg))
    if want:
        all_coins = [c for c in all_coins if c in want]
    empty = pd.DataFrame({"ms": pd.Series(dtype="int64"), "settle_time": pd.Series(dtype="datetime64[ns, UTC]"),
                          "rate": pd.Series(dtype="float64")})
    for coin in all_coins:
        b = bg.pop(coin, empty)
        lv = lg.get(coin)
        starts = [x for x in (b["settle_time"].min() if len(b) else None,
                              lv["settle_time"].min() if lv is not None and len(lv) else None) if x is not None]
        lasts = [x for x in (b["settle_time"].max() if len(b) else None,
                             lv["settle_time"].max() if lv is not None and len(lv) else None) if x is not None]
        start = min(starts).floor("1h")
        stop = min(end_ts, max(lasts).floor("1h") + cfg.delisted_tail)
        bars = pd.date_range(start, stop, freq="1h", tz="UTC")
        if len(bars) == 0:
            continue
        df = build_coin(bars, b, lv, cfg, live_ok)
        n = write_months(df, out_root / safe_name(coin), months)
        gaps = int((df["om_hl_funding_ok"] == 0).sum())
        report["coins"][coin] = {"bars": len(df), "months_written": n, "ok_rate": round(float(df["om_hl_funding_ok"].mean()), 4),
                                 "ok0_bars": gaps, "live_bars": int((df["source_kind"] == "live").sum()),
                                 "first": str(bars[0]), "last": str(bars[-1]),
                                 "backfill_last": str(b["settle_time"].max()) if len(b) else None}
    rates = [v["ok_rate"] for v in report["coins"].values()]
    report["summary"] = {"coins": len(report["coins"]),
                         "ok_rate_median": round(float(np.median(rates)), 4) if rates else None,
                         "ok_rate_min": round(float(min(rates)), 4) if rates else None,
                         "live_bars_total": int(sum(v["live_bars"] for v in report["coins"].values()))}
    rp = feat_root / "_reports" / f"hl_funding_build_{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
    write_json_atomic(rp, report)
    report["report_file"] = str(rp)
    return report


def main(argv=None) -> int:
    import argparse
    import sys

    ap = argparse.ArgumentParser(prog="omniscope.features.hl_funding")
    ap.add_argument("--raw-root", default="data/raw")
    ap.add_argument("--feat-root", default="data/features")
    ap.add_argument("--coins", default=None)
    ap.add_argument("--months", default=None, help="예: 2026-10,2026-11 (기본 전체)")
    ap.add_argument("--live-offset-h", type=int, default=0)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    rep = build(Path(args.raw_root), Path(args.feat_root), HLBuildConfig(live_offset_h=args.live_offset_h),
                args.coins.split(",") if args.coins else None,
                months=args.months.split(",") if args.months else None)
    print(json.dumps({k: v for k, v in rep.items() if k != "coins"}, ensure_ascii=False, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
