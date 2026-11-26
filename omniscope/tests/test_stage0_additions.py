"""5-1 보완 + 5-2(바이낸스 metrics) + O-9(디스크 보호) 테스트."""
import argparse
import asyncio
import json
import multiprocessing as mp
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from aiohttp import web

from omniscope.backfill.common import AlreadyRunning, BackfillWriter, SourceLock
from omniscope.features import binance_metrics as fb
from omniscope.raw_collector.binance_metrics import BinanceMetricsPoller, MetricsConfig, next_poll_time
from omniscope.raw_collector.collector import Config, RawCollector
from omniscope.raw_collector.disk_guard import DiskGuard, GuardConfig
from omniscope.raw_collector.rawfile import HourlyZstdWriter, iter_lines, raw_line
from omniscope.raw_collector.state import cause_for
from omniscope.tools import metrics_daily, raw_stats

from .fake_hl import FakeHL

UTC0 = datetime(2026, 11, 1, tzinfo=UTC)


# ---------------- 공백 원인 ----------------
def test_cause_for():
    assert cause_for("restart_after_crash") == "collector"
    assert cause_for("restart_after_clean_stop") == "planned"
    assert cause_for("ConnectionClosedError: x") == "network"
    assert cause_for("poll_failed") == "network"
    assert cause_for("no_data_60s") == "unknown"
    assert cause_for("disk_guard_book") == "disk_guard"


# ---------------- 손상 분류 ----------------
def _crash_append(root: Path, t: datetime):
    """옛 방식(꼬리 정리 없이 이어 쓰기)으로 만든 손상 파일 — 서버에 이미 있을 수 있는 모양."""
    import zstandard as z
    p = root / "hl_market" / t.strftime("%Y-%m-%d") / f"{t:%H}.jsonl.zst"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "wb") as f:
        zw = z.ZstdCompressor().stream_writer(f, closefd=False)
        for i in range(50):
            zw.write(raw_line(t + timedelta(seconds=i), json.dumps({"i": i})))
        zw.flush(z.FLUSH_FRAME)
        zw.close()
        zw = z.ZstdCompressor().stream_writer(f, closefd=False)
        for i in range(50, 80):
            zw.write(raw_line(t + timedelta(seconds=i), json.dumps({"i": i})))
        zw.flush(z.FLUSH_BLOCK)  # 프레임 안 닫힘 = 강제 종료
    data = p.read_bytes()
    p.write_bytes(data[:-3])
    with open(p, "ab") as f:
        zw = z.ZstdCompressor().stream_writer(f, closefd=False)
        for i in range(200, 230):
            zw.write(raw_line(t + timedelta(seconds=i), json.dumps({"i": i})))
        zw.flush(z.FLUSH_FRAME)
        zw.close()
    return p


def test_damage_classification(tmp_path):
    t = datetime(2026, 11, 8, 1, tzinfo=UTC)
    p = _crash_append(tmp_path, t)
    got = [x["raw"]["i"] for x in iter_lines(p)]
    assert set(range(200, 230)) <= set(got)                       # 재시작 뒤 데이터를 되살림
    r = raw_stats.stats(tmp_path, None, quick=True)
    assert r["damaged_files"][0]["class"] == "middle_alert"        # 공백 기록 없으면 경보
    (tmp_path / "_gaps.jsonl").write_text(json.dumps({
        "stream": "collector", "gap_start": (t + timedelta(seconds=49)).isoformat(),
        "gap_end": (t + timedelta(seconds=200)).isoformat(), "reason": "restart_after_crash"}) + "\n")
    r = raw_stats.stats(tmp_path, None, quick=True)
    assert r["damaged_files"][0]["class"] == "restart_boundary_appended"
    assert r["damage_alerts"] == []
    assert r["gaps"]["all"]["by_cause_sec"]["collector"] > 0


def test_writer_repairs_tail_before_append(tmp_path):
    t = datetime(2026, 11, 8, 2, tzinfo=UTC)
    w = HourlyZstdWriter(tmp_path, "x", flush_interval_sec=999)
    for i in range(30):
        w.write(t, raw_line(t, json.dumps({"i": i})))
    w._zw.flush()
    w._fh.flush()
    w._fh.close()
    w._zw = w._fh = None
    p = tmp_path / "x/2026-11-08/02.jsonl.zst"
    p.write_bytes(p.read_bytes()[:-2])
    w2 = HourlyZstdWriter(tmp_path, "x", flush_interval_sec=0)
    w2.write(t, raw_line(t, json.dumps({"i": 999})))
    w2.close()
    from omniscope.raw_collector.rawfile import check_file
    st = check_file(p)
    assert st["damage"] == ["none"] and st["lines"] == 1
    assert list(p.parent.glob("*.tail-*.bin"))                     # 잘라 낸 바이트는 지우지 않고 보관
    assert (tmp_path / "_repairs.jsonl").exists()


def test_maintenance_window_excluded(tmp_path):
    (tmp_path / "hl_market/2026-11-07").mkdir(parents=True)
    w = HourlyZstdWriter(tmp_path, "hl_market", flush_interval_sec=0)
    for m in range(0, 60):
        t = datetime(2026, 11, 7, 8, m, tzinfo=UTC)
        w.write(t, raw_line(t, "{}"))
    w.close()
    (tmp_path / "_gaps.jsonl").write_text(json.dumps({
        "stream": "ws0", "gap_start": "2026-11-07T08:16:00+00:00", "gap_end": "2026-11-07T08:34:00+00:00",
        "reason": "no_data_60s"}) + "\n")
    mw = tmp_path / "mw.yaml"
    mw.write_text('windows:\n  - {exchange: hyperliquid, start: "2026-11-07T08:15:00+00:00", end: "2026-11-07T08:35:00+00:00"}\n')
    r = raw_stats.stats(tmp_path, None, quick=True, maint_path=mw)
    assert r["gaps"]["ws0"]["gap_sec"] == 0 and r["gaps"]["ws0"]["pass_lt_1pct"]
    assert r["gaps"]["ws0"]["maintenance_sec_excluded"] == 1080
    r2 = raw_stats.stats(tmp_path, None, quick=True, maint_path=None)
    assert not r2["gaps"]["ws0"]["pass_lt_1pct"]


# ---------------- 백필 잠금 ----------------
def _hold(root, ev):
    with SourceLock(Path(root), "hl_funding"):
        ev.set()
        time.sleep(2)


