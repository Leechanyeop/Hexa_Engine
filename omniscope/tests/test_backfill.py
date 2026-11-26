import argparse
import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from aiohttp import web

from omniscope.backfill import binance_metrics, hl_funding
from omniscope.raw_collector.rawfile import iter_lines
from omniscope.tools.raw_stats import stats

from .fake_hl import FakeHL

DAY_MS = 86400_000


def bf_lines(root: Path, source: str):
    out = []
    for p in sorted((root / "backfill" / source).glob("*.jsonl.zst")):
        out += list(iter_lines(p))
    return out


@pytest.mark.asyncio
async def test_hl_funding_paginates_and_resumes(tmp_path):
    since = datetime(2026, 1, 1, tzinfo=UTC)
    now_ms = int(since.timestamp() * 1000) + 30 * DAY_MS          # 30일 = 720행 → 500 + 220
    hl = FakeHL(coins=("BTC", "NEW"), delisted=("OLD",),
                listing_ms={"NEW": int(since.timestamp() * 1000) + 25 * DAY_MS}, now_ms=now_ms)
    await hl.start()
    args = argparse.Namespace(since="2026-01-01", coins=None, include_delisted=True, weight_per_min=100000,
                              rest_url=hl.rest_url, data_root=str(tmp_path))
    rep = await hl_funding.run(args)
    assert rep["coins"]["BTC"]["rows_this_run"] == 721
    assert rep["coins"]["BTC"]["interval_ms_mode"] == 3600_000
    assert rep["coins"]["OLD"]["rows_this_run"] == 721              # 상장폐지 포함
    assert rep["coins"]["NEW"]["rows_this_run"] == 5 * 24 + 1
    lines = bf_lines(tmp_path, "hl_funding")
    assert all(ln["source_kind"] == "backfill" for ln in lines)
    # observed_at = 실제 받은 시각 (사건 시각보다 뒤)
    assert all(datetime.fromisoformat(ln["observed_at"]) > datetime(2026, 2, 1, tzinfo=UTC) for ln in lines)
    btc_reqs = [r for r in hl.requests if r.get("type") == "fundingHistory" and r["coin"] == "BTC"]
    assert len(btc_reqs) == 2 and btc_reqs[1]["startTime"] == btc_reqs[0]["startTime"] + 499 * 3600_000 + 1
    # 재실행: 이어받기 → 새 행 0
    hl.requests.clear()
    rep2 = await hl_funding.run(args)
    assert rep2["total_rows_this_run"] == 0
    await hl.stop()


def make_zip(symbol, day):
    csv = "create_time,symbol,sum_open_interest,sum_open_interest_value,count_toptrader_long_short_ratio," \
          "sum_toptrader_long_short_ratio,count_long_short_ratio,sum_taker_long_short_vol_ratio\n"
    for k in range(288):
        hh, mm = divmod(k * 5, 60)
        csv += f"{day} {hh:02d}:{mm:02d}:00,{symbol},100.5,1000000.25,1.5,1.4,1.3,0.98\n"
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr(f"{symbol}-metrics-{day}.csv", csv)
    return b.getvalue()


@pytest.mark.asyncio
async def test_binance_metrics(tmp_path):
    days = {"2024-01-01", "2024-01-02", "2024-01-04"}   # 01-03 은 목록에 없음
    broken = "2024-01-04"

    async def listing(req):
        pre = req.query["prefix"]
        keys = "".join(f"<Contents><Key>{pre}BTCUSDT-metrics-{d}.zip</Key></Contents>" for d in sorted(days))
        return web.Response(text=f"<ListBucketResult><IsTruncated>false</IsTruncated>{keys}</ListBucketResult>")

    async def file(req):
        name = req.match_info["name"]
        day = name.split("-metrics-")[1][:10]
        if day not in days:
            return web.Response(status=404)
        data = make_zip("BTCUSDT", day)
        if name.endswith(".CHECKSUM"):
            h = "0" * 64 if day == broken else hashlib.sha256(data).hexdigest()
            return web.Response(text=f"{h}  {name[:-9]}")
        return web.Response(body=data)

    app = web.Application()
    app.router.add_get("/list", listing)
    app.router.add_get("/m/BTCUSDT/{name}", file)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    args = argparse.Namespace(since="2024-01-01", until="2024-01-04", symbols="BTCUSDT", concurrency=2,
                              base=f"http://127.0.0.1:{port}/m", list_url=f"http://127.0.0.1:{port}/list",
                              no_listing=False, data_root=str(tmp_path))
    rep = await binance_metrics.run(args)
    s = rep["symbols"]["BTCUSDT"]
    assert s["days_ok"] == 3 and s["not_in_listing"] == 1 and s["checksum_mismatch"] == 1
    assert s["rows"] == 288 * 3
    assert s["row_interval_sec_top"][0][0] == 300                  # 5분 해상도 실측
    lines = bf_lines(tmp_path, "binance_metrics")
    assert lines[0]["source_kind"] == "backfill" and "create_time" in lines[0]["raw"]["csv"]
    # 목록 없이 하나씩 시도 → 404는 missing
    args.no_listing = True
    args.data_root = str(tmp_path / "b")
    rep2 = await binance_metrics.run(args)
    assert rep2["symbols"]["BTCUSDT"]["days_missing_404"] == 1
    await runner.cleanup()


@pytest.mark.asyncio
async def test_raw_stats_on_collector_output(tmp_path):
    from omniscope.raw_collector.collector import Config, RawCollector
    hl = FakeHL(coins=("BTC", "ETH"), delisted=())
    await hl.start()
    cfg = Config(rest_url=hl.rest_url, ws_url=hl.ws_url, data_root=str(tmp_path), book_summary_interval_sec=1,
                 heartbeat_interval_sec=1, subscribe_pause_sec=0, stop_after_sec=3)
    await RawCollector(cfg).run()
    await hl.stop()
    r = stats(tmp_path, None, quick=False)
    o = r["observers"]["hl_market"]
    assert o["messages"]["trades"] > 0 and o["messages"]["poll:meta"] >= 1
    assert r["heartbeat"]["clean_stop"] is True
    assert all(g["pass_lt_1pct"] for g in r["gaps"].values())
