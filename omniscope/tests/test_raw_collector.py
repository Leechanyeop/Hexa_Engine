import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from omniscope.raw_collector.collector import Config, RawCollector
from omniscope.raw_collector.rawfile import HourlyZstdWriter, check_file, iter_lines, raw_line
from omniscope.raw_collector.state import parse_chronyc, restart_gap

from .fake_hl import FakeHL


def all_lines(root: Path):
    out = []
    for p in sorted((root / "hl_market").rglob("*.jsonl.zst")):
        out += list(iter_lines(p))
    return out


# ---------- 원본 파일 ----------
def test_writer_rotates_and_appends(tmp_path):
    w = HourlyZstdWriter(tmp_path, "hl_market", flush_interval_sec=0)
    t1 = datetime(2026, 11, 8, 0, 59, 59, tzinfo=UTC)
    t2 = t1 + timedelta(seconds=2)
    w.write(t1, raw_line(t1, '{"a":1}'))
    w.write(t2, raw_line(t2, '{"a":2}'))
    w.close()
    # 같은 시간대 재시작 → 프레임 덧붙이기
    w2 = HourlyZstdWriter(tmp_path, "hl_market")
    w2.write(t2, raw_line(t2, '{"a":3}'))
    w2.close()
    f0 = tmp_path / "hl_market/2026-11-08/00.jsonl.zst"
    f1 = tmp_path / "hl_market/2026-11-08/01.jsonl.zst"
    assert [x["raw"]["a"] for x in iter_lines(f0)] == [1]
    assert [x["raw"]["a"] for x in iter_lines(f1)] == [2, 3]
    assert check_file(f1)["truncated"] is False


def test_raw_text_preserved_exactly():
    line = raw_line(datetime(2026, 1, 1, tzinfo=UTC), '{"px":"0.000012300","n":1}')
    assert b'"px":"0.000012300"' in line


def test_truncated_tail_tolerated(tmp_path):
    w = HourlyZstdWriter(tmp_path, "x", flush_interval_sec=0)
    t = datetime(2026, 11, 8, 3, tzinfo=UTC)
    for i in range(50):
        w.write(t, raw_line(t, json.dumps({"i": i})))
    w.close()
    p = tmp_path / "x/2026-11-08/03.jsonl.zst"
    data = p.read_bytes()
    p.write_bytes(data[:-7])  # 마지막 프레임 손상 흉내
    st = check_file(p)
    assert st["truncated"] is True
    assert st["lines"] <= 50


# ---------- 상태 ----------
def test_restart_gap_from_heartbeat():
    now = datetime(2026, 11, 8, 2, tzinfo=UTC)
    prev = {"updated_at": "2026-11-08T01:00:30+00:00", "clean_stop": False,
            "streams": {"ws0": {"last_msg": "2026-11-08T01:00:10+00:00"}, "ws1": {"last_msg": "2026-11-08T01:00:20+00:00"}}}
    start, reason = restart_gap(prev, now)
    assert start == datetime(2026, 11, 8, 1, 0, 20, tzinfo=UTC)
    assert reason == "restart_after_crash"
    assert restart_gap(None, now) is None


def test_parse_chronyc():
    txt = "Reference ID    : A9FE A97B\nSystem time     : 0.000123456 seconds slow of NTP time\n"
    assert parse_chronyc(txt) == pytest.approx(-0.000123456)
    assert parse_chronyc("System time     : 0.2 seconds fast of NTP time") == pytest.approx(0.2)


def test_sharding_respects_limits():
    cfg = Config(coins_per_connection=2, max_connections=3)
    c = RawCollector.__new__(RawCollector)
    c.cfg, c.shards, c.coin_shard, c.http = cfg, [], {}, None
    c.add_coins([f"C{i}" for i in range(9)])
    assert len(c.shards) == 3
    assert sum(len(s.coins) for s in c.shards) == 9
    assert all(len(s.coins) * 2 <= 1000 for s in c.shards)