def test_backfill_lock_across_processes(tmp_path):
    ev = mp.Event()
    p = mp.Process(target=_hold, args=(str(tmp_path), ev))
    p.start()
    assert ev.wait(5)
    with pytest.raises(AlreadyRunning):
        with SourceLock(tmp_path, "hl_funding"):
            pass
    with SourceLock(tmp_path, "binance_metrics"):   # 다른 소스는 됨
        pass
    p.join()
    with SourceLock(tmp_path, "hl_funding"):         # 끝나면 다시 잡힘
        pass


def test_backfill_cli_exits_3_when_locked(tmp_path):
    from omniscope.backfill import hl_funding
    with SourceLock(tmp_path, "hl_funding"):
        with pytest.raises(SystemExit) as e:
            hl_funding.main(["--data-root", str(tmp_path), "--rest-url", "http://127.0.0.1:9/info"])
    assert e.value.code == 3


# ---------------- 디스크 보호 ----------------
def test_disk_guard_levels_and_hysteresis(tmp_path):
    vals = iter([50, 81, 91, 96, 94, 92.5, 92, 87.5, 79, 77.9])
    g = DiskGuard(tmp_path, GuardConfig(watch_paths={}, resume_hold_sec=0, max_stops_24h=99,
                                        hold_file=str(tmp_path / "run" / "HOLD")), usage_fn=lambda p: next(vals))
    seen = [g.check()[1] for _ in range(10)]
    assert seen == ["ok", "alert", "book_paused", "halted", "halted", "book_paused", "book_paused",
                    "alert", "alert", "ok"]
    alerts = [json.loads(x) for x in (tmp_path / "_alerts.jsonl").read_text().splitlines()]
    assert [a["severity"] for a in alerts][:3] == ["alert", "critical", "critical"]


class _Clock:
    def __init__(self):
        self.t = UTC0

    def __call__(self):
        return self.t

    def tick(self, sec):
        self.t += timedelta(seconds=sec)


def _guard(tmp_path, clock, level, **kw):
    cfg = GuardConfig(watch_paths={}, hold_file=str(tmp_path / "run" / "OMNI_DISK_HOLD"), **kw)
    return DiskGuard(tmp_path, cfg, usage_fn=lambda p: level["v"], now_fn=clock)


def test_disk_guard_resume_needs_10min_below(tmp_path):
    clock, level = _Clock(), {"v": 91.0}
    g = _guard(tmp_path, clock, level)
    assert g.check()[1] == "book_paused"
    level["v"] = 87.0                         # 90 − 2 = 88 아래
    for _ in range(9):                        # 9분 동안은 아직
        clock.tick(60)
        assert g.check()[1] == "book_paused"
    level["v"] = 88.5                         # 잠깐 경계 위로 → 시간 처음부터
    clock.tick(60)
    assert g.check()[1] == "book_paused"
    level["v"] = 87.0
    clock.tick(60)
    g.check()
    for _ in range(9):
        clock.tick(60)
        assert g.check()[1] == "book_paused"
    clock.tick(60)
    assert g.check()[1] == "alert"            # 10분 연속 → 한 단계 재개
    alerts = [json.loads(x) for x in (tmp_path / "_alerts.jsonl").read_text().splitlines()]
    assert [a["type"] for a in alerts] == ["data_disk_book_paused", "data_disk_alert"]


def test_disk_guard_third_stop_in_24h_holds_for_human(tmp_path):
    clock, level = _Clock(), {"v": 50.0}
    g = _guard(tmp_path, clock, level)
    hold = tmp_path / "run" / "OMNI_DISK_HOLD"

    def cycle():
        level["v"] = 91.0
        clock.tick(60)
        g.check()
        level["v"] = 50.0
        for _ in range(25):
            clock.tick(60)
            g.check()

    cycle()
    cycle()
    assert g.level == "ok" and not hold.exists()
    level["v"] = 91.0                         # 24시간 안에 3번째 정지
    clock.tick(60)
    assert g.check()[1] == "book_paused"
    assert hold.exists()
    level["v"] = 50.0
    for _ in range(30):                        # 공간이 생겨도 자동 재개 안 함
        clock.tick(60)
        assert g.check()[1] == "book_paused"
    alerts = [json.loads(x) for x in (tmp_path / "_alerts.jsonl").read_text().splitlines()]
    crit = [a for a in alerts if a["type"] == "auto_resume_disabled"]
    assert crit and crit[0]["severity"] == "critical" and crit[0]["stops_24h"] == 3
    # 정지 횟수는 재시작해도 이어 센다
    g2 = _guard(tmp_path, clock, level)
    assert len(g2.stops["book_paused"]) == 3
    # 사람이 hold 파일을 지우면 다음 점검에서 재개 (10분 대기 없음), 횟수 초기화
    hold.unlink()
    clock.tick(60)
    assert g.check()[1] == "ok"
    assert g.stops["book_paused"] == []
    assert any(json.loads(x)["type"] == "hold_released_by_human"
               for x in (tmp_path / "_alerts.jsonl").read_text().splitlines())


def test_disk_guard_stops_older_than_24h_do_not_count(tmp_path):
    clock, level = _Clock(), {"v": 50.0}
    g = _guard(tmp_path, clock, level)
    for _ in range(3):
        level["v"] = 96.0
        clock.tick(60)
        g.check()
        level["v"] = 50.0
        for _ in range(40):
            clock.tick(60)
            g.check()
        clock.tick(13 * 3600)                 # 정지 사이 13시간 → 24시간 안에는 최대 2번
    assert g.level == "ok"
    assert not (tmp_path / "run" / "OMNI_DISK_HOLD").exists()


