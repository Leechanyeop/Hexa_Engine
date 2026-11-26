"""HL 펀딩 출구 파일 시험 (설계 세션 지시 11-10, D-020 규칙, D-017·D-021)."""
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from omniscope.backfill.common import BackfillWriter
from omniscope.features import hl_funding as hf
from omniscope.raw_collector.rawfile import HourlyZstdWriter, raw_line
from omniscope.tools import hl_funding_daily

ROOT = Path(__file__).resolve().parents[1]


def rate_of(coin: str, h: pd.Timestamp) -> float:
    k = int(h.timestamp() // 3600)
    return round(1.25e-5 + ((k + len(coin)) % 7 - 3) * 1e-6, 10)


def write_backfill(raw: Path, coin: str, start: str, end: str, skip=(), fn=rate_of):
    w = BackfillWriter(raw, "hl_funding")
    hours = pd.date_range(start, end, freq="1h", tz="UTC", inclusive="left")
    rows = [{"coin": coin, "fundingRate": str(fn(coin, h)), "premium": "0.0001",
             "time": int(h.timestamp() * 1000) + 76} for h in hours if h not in skip]
    for i in range(0, len(rows), 500):                      # 실제처럼 500건씩
        w.write({"type": "fundingHistory", "coin": coin, "startTime": rows[i]["time"]}, json.dumps(rows[i:i + 500]))
    w.close()


def write_live(raw: Path, coins: list[str], start: str, end: str, fn=rate_of, extra_noise=True):
    """정산 H마다 H−59초 관측 1개 (+ 걸러져야 할 H−10분 관측, 정각 관측)."""
    w = HourlyZstdWriter(raw, "hl_market", flush_interval_sec=0)
    for h in pd.date_range(start, end, freq="1h", tz="UTC", inclusive="left"):
        obs_list = [(h - pd.Timedelta(seconds=59), h)]
        if extra_noise:
            obs_list = [(h - pd.Timedelta(minutes=10), None), *obs_list]
        for obs, target in obs_list:
            ctxs = [{"funding": str(fn(c, target) if target is not None else 9.9), "openInterest": "1"} for c in coins]
            resp = [{"universe": [{"name": c} for c in coins]}, ctxs]
            o = obs.to_pydatetime()
            w.write(o, raw_line(o, json.dumps({"poll": "metaAndAssetCtxs", "resp": resp}, separators=(",", ":"))))
    w.close()


def read_coin(feat: Path, coin="BTC"):
    return pd.concat([pd.read_feather(p) for p in sorted((feat / "1h/hl" / coin).glob("*.feather"))],
                     ignore_index=True)


def test_backfill_rules_settlement_and_gaps(tmp_path):
    raw, feat = tmp_path / "raw", tmp_path / "feat"
    gap = pd.Timestamp("2026-11-01 10:00", tz="UTC")
    write_backfill(raw, "BTC", "2026-10-31 20:00", "2026-11-02", skip={gap})
    rep = hf.build(raw, feat, end=datetime(2026, 11, 2, tzinfo=UTC))
    df = read_coin(feat).set_index("bar_time")
    # 봉 t의 값 = 정각 t에 정산된 값 (정산 + 1분에 알려짐 → 봉 t가 닫힐 때 사용 가능)
    t = pd.Timestamp("2026-11-01 05:00", tz="UTC")
    assert df.loc[t, "om_hl_funding_rate"] == rate_of("BTC", t) and df.loc[t, "om_hl_funding_ok"] == 1
    assert df.loc[t, "om_hl_funding_available_at"] == t + pd.Timedelta(milliseconds=76) + pd.Timedelta(minutes=1)
    # 정산이 빠진 봉 = _ok=0, 값 비움 (직전 값으로 메우지 않음)
    assert df.loc[gap, "om_hl_funding_ok"] == 0 and np.isnan(df.loc[gap, "om_hl_funding_rate"])
    assert df.loc[gap + pd.Timedelta(hours=1), "om_hl_funding_ok"] == 1
    # 미래 누설 없음: 모든 정상 봉에서 available_at ≤ bar_time + 1시간
    ok = df[df["om_hl_funding_ok"] == 1]
    assert (ok["om_hl_funding_available_at"] <= ok.index + pd.Timedelta(hours=1)).all()
    assert set(ok["source_kind"]) == {"backfill"}
    assert rep["coins"]["BTC"]["ok0_bars"] == 1
    assert rep["backfill"]["rows"] == 27 and rep["backfill"]["coins"] == 1


def test_no_future_leak_by_changing_later_settlements(tmp_path):
    raw1, raw2, f1, f2 = (tmp_path / x for x in ("r1", "r2", "f1", "f2"))
    T = pd.Timestamp("2026-11-01 12:00", tz="UTC")
    write_backfill(raw1, "ETH", "2026-11-01", "2026-11-02")
    write_backfill(raw2, "ETH", "2026-11-01", "2026-11-02",
                   fn=lambda c, h: rate_of(c, h) + (1e-4 if h >= T else 0))     # T 이후 정산만 바꿈
    hf.build(raw1, f1, end=datetime(2026, 11, 2, tzinfo=UTC))
    hf.build(raw2, f2, end=datetime(2026, 11, 2, tzinfo=UTC))
    a, b = read_coin(f1, "ETH"), read_coin(f2, "ETH")
    before = a["bar_time"] + pd.Timedelta(hours=1) < T + pd.Timedelta(minutes=1)   # T 정산이 알려지기 전에 닫힌 봉
    pd.testing.assert_frame_equal(a[before], b[before])
    assert not a[~before]["om_hl_funding_rate"].equals(b[~before]["om_hl_funding_rate"])


def test_schema_and_columns(tmp_path):
    raw, feat = tmp_path / "raw", tmp_path / "feat"
    write_backfill(raw, "BTC", "2026-11-01", "2026-11-01 06:00")
    hf.build(raw, feat, end=datetime(2026, 11, 1, 8, tzinfo=UTC))
    sch = json.loads((feat / "1h/hl/_schema.json").read_text())
    assert sch["audit_columns"] == ["om_hl_funding_available_at", "source_kind"]
    assert not set(sch["audit_columns"]) & set(sch["feature_columns"] + sch["ok_columns"])
    df = read_coin(feat)
    assert list(df.columns) == ["bar_time"] + sch["feature_columns"] + sch["ok_columns"] + sch["audit_columns"]


def test_live_needs_trust_three_days_then_ok(tmp_path):
    raw, feat = tmp_path / "raw", tmp_path / "feat"
    write_backfill(raw, "BTC", "2026-11-01", "2026-11-05")
    write_backfill(raw, "SOL", "2026-11-01", "2026-11-05")
    write_live(raw, ["BTC", "SOL"], "2026-11-02", "2026-11-05 12:00")
    end = datetime(2026, 11, 5, 12, tzinfo=UTC)
    # 백필이 11-04 23:00 정산까지 → 그 뒤는 실시간만. 아직 판정 전 → _ok=0
    for d in ("2026-11-02", "2026-11-03"):
        r = hl_funding_daily.run(raw, feat, d, min_matched=40)
        assert r["result"]["pass"] and not r["result"]["trusted"], r["result"]
        assert r["best_offset_h"] == 0 and r["result"]["mismatches"] == 0 and r["result"]["matched"] == 48
    hf.build(raw, feat, end=end)
    df = read_coin(feat).set_index("bar_time")
    late = df.loc["2026-11-05 00:00":]
    assert late["om_hl_funding_ok"].sum() == 0
    # 3일째 통과 → 믿을 수 있음 → 실시간 구간 _ok=1, 값 = 정산값과 같음
    r = hl_funding_daily.run(raw, feat, "2026-11-04", min_matched=40)
    assert r["result"]["trusted"] and r["result"]["streak"] == 3
    rep = hf.build(raw, feat, end=end)
    df = read_coin(feat).set_index("bar_time")
    late = df.loc["2026-11-05 00:00":]
    assert late["om_hl_funding_ok"].min() == 1 and set(late["source_kind"]) == {"live"}
    for t, row in late.iterrows():
        assert row["om_hl_funding_rate"] == rate_of("BTC", t)
        assert row["om_hl_funding_available_at"] == t + pd.Timedelta(minutes=1)   # 정산 전에 쓰지 않음
    # 백필 → 실시간 경계에서 빈칸 없음
    assert df.loc["2026-11-04 20:00":"2026-11-05 03:00", "om_hl_funding_ok"].min() == 1
    assert rep["coins"]["BTC"]["live_bars"] == len(late)


def test_reconcile_detects_offset_and_mismatch(tmp_path):
    raw, feat = tmp_path / "raw", tmp_path / "feat"
    write_backfill(raw, "BTC", "2026-11-01", "2026-11-03")
    # 실시간 값이 한 시간 앞 정산 값을 보여 준다고 가정 → offset −1h로 실측돼야 함
    write_live(raw, ["BTC"], "2026-11-02", "2026-11-03",
               fn=lambda c, h: rate_of(c, h - pd.Timedelta(hours=1)) if h is not None else 0)
    r = hl_funding_daily.run(raw, feat, "2026-11-02", min_matched=10)
    assert r["best_offset_h"] == -1 and not r["result"]["pass"]
    assert any("offset" in w for w in r["result"]["why_not"])
    raw2, feat2 = tmp_path / "raw2", tmp_path / "feat2"
    write_backfill(raw2, "BTC", "2026-11-01", "2026-11-03")
    write_live(raw2, ["BTC"], "2026-11-02", "2026-11-03", fn=lambda c, h: rate_of(c, h) + 1e-5 if h is not None else 0)
    r = hl_funding_daily.run(raw2, feat2, "2026-11-02", min_matched=10)
    assert not r["result"]["pass"] and r["result"]["mismatches"] == 24


def test_delisted_tail_and_months_option(tmp_path):
    raw, feat = tmp_path / "raw", tmp_path / "feat"
    write_backfill(raw, "OLD", "2026-10-31 12:00", "2026-11-01 12:00")
    rep = hf.build(raw, feat, end=datetime(2026, 11, 5, tzinfo=UTC), months=["2026-11"])
    assert sorted(p.name for p in (feat / "1h/hl/OLD").glob("*.feather")) == ["2026-11.feather"]
    df = read_coin(feat, "OLD")
    assert df["bar_time"].max() == pd.Timestamp("2026-11-02 11:00", tz="UTC")     # 마지막 정산 + 24시간까지만
    assert rep["coins"]["OLD"]["months_written"] == 1


CRASH = r'''
import os, sys
from pathlib import Path
from datetime import datetime, UTC
sys.path.insert(0, sys.argv[3])
from omniscope.features import hl_funding as hf
n = {"k": 0}
orig = Path.replace
def boom(self, target):
    n["k"] += 1
    if n["k"] == 2:                  # 두 번째 월 파일을 바꾸기 직전에 강제 종료
        os._exit(9)
    return orig(self, target)
Path.replace = boom
hf.build(Path(sys.argv[1]), Path(sys.argv[2]), end=datetime(2026, 12, 2, tzinfo=UTC))
'''


def test_d021_crash_during_month_write_then_rerun(tmp_path):
    raw, feat = tmp_path / "raw", tmp_path / "feat"
    write_backfill(raw, "BTC", "2026-10-30", "2026-12-02")
    hf.build(raw, feat, end=datetime(2026, 11, 1, tzinfo=UTC))                    # 옛 판 (10월만)
    old = {p.name: p.read_bytes() for p in (feat / "1h/hl/BTC").glob("*.feather")}
    p = subprocess.run([sys.executable, "-c", CRASH, str(raw), str(feat), str(ROOT)], capture_output=True)
    assert p.returncode == 9, p.stderr.decode()[-500:]
    # 강제 종료 직후: 보이는 월 파일은 모두 온전히 읽힌다 (반쪽 파일 없음), 덜 쓴 것은 숨은 .tmp로만 남음
    files = sorted((feat / "1h/hl/BTC").glob("*.feather"))
    for f in files:
        pd.read_feather(f)
    assert any(f.name.endswith(".tmp") for f in (feat / "1h/hl/BTC").iterdir())
    # 다시 실행 → 전부 새 판, 한 번에 만든 것과 같음
    hf.build(raw, feat, end=datetime(2026, 12, 2, tzinfo=UTC))
    fresh = tmp_path / "fresh"
    hf.build(raw, fresh, end=datetime(2026, 12, 2, tzinfo=UTC))
    for f in sorted((fresh / "1h/hl/BTC").glob("*.feather")):
        pd.testing.assert_frame_equal(pd.read_feather(f), pd.read_feather(feat / "1h/hl/BTC" / f.name))
    assert old  # 옛 판이 실제로 있었음


def test_raw_reader_survives_torn_live_file(tmp_path):
    """수집기 강제 종료로 시간 파일 꼬리가 깨져도(D-021) 실시간 값 읽기는 계속된다."""
    raw = tmp_path / "raw"
    write_live(raw, ["BTC"], "2026-11-02", "2026-11-02 03:00", extra_noise=False)
    f = sorted((raw / "hl_market").rglob("*.jsonl.zst"))[-1]
    with open(f, "ab") as fh:
        fh.write(b"\x28\xb5\x2f\xfd\x00garbage-torn-frame")
    live, st = hf.load_live(raw, hf.HLBuildConfig(), None, {"BTC"})
    assert len(live) == 3