# ---------- 통합 (가짜 HL) ----------
@pytest.mark.asyncio
async def test_collect_reconnect_and_clean_stop(tmp_path):
    hl = FakeHL()
    await hl.start()
    cfg = Config(rest_url=hl.rest_url, ws_url=hl.ws_url, data_root=str(tmp_path),
                 coins_per_connection=2, book_summary_interval_sec=1, heartbeat_interval_sec=1,
                 no_message_timeout_sec=3, subscribe_pause_sec=0, flush_interval_sec=0.5,
                 asset_ctx_interval_sec=2)
    col = RawCollector(cfg)
    hl.fail_asset_ctx = 0
    task = asyncio.create_task(col.run())
    try:
        await asyncio.sleep(3)
        assert len(col.shards) == 2                      # 코인 3개 / 연결당 2
        assert "OLD" not in col.coin_shard               # 상장폐지 제외
        await hl.drop_all()                              # 강제 단절
        await asyncio.sleep(4)
        assert all(s.ws is not None for s in col.shards)  # 재연결됨
    finally:
        col.stop()
        await asyncio.wait_for(task, 10)
        await hl.stop()

    lines = all_lines(tmp_path)
    chans = {}
    for ln in lines:
        r = ln["raw"]
        k = r.get("channel") or r.get("poll")
        chans[k] = chans.get(k, 0) + 1
        datetime.fromisoformat(ln["observed_at"])
    assert chans.get("trades", 0) > 5
    assert chans.get("l2Book", 0) >= 3
    assert chans.get("meta", 0) >= 1 and chans.get("metaAndAssetCtxs", 0) >= 1
    tr = next(ln["raw"] for ln in lines if ln["raw"].get("channel") == "trades")
    assert tr["data"][0]["users"] == ["0xbuyer", "0xseller"]
    # 단절 공백 기록
    gaps = [json.loads(x) for x in (tmp_path / "_gaps.jsonl").read_text().splitlines()]
    ws_gaps = [g for g in gaps if g["stream"].startswith("ws") and g.get("gap_end")]
    assert ws_gaps and all(g["gap_end"] >= g["gap_start"] for g in ws_gaps)
    hb = json.loads((tmp_path / "_heartbeat.json").read_text())
    assert hb["clean_stop"] is True
    assert hb["counters"]["ws_reconnects"] >= 2
    for p in (tmp_path / "hl_market").rglob("*.zst"):
        assert check_file(p)["truncated"] is False      # 정상 종료 → 프레임 온전

    # 재기동 → 재시작 공백 기록
    hl2 = FakeHL()
    await hl2.start()
    cfg.rest_url, cfg.ws_url, cfg.stop_after_sec = hl2.rest_url, hl2.ws_url, 1.5
    await RawCollector(cfg).run()
    await hl2.stop()
    gaps = [json.loads(x) for x in (tmp_path / "_gaps.jsonl").read_text().splitlines()]
    assert any(g["stream"] == "collector" and g["reason"] == "restart_after_clean_stop" for g in gaps)


@pytest.mark.asyncio
async def test_poll_failure_gap(tmp_path):
    hl = FakeHL(coins=("BTC",), delisted=())
    await hl.start()
    cfg = Config(rest_url=hl.rest_url, ws_url=hl.ws_url, data_root=str(tmp_path), asset_ctx_interval_sec=1,
                 heartbeat_interval_sec=1, subscribe_pause_sec=0, stop_after_sec=6, poll_retry_sec=0.1)
    col = RawCollector(cfg)

    async def fail_later():
        await asyncio.sleep(2)
        hl.fail_asset_ctx = 3  # 한 주기의 3회 재시도 모두 실패
    asyncio.create_task(fail_later())
    await col.run()
    await hl.stop()
    gaps = [json.loads(x) for x in (tmp_path / "_gaps.jsonl").read_text().splitlines()]
    pg = [g for g in gaps if g["stream"] == "poll:metaAndAssetCtxs"]
    assert pg and pg[0]["reason"] == "poll_failed" and pg[0]["gap_end"]


def test_no_signing_libraries_imported():
    banned = ("eth_account", "eth_keys", "hyperliquid.exchange", "web3", "coincurve", "nacl", "ecdsa")
    root = Path(__file__).resolve().parents[1] / "omniscope"
    for p in root.rglob("*.py"):
        src = p.read_text()
        for b in banned:
            assert f"import {b}" not in src and f"from {b}" not in src, (p, b)