@pytest.mark.asyncio
async def test_collector_disk_guard_stops_book_then_all(tmp_path):
    hl = FakeHL(coins=("BTC",), delisted=())
    await hl.start()
    level = {"v": 50.0}
    cfg = Config(rest_url=hl.rest_url, ws_url=hl.ws_url, data_root=str(tmp_path), book_summary_interval_sec=1,
                 heartbeat_interval_sec=1, subscribe_pause_sec=0, flush_interval_sec=0.2,
                 disk_guard={"interval_sec": 1, "watch_paths": {}, "resume_hold_sec": 0,
                             "hold_file": str(tmp_path / "run" / "OMNI_DISK_HOLD")})
    col = RawCollector(cfg)
    col.guard.usage = lambda p: level["v"]
    task = asyncio.create_task(col.run())
    await asyncio.sleep(2.5)
    n_book_before = col.hb.counters.get("book_snapshots", 0)
    assert n_book_before > 0
    level["v"] = 91
    await asyncio.sleep(2.5)
    b1 = col.hb.counters.get("book_snapshots", 0)
    lines_mid = col.writer.lines
    await asyncio.sleep(2)
    assert col.hb.counters.get("book_snapshots", 0) == b1          # 호가 요약 멈춤
    assert col.writer.lines > lines_mid                            # 체결은 계속
    level["v"] = 96
    await asyncio.sleep(2.5)
    lines_halt = col.writer.lines
    await asyncio.sleep(2)
    assert col.writer.lines == lines_halt                          # 전부 멈춤
    level["v"] = 50
    await asyncio.sleep(2.5)
    col.stop()
    await asyncio.wait_for(task, 10)
    await hl.stop()
    assert col.writer.lines > lines_halt                           # 공간이 생기면 다시
    gaps = [json.loads(x) for x in (tmp_path / "_gaps.jsonl").read_text().splitlines()]
    assert any(g["cause"] == "disk_guard" and g["stream"] == "collector" for g in gaps)
    assert any(g["cause"] == "disk_guard" and g["stream"].startswith("book:") for g in gaps)


# ---------------- 바이낸스 metrics 폴러 ----------------
def test_next_poll_time():
    now = datetime(2026, 11, 8, 10, 3, 20, tzinfo=UTC)
    assert next_poll_time(now, 300, 60) == datetime(2026, 11, 8, 10, 6, 0, tzinfo=UTC)
    assert next_poll_time(datetime(2026, 11, 8, 10, 5, 30, tzinfo=UTC), 300, 60) == \
        datetime(2026, 11, 8, 10, 6, 0, tzinfo=UTC)


