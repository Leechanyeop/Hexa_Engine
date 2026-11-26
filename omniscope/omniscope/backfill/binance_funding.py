"""바이낸스 USDⓈ-M 펀딩 이력 백필 (AAS가 이미 가진 분이 없을 때만 실행).

python -m omniscope.backfill.binance_funding --since 2022-01-01 --symbols BTCUSDT,ETHUSDT

- GET https://fapi.binance.com/fapi/v1/fundingRate?symbol=S&startTime=ms&limit=1000
  (공개 엔드포인트, 키 없음. 이 엔드포인트는 IP당 5분 500회 한도 → 기본 1초에 1회)
- 마지막 fundingTime + 1을 다음 startTime으로 이어받기
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys

import aiohttp

from ..raw_collector.rawfile import iso, utc_now
from .binance_metrics import DEFAULT_SYMBOLS
from .common import run_locked, BackfillWriter, State, date_ms, ms_iso, write_report

log = logging.getLogger("backfill.binance_funding")
SOURCE = "binance_funding"
LIMIT = 1000


async def run(args) -> dict:
    root = args.data_root
    writer = BackfillWriter(root, SOURCE)
    state = State(root, SOURCE)
    since = date_ms(args.since)
    report = {"source": SOURCE, "started_at": iso(utc_now()), "since": args.since, "symbols": {}}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as http:
        for sym in [s.strip().upper() for s in args.symbols.split(",") if s.strip()]:
            cursor = max(state.get(sym, {}).get("cursor_ms", since), since)
            n = 0
            first = last = None
            while True:
                params = {"symbol": sym, "startTime": cursor, "limit": LIMIT}
                text = None
                for attempt in range(5):
                    try:
                        async with http.get(args.url, params=params) as r:
                            body = await r.text()
                            if r.status in (418, 429):
                                raise RuntimeError(f"rate limited {r.status}")
                            if r.status != 200:
                                raise RuntimeError(f"HTTP {r.status}: {body[:200]}")
                            text = body
                            break
                    except Exception as e:  # noqa: BLE001
                        log.warning("%s 실패(%d): %s", sym, attempt + 1, e)
                        await asyncio.sleep(5 * 2 ** attempt)
                await asyncio.sleep(args.pause_sec)
                if text is None:
                    state.fail(symbol=sym, cursor_ms=cursor)
                    break
                rows = json.loads(text)
                if not rows:
                    break
                writer.write({"url": args.url, **params}, text)
                writer.flush()
                first = first or int(rows[0]["fundingTime"])
                last = int(rows[-1]["fundingTime"])
                n += len(rows)
                cursor = last + 1
                state.set(sym, {"cursor_ms": cursor, "updated_at": iso(utc_now())})
                if len(rows) < LIMIT:
                    break
            report["symbols"][sym] = {"rows_this_run": n, "first": ms_iso(first) if first else None,
                                      "last": ms_iso(last) if last else None}
    writer.close()
    report["finished_at"] = iso(utc_now())
    report["report_file"] = str(write_report(root, SOURCE, report))
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="omniscope.backfill.binance_funding")
    ap.add_argument("--since", default="2022-01-01")
    ap.add_argument("--symbols", default=DEFAULT_SYMBOLS)
    ap.add_argument("--url", default="https://fapi.binance.com/fapi/v1/fundingRate")
    ap.add_argument("--pause-sec", type=float, default=1.0)
    ap.add_argument("--data-root", default="data/raw")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    print(json.dumps(run_locked(args.data_root, SOURCE, lambda: run(args)), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