class FakeBinance:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    async def h(self, req):
        name = req.match_info["name"]
        self.calls.append((name, dict(req.query)))
        if self.fail:
            return web.Response(status=503)
        sym = req.query["symbol"]
        ts = int(time.time() // 300 * 300 * 1000)
        rows = {"openInterestHist": {"sumOpenInterest": "100.5", "sumOpenInterestValue": "5000000.1"},
                "takerlongshortRatio": {"buySellRatio": "1.01", "buyVol": "1", "sellVol": "1"}}.get(
            name, {"longShortRatio": "1.5", "longAccount": "0.6", "shortAccount": "0.4"})
        return web.json_response([{"symbol": sym, "timestamp": ts, **rows}])

    async def start(self):
        app = web.Application()
        app.router.add_get("/futures/data/{name}", self.h)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    async def stop(self):
        await self.runner.cleanup()


@pytest.mark.asyncio
async def test_binance_poller_writes_and_records_gap(tmp_path):
    hl = FakeHL(coins=("BTC",), delisted=())
    await hl.start()
    bn = FakeBinance()
    await bn.start()
    cfg = Config(rest_url=hl.rest_url, ws_url=hl.ws_url, data_root=str(tmp_path), subscribe_pause_sec=0,
                 heartbeat_interval_sec=1, flush_interval_sec=0.2,
                 binance_metrics={"base_url": bn.url, "symbols": ["BTCUSDT", "ETHUSDT"], "period_sec": 2,
                                  "delay_after_close_sec": 0.3, "request_pause_sec": 0, "retries": 0})
    col = RawCollector(cfg)
    task = asyncio.create_task(col.run())
    await asyncio.sleep(4.5)
    bn.fail = True
    await asyncio.sleep(4.5)
    bn.fail = False
    await asyncio.sleep(3)
    col.stop()
    await asyncio.wait_for(task, 10)
    await hl.stop()
    await bn.stop()
    lines = [x for p in (tmp_path / "binance_metrics").rglob("*.jsonl.zst") for x in iter_lines(p)]
    ok = [x for x in lines if x["raw"]["status"] == 200]
    assert {x["raw"]["endpoint"] for x in ok} == set(MetricsConfig().endpoints)
    assert {x["raw"]["symbol"] for x in ok} == {"BTCUSDT", "ETHUSDT"}
    assert all(c[1]["period"] == "5m" and c[1]["limit"] == "3" for c in bn.calls)
    gaps = [json.loads(x) for x in (tmp_path / "_gaps.jsonl").read_text().splitlines()]
    g = [x for x in gaps if x["stream"] == "poll:binance_metrics"]
    assert g and g[0]["cause"] == "network" and g[0]["gap_end"]


# ---------------- 출구 파일 ----------------
def _write_backfill(root: Path, sym: str, days: list[str], value_fn, drop=(), dup=()):
    w = BackfillWriter(root, "binance_metrics")
    for d in days:
        rows = ["create_time,symbol," + ",".join(fb.CSV_COL)]
        for k in range(288):
            t = pd.Timestamp(d, tz="UTC") + pd.Timedelta(minutes=5 * k)
            if t in drop:
                continue
            v = value_fn(t)
            rows.append(f"{t:%Y-%m-%d %H:%M:%S},{sym}," + ",".join(str(v + i) for i in range(6)))
            if t in dup:
                rows.append(f"{t:%Y-%m-%d %H:%M:%S},{sym}," + ",".join(str(v + 1000 + i) for i in range(6)))
        w.write({"symbol": sym, "date": d}, json.dumps({"csv": "\n".join(rows) + "\n"}))
    w.close()


def _write_live(root: Path, sym: str, times, value_fn, delay_sec=362, label_shift_sec=300,
                value_mod=None, label_shift_by_ep=None):
    """실제 바이낸스 모양(서버 11-09~12 실측)을 흉내 낸다: 백필 파일의 create_time = t 값이
    실시간 API에서는 timestamp = t + 5분(label_shift_sec) 행으로 나오고, 그 행을 timestamp + 약 6분(delay_sec)에 받는다.
    times = 백필 기준 시각 t. value_mod(ep, v)로 엔드포인트별 값 변형, label_shift_by_ep로 엔드포인트별 시각 이름."""
    w = HourlyZstdWriter(root, "binance_metrics", flush_interval_sec=0)
    eps = {"openInterestHist": [("sumOpenInterest", 0), ("sumOpenInterestValue", 1)],
           "topLongShortAccountRatio": [("longShortRatio", 2)],
           "topLongShortPositionRatio": [("longShortRatio", 3)],
           "globalLongShortAccountRatio": [("longShortRatio", 4)],
           "takerlongshortRatio": [("buySellRatio", 5)]}
    rows = []
    for t in times:
        for ep, flds in eps.items():
            ts = t + pd.Timedelta(seconds=(label_shift_by_ep or {}).get(ep, label_shift_sec))
            obs = (ts + pd.Timedelta(seconds=delay_sec)).to_pydatetime()
            row = {"symbol": sym, "timestamp": int(ts.timestamp() * 1000)}
            for f, i in flds:
                v = value_fn(t) + i
                row[f] = str(value_mod(ep, v) if value_mod else v)
            rows.append((obs, json.dumps({"poll": "binance_metrics", "endpoint": ep, "symbol": sym,
                                          "status": 200, "resp": [row]})))
    for obs, body in sorted(rows, key=lambda x: x[0]):
        w.write(obs, raw_line(obs, body))
    w.close()


ENABLED = [m for m in fb.METRICS if m not in fb.DISABLED_METRICS]


def _read_feat(feat: Path, coin="BTC"):
    return pd.concat([pd.read_feather(p) for p in sorted((feat / "5m/binance" / coin).glob("*.feather"))],
                     ignore_index=True)


def test_feature_build_rules(tmp_path):
    raw, feat = tmp_path / "raw", tmp_path / "feat"
    d = "2026-11-01"
    drop = {pd.Timestamp(d, tz="UTC") + pd.Timedelta(minutes=5 * k) for k in range(100, 104)}  # 4칸 빠짐
    dup = {pd.Timestamp(d, tz="UTC") + pd.Timedelta(minutes=50)}
    _write_backfill(raw, "BTCUSDT", [d], lambda t: t.hour * 100 + t.minute, drop=drop, dup=dup)
    rep = fb.build(raw, feat, fb.BuildConfig(), end=datetime(2026, 11, 2, tzinfo=UTC))
    df = _read_feat(feat)
    assert rep["backfill"]["dup_rows"] == 1
    # 미래 누설: 모든 행에서 쓴 값이 봉이 닫히기 전에 알려졌다
    av = df["om_metrics_available_at"].dropna()
    assert (av <= df.loc[av.index, "bar_time"] + pd.Timedelta(minutes=5)).all()
    # 봉 t의 값 = create_time t−10분인 행 (0.3판: create_time+15분에 알려짐 → 봉 t가 닫힐 때(t+5분) 사용 가능)
    r = df[df["bar_time"] == pd.Timestamp(d, tz="UTC") + pd.Timedelta(hours=2)].iloc[0]
    assert r["om_oi_coin"] == 150 and r["om_oi_coin_ok"] == 1
    assert r["om_metrics_available_at"] == pd.Timestamp(d, tz="UTC") + pd.Timedelta(hours=2, minutes=5)
    # 첫 두 봉은 아직 알려진 값이 없다
    assert list(df["om_oi_coin_ok"].iloc[:3]) == [0, 0, 1]
    # 중복 행 → 마지막 행
    r = df[df["bar_time"] == pd.Timestamp(d, tz="UTC") + pd.Timedelta(minutes=60)].iloc[0]
    assert r["om_oi_coin"] == 50 + 1000
    # 빠진 칸: 3칸까지는 마지막 값 유지, 4칸째는 _ok=0
    base = pd.Timestamp(d, tz="UTC") + pd.Timedelta(minutes=5 * 99 + 10)
    sub = df.set_index("bar_time").loc[base:base + pd.Timedelta(minutes=25)]
    assert list(sub["om_oi_coin_ok"]) == [1, 1, 1, 1, 0, 1]
    assert sub["om_oi_coin"].iloc[3] == 8 * 100 + 15  # 99칸 값 유지 (08:15)
    assert np.isnan(sub["om_oi_coin"].iloc[4])
    assert df["om_metrics_live"].sum() == 0


def _build_df(back, live, cutoff, trusted, bars):
    return fb.build_symbol(bars, back, live, cutoff, trusted, fb.BuildConfig())


def test_future_leak_invariance(tmp_path):
    """시각 T 이후에 알려진 원본을 바꿔도 T 이전에 닫힌 봉의 피처는 변하지 않는다."""
    raw = tmp_path / "raw"
    _write_backfill(raw, "BTCUSDT", ["2026-11-01", "2026-11-02"], lambda t: t.dayofyear * 1000 + t.hour * 10)
    back, _ = fb.load_backfill(raw)
    b = back["BTCUSDT"]
    bars = pd.date_range("2026-11-01", "2026-11-02 23:55", freq="5min", tz="UTC")
    a = _build_df(b, None, None, {}, bars)
    T = pd.Timestamp("2026-11-02 06:00", tz="UTC")
    b2 = b.copy()
    for m in fb.METRICS:
        b2.loc[b2["available_at"] > T, m] = -1.0
    c = _build_df(b2, None, None, {}, bars)
    before = a["bar_time"] + pd.Timedelta(minutes=5) <= T
    pd.testing.assert_frame_equal(a[before].reset_index(drop=True), c[before].reset_index(drop=True))
    assert not a[~before].equals(c[~before])


def test_live_equals_backfill_and_trust(tmp_path):
    """실시간 = 백필이면 하루 판정 통과. 처음 trusted는 3일 연속 통과 뒤 (설계안 §10-1-3)."""
    raw, feat = tmp_path / "raw", tmp_path / "feat"
    vf = lambda t: t.dayofyear * 1000 + t.hour * 10 + t.minute / 5  # noqa: E731
    days = ["2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04"]
    _write_backfill(raw, "BTCUSDT", days, vf)
    live_t = [t for d in days[1:] for t in pd.date_range(d, periods=288, freq="5min", tz="UTC")]
    live_t += list(pd.date_range("2026-11-05", periods=100, freq="5min", tz="UTC"))
    _write_live(raw, "BTCUSDT", live_t, vf)
    end = datetime(2026, 11, 5, 8, tzinfo=UTC)
    after = pd.Timestamp("2026-11-05 00:15", tz="UTC")       # 백필 마지막 값이 낡은 뒤 = 실시간만
    # 대조 2일 통과: 아직 믿지 않음 → 실시간 구간 _ok=0
    for d in days[1:3]:
        rep = metrics_daily.run(raw, feat, d)
        assert rep["best_offset_sec"] == fb.LIVE_TS_OFFSET_SEC == -300
        assert not rep["backfill_rule_review_needed"]
        assert rep["known_after_create_sec"]["oi_coin"]["p50"] == 662
        for m in ENABLED:
            v = rep["metrics"][m]
            assert v["pass"] and not v["trusted"], v
            assert v["mismatches"] == 0 and v["matched"] == 288
    assert rep["metrics"]["oi_coin"]["streak"] == 2
    assert 60 < rep["delay_sec"]["all"]["p50"] < 400
    fb.build(raw, feat, fb.BuildConfig(), end=end)
    df = _read_feat(feat)
    assert df.loc[df["bar_time"] >= after, "om_oi_coin_ok"].sum() == 0
    # 3일째 통과 → 믿을 수 있음 (ALERT 대신 info 기록)
    rep = metrics_daily.run(raw, feat, days[3])
    assert all(rep["metrics"][m]["trusted"] and rep["metrics"][m]["streak"] == 3 for m in ENABLED)
    assert not rep["metrics"]["taker_ratio"]["trusted"] and not rep["metrics"]["taker_ratio"]["pass"]   # 사용 중지
    assert {e["type"] for e in rep["trust_events"]} == {"trust_granted"}
    fb.build(raw, feat, fb.BuildConfig(), end=end)
    df = _read_feat(feat)
    lp = df[df["bar_time"] >= pd.Timestamp("2026-11-05 00:10", tz="UTC")]
    assert lp["om_metrics_live"].min() == 1 and lp["om_oi_coin_ok"].min() == 1
    # 실시간 값도 미래 누설 없음 (실제 받은 시각 기준)
    av = df["om_metrics_available_at"].dropna()
    assert (av <= df.loc[av.index, "bar_time"] + pd.Timedelta(minutes=5)).all()
    # 실시간 구간 값 = 같은 규칙의 백필이 있었다면 줬을 값 (봉 t ← create_time t−10분)
    r = df[df["bar_time"] == pd.Timestamp("2026-11-05 01:05", tz="UTC")].iloc[0]
    assert r["om_oi_coin"] == vf(pd.Timestamp("2026-11-05 00:55", tz="UTC"))
    # 이어지는 경계(11-04 → 11-05)에서 빈칸 없이 이어짐
    edge = df.set_index("bar_time").loc["2026-11-04 23:50":"2026-11-05 00:15", "om_oi_coin_ok"]
    assert edge.min() == 1
    # 같은 날을 다시 판정해도 상태는 같다 (이력에서 다시 계산)
    rep = metrics_daily.run(raw, feat, days[3])
    assert all(rep["metrics"][m]["trusted"] and rep["metrics"][m]["streak"] == 3 for m in ENABLED)
    assert rep["trust_events"] == []


def test_trust_state_machine():
    from omniscope.features import trust
    ok = {"pass": True}
    bad = {"pass": False, "why_not": ["불일치율"]}
    st = None
    seq = [("2026-11-01", ok), ("2026-11-02", ok), ("2026-11-03", ok),     # 3일 연속 → trusted
           ("2026-11-04", bad),                                           # 실패 → 그날부터 해제
           ("2026-11-05", ok), ("2026-11-06", ok),                        # 2일만으로는 회복 안 됨
           ("2026-11-08", ok),                                            # 11-07 판정 빠짐 → 연속 끊김
           ("2026-11-09", ok), ("2026-11-10", ok)]                        # 다시 3일 → 회복
    got = []
    for d, r in seq:
        st, ev = trust.update(st, d, {"oi_coin": dict(r)}, 0, 0)
        got.append((st["metrics"]["oi_coin"]["trusted"], [e["type"] for e in ev]))
    assert [g[0] for g in got] == [False, False, True, False, False, False, False, False, True]
    assert got[2][1] == ["trust_granted"] and got[3][1] == ["trust_revoked"] and got[8][1] == ["trust_granted"]
    f = trust.live_ok_dates(st, "oi_coin")
    from datetime import date
    assert f(date(2026, 11, 3)) and not f(date(2026, 11, 4)) and not f(date(2026, 11, 6))
    assert not f(date(2026, 11, 7))                    # 판정이 없는 날
    assert f(date(2026, 11, 11)) and f(date(2026, 11, 12)) and not f(date(2026, 11, 13))  # 판정 멈추면 2일 뒤 해제
    # offset 실측이 설정과 다르면 즉시 해제 + CRITICAL
    st, ev = trust.update(st, "2026-11-11", {"oi_coin": {"pass": False, "why_not": ["offset"]}}, 300, 0)
    assert not st["metrics"]["oi_coin"]["trusted"]
    assert ev[0]["type"] == "trust_revoked" and ev[0]["severity"] == "critical"


def test_revoked_day_live_ok_zero_in_exit_file(tmp_path):
    """trusted였다가 실패한 날부터 실시간 구간 _ok=0 (앞의 믿을 수 있던 날은 그대로 1)."""
    from omniscope.features import trust
    raw, feat = tmp_path / "raw", tmp_path / "feat"
    vf = lambda t: t.hour * 10 + t.minute / 5  # noqa: E731
    _write_backfill(raw, "BTCUSDT", ["2026-11-01"], vf)
    _write_live(raw, "BTCUSDT", pd.date_range("2026-11-02", "2026-11-06 12:00", freq="5min", tz="UTC"), vf)
    st = None
    for d, p in [("2026-11-02", True), ("2026-11-03", True), ("2026-11-04", True), ("2026-11-05", False)]:
        st, _ = trust.update(st, d, {m: {"pass": p} for m in fb.METRICS}, -300, -300)
    (feat / "_state").mkdir(parents=True)
    (feat / "_state" / "binance_metrics_trust.json").write_text(json.dumps(st))
    fb.build(raw, feat, fb.BuildConfig(), end=datetime(2026, 11, 6, 12, tzinfo=UTC))
    df = _read_feat(feat).set_index("bar_time")
    day = lambda d: df.loc[d, "om_oi_coin_ok"]  # noqa: E731
    # 봉 t는 두 칸 앞(t−10분)에 만들어진 값을 쓴다 → 날짜 판정은 그 값의 날짜 기준
    assert day("2026-11-02").iloc[2:].sum() == 0 and day("2026-11-03").sum() == 0   # 아직 3일 안 됨
    assert day("2026-11-04").iloc[2:].min() == 1                                    # 3일째 = 믿을 수 있음
    assert day("2026-11-05").iloc[:2].min() == 1                                    # 11-04 값(믿을 수 있던 날)
    assert day("2026-11-05").iloc[2:].sum() == 0 and day("2026-11-06").sum() == 0   # 실패한 날부터 0


def test_exit_file_schema_lists_audit_columns(tmp_path):
    """감사 컬럼은 피처 목록에 없고, 출구 파일의 om_* 컬럼은 전부 규격 목록 안에 있다 (설계안 §10-1-2)."""
    raw, feat = tmp_path / "raw", tmp_path / "feat"
    _write_backfill(raw, "BTCUSDT", ["2026-11-01"], lambda t: t.hour)
    fb.build(raw, feat, fb.BuildConfig(), end=datetime(2026, 11, 2, tzinfo=UTC))
    sch = json.loads((feat / "5m" / "binance" / "_schema.json").read_text())
    assert sch["audit_columns"] == ["om_metrics_available_at", "om_metrics_live"]
    assert not set(sch["audit_columns"]) & set(sch["feature_columns"])
    assert not set(sch["audit_columns"]) & set(sch["ok_columns"])
    df = _read_feat(feat)
    om = {c for c in df.columns if c.startswith("om_")}
    assert om == set(sch["feature_columns"]) | set(sch["ok_columns"]) | set(sch["audit_columns"])


def test_backup_includes_tail_files_excludes_backfill_never_deletes(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("omni_backup", Path(__file__).parents[1] / "scripts" / "backup.py")
    bk = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bk)
    raw, dst = tmp_path / "raw", tmp_path / "bk"
    day = raw / "hl_market" / "2026-11-01"
    day.mkdir(parents=True)
    (day / "03.jsonl.zst").write_bytes(b"hour")
    (day / "03.jsonl.zst.tail-20261101T031500Z.bin").write_bytes(b"cut")
    (day / "notes.txt").write_text("x")
    (raw / "backfill" / "binance_metrics").mkdir(parents=True)
    (raw / "backfill" / "binance_metrics" / "a.jsonl.zst").write_bytes(b"b")
    st = bk.backup(raw, dst)
    assert st["copied"] == 2
    assert (dst / "hl_market/2026-11-01/03.jsonl.zst.tail-20261101T031500Z.bin").read_bytes() == b"cut"
    assert not (dst / "backfill").exists() and not (dst / "hl_market/2026-11-01/notes.txt").exists()
    (day / "03.jsonl.zst.tail-20261101T031500Z.bin").unlink()     # 원본에서 지워져도
    st = bk.backup(raw, dst)
    assert (dst / "hl_market/2026-11-01/03.jsonl.zst.tail-20261101T031500Z.bin").exists()  # 백업은 그대로
    assert st["already"] == 1


def test_reconcile_detects_mismatch_and_offset(tmp_path):
    raw, feat = tmp_path / "raw", tmp_path / "feat"
    vf = lambda t: t.hour * 10 + t.minute / 5  # noqa: E731
    _write_backfill(raw, "BTCUSDT", ["2026-11-02"], vf)
    day2 = pd.date_range("2026-11-02", periods=288, freq="5min", tz="UTC")
    _write_live(raw, "BTCUSDT", day2, vf, label_shift_sec=0)   # 값은 같은데 응답 시각 이름이 설정(−300)과 다름
    rep = metrics_daily.run(raw, feat, "2026-11-02")
    assert rep["best_offset_sec"] == 0                         # 실측으로 찾아냄
    assert not any(v["pass"] or v["trusted"] for v in rep["metrics"].values())  # 설정과 다르면 믿지 않음
    assert any("offset" in w for w in rep["metrics"]["oi_coin"]["why_not"])
    raw2, feat2 = tmp_path / "raw2", tmp_path / "feat2"
    _write_backfill(raw2, "BTCUSDT", ["2026-11-02"], vf)
    _write_live(raw2, "BTCUSDT", day2, lambda t: vf(t) * 1.01)   # 시각은 맞는데 값이 1% 다름
    rep2 = metrics_daily.run(raw2, feat2, "2026-11-02")
    assert rep2["metrics"]["oi_coin"]["mismatches"] > 200 and not rep2["metrics"]["oi_coin"]["trusted"]


# ---------------- 0.3판: 시각 규칙을 실측에 맞춤 (OMNISCOPE_METRICS_TIMING_FINDING.md) ----------------
def test_backfill_timing_equals_live_timing(tmp_path):
    """같은 값을 백필로 만들든 실시간으로 만들든 **같은 봉에 같은 값**이 들어가야 한다.

    백필 규칙이 실제보다 낙관적이면(옛 +5분) 백필 쪽이 값을 먼저 쓴다 = 학습 때 미래를 봄.
    실시간 모양은 서버 실측(이름 +5분, 받는 데 약 6분)을 그대로 흉내 낸다."""
    raw = tmp_path / "raw"
    vf = lambda t: t.dayofyear * 1000 + t.hour * 10 + t.minute / 5  # noqa: E731
    _write_backfill(raw, "BTCUSDT", ["2026-11-02"], vf)
    times = pd.date_range("2026-11-02", periods=288, freq="5min", tz="UTC")
    _write_live(raw, "BTCUSDT", times, vf)
    bars = pd.date_range("2026-11-02", "2026-11-02 23:55", freq="5min", tz="UTC")
    live, _ = fb.load_live(raw, fb.BuildConfig())
    trusted = {m: True for m in fb.METRICS}
    lv = fb.build_symbol(bars, None, live["BTCUSDT"], None, trusted, fb.BuildConfig())
    back, _ = fb.load_backfill(raw)
    bk = fb.build_symbol(bars, back["BTCUSDT"], None, None, {}, fb.BuildConfig())
    cols = [f"om_{m}" for m in ENABLED] + [f"om_{m}_ok" for m in ENABLED]
    pd.testing.assert_frame_equal(bk[cols], lv[cols])
    assert bk["om_oi_coin_ok"].sum() == 286
    # 백필이 "알려졌다"고 적는 시각은 실시간으로 실제 받은 시각보다 빠르면 안 된다
    both = bk["om_metrics_available_at"].notna() & lv["om_metrics_available_at"].notna()
    assert (bk.loc[both, "om_metrics_available_at"] >= lv.loc[both, "om_metrics_available_at"]).all()
    # 옛 규칙(+5분)이면 백필이 두 봉 먼저 쓴다 — 이 시험이 그 차이를 잡는다는 확인
    old, _ = fb.load_backfill(raw, lag_min=5)
    ob = fb.build_symbol(bars, old["BTCUSDT"], None, None, {}, fb.BuildConfig(freshness_min=15))
    assert not ob["om_oi_coin"].equals(lv["om_oi_coin"])
    assert ob["om_oi_coin"].iloc[10] == vf(bars[10]) and lv["om_oi_coin"].iloc[10] == vf(bars[8])


def test_disabled_metric_never_ok(tmp_path):
    """대응이 확인 안 된 지표(taker_ratio)는 백필·실시간·신뢰 상태와 상관없이 값이 비고 _ok=0."""
    from omniscope.features import trust
    raw, feat = tmp_path / "raw", tmp_path / "feat"
    vf = lambda t: t.hour * 10 + t.minute / 5 + 1  # noqa: E731
    _write_backfill(raw, "BTCUSDT", ["2026-11-01"], vf)
    _write_live(raw, "BTCUSDT", pd.date_range("2026-11-02", periods=288, freq="5min", tz="UTC"), vf)
    st = None
    for d in ("2026-10-31", "2026-11-01", "2026-11-02"):
        st, _ = trust.update(st, d, {m: {"pass": True} for m in fb.METRICS}, -300, -300)
    (feat / "_state").mkdir(parents=True)
    (feat / "_state" / "binance_metrics_trust.json").write_text(json.dumps(st))
    fb.build(raw, feat, fb.BuildConfig(), end=datetime(2026, 11, 3, tzinfo=UTC))
    df = _read_feat(feat)
    assert df["om_taker_ratio_ok"].sum() == 0 and df["om_taker_ratio"].isna().all()
    assert df["om_oi_coin_ok"].mean() > 0.95 and df["om_metrics_live"].sum() > 200
    sch = json.loads((feat / "5m" / "binance" / "_schema.json").read_text())
    assert sch["version"] == "0.3.0" and sch["disabled_metrics"] == ["taker_ratio"]
    # 사용 중지를 풀면 값이 나온다 (중지 장치가 실제로 막고 있었다는 확인)
    fb.build(raw, feat, fb.BuildConfig(disabled_metrics=()), end=datetime(2026, 11, 3, tzinfo=UTC))
    assert _read_feat(feat)["om_taker_ratio_ok"].sum() > 200


def test_reconcile_per_metric_tolerance_offset_and_lag_warning(tmp_path):
    """지표별 기준·지표별 offset 실측·백필 규칙 경고."""
    vf = lambda t: 1000 + t.hour * 10 + t.minute / 5  # noqa: E731
    day2 = pd.date_range("2026-11-02", periods=288, freq="5min", tz="UTC")

    # (1) 계정 수 롱숏 비율은 반올림 차이 0.03%까지 통과, 같은 차이가 OI에 있으면 실패
    raw, feat = tmp_path / "raw", tmp_path / "feat"
    _write_backfill(raw, "BTCUSDT", ["2026-11-02"], vf)
    mod = lambda ep, v: v * 1.0003 if ep in ("topLongShortAccountRatio", "globalLongShortAccountRatio") else v  # noqa: E731
    _write_live(raw, "BTCUSDT", day2, vf, value_mod=mod)
    rep = metrics_daily.run(raw, feat, "2026-11-02")
    assert rep["metrics"]["ls_top_acct"]["pass"] and rep["metrics"]["ls_global_acct"]["pass"]
    assert rep["metrics"]["ls_top_acct"]["mismatches"] == 0 and rep["metrics"]["oi_coin"]["pass"]
    raw, feat = tmp_path / "raw1", tmp_path / "feat1"
    _write_backfill(raw, "BTCUSDT", ["2026-11-02"], vf)
    _write_live(raw, "BTCUSDT", day2, vf, value_mod=lambda ep, v: v * 1.0003 if ep == "openInterestHist" else v)
    rep = metrics_daily.run(raw, feat, "2026-11-02")
    assert not rep["metrics"]["oi_coin"]["pass"] and rep["metrics"]["oi_coin"]["mismatches"] == 288
    assert rep["metrics"]["ls_top_pos"]["pass"]

    # (2) 한 지표만 시각 이름이 다르면 그 지표만 실패하고, 실측 offset이 지표별로 보고된다
    raw, feat = tmp_path / "raw2", tmp_path / "feat2"
    _write_backfill(raw, "BTCUSDT", ["2026-11-02"], vf)
    _write_live(raw, "BTCUSDT", day2, vf, label_shift_by_ep={"topLongShortPositionRatio": 900,
                                                             "takerlongshortRatio": 600})
    rep = metrics_daily.run(raw, feat, "2026-11-02")
    assert rep["best_offset_sec"] == -300
    assert rep["offset_by_metric"]["ls_top_pos"]["best_offset_sec"] == -900
    assert not rep["metrics"]["ls_top_pos"]["pass"] and rep["metrics"]["oi_coin"]["pass"]
    assert rep["offset_by_metric"]["taker_ratio"]["best_offset_sec"] == -600      # 사용 중지 지표도 진단은 한다
    assert rep["metrics"]["taker_ratio"]["disabled"] and not rep["metrics"]["taker_ratio"]["pass"]

    # (3) 실시간이 백필 규칙(create_time + 15분)보다 늦게 오면 경고
    raw, feat = tmp_path / "raw3", tmp_path / "feat3"
    _write_backfill(raw, "BTCUSDT", ["2026-11-02"], vf)
    _write_live(raw, "BTCUSDT", day2, vf, delay_sec=700)       # create_time + 300 + 700 = 1000초 > 900초
    rep = metrics_daily.run(raw, feat, "2026-11-02")
    assert rep["backfill_rule_review_needed"] and "oi_coin" in rep["backfill_rule_late_metrics"]


def test_reconcile_constant_values_do_not_flip_offset(tmp_path):
    """값이 안 변하는 날에는 어느 offset이든 다 맞는다 → 설정값을 골라야 한다 (엉뚱한 offset으로 신뢰가 풀리면 안 됨)."""
    raw, feat = tmp_path / "raw", tmp_path / "feat"
    _write_backfill(raw, "BTCUSDT", ["2026-11-02"], lambda t: 500)
    _write_live(raw, "BTCUSDT", pd.date_range("2026-11-02", periods=288, freq="5min", tz="UTC"), lambda t: 500)
    rep = metrics_daily.run(raw, feat, "2026-11-02")
    assert rep["best_offset_sec"] == -300 and rep["metrics"]["oi_coin"]["pass"]
    assert rep["offset_by_metric"]["oi_coin"]["best_offset_sec"] == -300


def test_reconcile_near_tie_keeps_configured_offset(tmp_path):
    """거의 안 변하는 값에서 한두 행이 밀려 옆 offset이 근소하게 더 맞아도 offset은 설정값으로 본다
    (그날은 '불일치'로 실패할 뿐, 'offset이 바뀌었다'는 CRITICAL로 번지지 않는다)."""
    raw, feat = tmp_path / "raw", tmp_path / "feat"
    t0 = pd.Timestamp("2026-11-02 12:00", tz="UTC")
    vf = lambda t: 600 if t == t0 else 500  # noqa: E731
    day2 = pd.date_range("2026-11-02", periods=288, freq="5min", tz="UTC")
    _write_backfill(raw, "BTCUSDT", ["2026-11-02"], vf)
    _write_backfill(raw, "ETHUSDT", ["2026-11-02"], lambda t: 500)
    _write_live(raw, "ETHUSDT", day2, lambda t: 500)
    _write_live(raw, "BTCUSDT", day2, lambda t: 600 if t == t0 + pd.Timedelta(minutes=5) else 500)  # 한 행이 한 칸 밀림
    rep = metrics_daily.run(raw, feat, "2026-11-02")
    c = rep["offset_by_metric"]["oi_coin"]["candidates"]
    assert c["-600"]["values_agree"] / c["-600"]["joined"] > c["-300"]["values_agree"] / c["-300"]["joined"]
    assert rep["best_offset_sec"] == -300 and rep["offset_by_metric"]["oi_coin"]["best_offset_sec"] == -300
    v = rep["metrics"]["oi_coin"]
    assert not v["pass"] and v["mismatches"] == 2 and not any("offset" in w for w in v["why_not"])


def test_reconcile_revisions_counted_for_that_day_only(tmp_path):
    """실시간 값이 나중에 바뀐 날만 실패한다 (옛 판은 전체 기간 합계를 써서 한 번 바뀌면 모든 날이 실패했다).
    출구 파일은 처음 받은 값을 쓴다."""
    raw, feat = tmp_path / "raw", tmp_path / "feat"
    vf = lambda t: 1000 + t.day * 100 + t.hour * 10 + t.minute / 5  # noqa: E731
    _write_backfill(raw, "BTCUSDT", ["2026-11-02", "2026-11-03"], vf)
    d2 = pd.date_range("2026-11-02", periods=288, freq="5min", tz="UTC")
    d3 = pd.date_range("2026-11-03", periods=288, freq="5min", tz="UTC")
    _write_live(raw, "BTCUSDT", list(d2) + list(d3), vf)
    # 11-02의 OI 10행을 30분 뒤에 다른 값으로 다시 받음
    raw_b = tmp_path / "raw_b"
    _write_live(raw_b, "BTCUSDT", d2[100:110], vf, delay_sec=362 + 1800,
                value_mod=lambda ep, v: v + 7 if ep == "openInterestHist" else v)
    for f in sorted((raw_b / "binance_metrics").rglob("*.jsonl.zst")):
        dst = raw / "binance_metrics" / f.relative_to(raw_b / "binance_metrics").parent / ("x_" + f.name)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(f.read_bytes())
    r2 = metrics_daily.run(raw, feat, "2026-11-02")
    r3 = metrics_daily.run(raw, feat, "2026-11-03")
    assert r2["metrics"]["oi_coin"]["revisions"] == 10 and not r2["metrics"]["oi_coin"]["pass"]
    assert r2["metrics"]["oi_coin"]["mismatches"] == 0          # 처음 받은 값은 파일과 같다
    assert r2["metrics"]["ls_top_pos"]["revisions"] == 0 and r2["metrics"]["ls_top_pos"]["pass"]
    assert r3["metrics"]["oi_coin"]["revisions"] == 0 and r3["metrics"]["oi_coin"]["pass"]


def test_hub_status_card(tmp_path):
    """관제판 일일 점검 카드: 정상이면 ok, 백필 규칙 경고·offset 다름·대조 실패·보고 멈춤이면 warn. 형식은 관제판 규격."""
    from datetime import date
    from omniscope.tools import hub_status
    vf = lambda t: 1000 + t.hour * 10 + t.minute / 5  # noqa: E731
    day2 = pd.date_range("2026-11-02", periods=288, freq="5min", tz="UTC")

    def hl(feat, ok=True, day="2026-11-02"):
        (feat / "_reports").mkdir(parents=True, exist_ok=True)
        (feat / "_reports" / f"hl_funding_daily_{day}.json").write_text(json.dumps(
            {"date": day, "best_offset_h": 0, "result": {"pass": ok, "trusted": False, "matched": 500}}))

    raw, feat = tmp_path / "raw", tmp_path / "feat"
    assert hub_status.build(feat)["status"] == "warn"                      # 보고가 하나도 없음
    _write_backfill(raw, "BTCUSDT", ["2026-11-02"], vf)
    _write_live(raw, "BTCUSDT", day2, vf)
    metrics_daily.run(raw, feat, "2026-11-02")
    hl(feat)
    st = hub_status.build(feat, today=date(2026, 11, 3))
    assert st["status"] == "ok" and "백필 규칙 경고 없음" in st["summary"] and len(st["summary"]) <= 80
    assert set(st) >= {"status", "summary", "updated_at"} and st["updated_at"].endswith("Z")
    assert st["detail"]["binance"]["pass"] == len(ENABLED) and st["detail"]["binance"]["metrics"] == len(ENABLED)
    assert hub_status.build(feat, today=date(2026, 11, 6))["status"] == "warn"      # 보고가 3일 넘게 멈춤
    hl(feat, ok=False)
    st = hub_status.build(feat, today=date(2026, 11, 3))
    assert st["status"] == "warn" and "HL 펀딩 대조 실패" in st["warnings"]

    raw, feat = tmp_path / "raw2", tmp_path / "feat2"                               # 실시간이 백필 규칙보다 늦음
    _write_backfill(raw, "BTCUSDT", ["2026-11-02"], vf)
    _write_live(raw, "BTCUSDT", day2, vf, delay_sec=700)
    metrics_daily.run(raw, feat, "2026-11-02")
    hl(feat)
    st = hub_status.build(feat, today=date(2026, 11, 3))
    assert st["status"] == "warn" and "백필 규칙 경고" in st["warnings"] and "백필 규칙 경고" in st["summary"]

    raw, feat = tmp_path / "raw3", tmp_path / "feat3"                               # offset이 설정과 다름
    _write_backfill(raw, "BTCUSDT", ["2026-11-02"], vf)
    _write_live(raw, "BTCUSDT", day2, vf, label_shift_sec=0)
    metrics_daily.run(raw, feat, "2026-11-02")
    hl(feat)
    st = hub_status.build(feat, today=date(2026, 11, 3))
    assert st["status"] == "warn" and "바이낸스 offset 다름" in st["warnings"]
    assert hub_status.main(["--feat-root", str(feat), "--out", str(tmp_path / "s" / "o.json")]) == 0
    assert json.loads((tmp_path / "s" / "o.json").read_text())["status"] == "warn"
