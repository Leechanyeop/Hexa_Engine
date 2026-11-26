"""HL 펀딩 이력 백필.

python -m omniscope.backfill.hl_funding --since 2023-01-01 [--coins BTC,ETH] [--weight-per-min 600]

- 요청: {"type":"fundingHistory","coin":C,"startTime":ms}  (endTime 생략 = 현재까지)
- 시간 범위 응답은 최대 500건 → 마지막 time + 1을 다음 startTime으로 이어받는다 (HL_API_NOTES.md)
  (명세의 "7일 단위 분할"보다 요청 수가 적다: 1시간 펀딩 기준 요청당 약 20일분)
- 가중치: 기본 20 + 응답 20건당 1. 수집기와 IP를 같이 쓰므로 기본 한도 600/분 (공식 1200의 절반)
- 상장폐지 코인 포함 (과거 연구용)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import statistics
import sys
from collections import Counter

import aiohttp

from ..raw_collector.rawfile import iso, utc_now
from .common import run_locked, BackfillWriter, State, WeightLimiter, date_ms, ms_iso, write_report

log = logging.getLogger("backfill.hl_funding")
SOURCE = "hl_funding"
PAGE = 500


async def post(http, url, body):
    async with http.post(url, json=body) as r:
        text = await r.text()
        if r.status != 200:
            raise RuntimeError(f"HTTP {r.status}: {text[:200]}")
        return text


async def run(args) -> dict:
    root = args.data_root
    writer = BackfillWriter(root, SOURCE)
    state = State(root, SOURCE)
    lim = WeightLimiter(args.weight_per_min)
    since = date_ms(args.since)
    report = {"source": SOURCE, "started_at": iso(utc_now()), "since": args.since, "coins": {}}
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as http:
        await lim.acquire(20)
        meta = json.loads(await post(http, args.rest_url, {"type": "meta"}))
        uni = meta.get("universe", [])
        coins = [u["name"] for u in uni if args.include_delisted or not u.get("isDelisted")]
        if args.coins:
            want = set(args.coins.split(","))
            coins = [c for c in coins if c in want]
        log.info("coins=%d", len(coins))
        for i, coin in enumerate(coins, 1):
            st = state.get(coin, {})
            cursor = max(st.get("cursor_ms", since), since)
            n = 0
            first = last = None
            diffs: Counter = Counter()
            prev_t = st.get("last_ms")
            while True:
                body = {"type": "fundingHistory", "coin": coin, "startTime": cursor}
                text = None
                for attempt in range(5):
                    try:
                        await lim.acquire(20)
                        text = await post(http, args.rest_url, body)
                        break
                    except Exception as e:  # noqa: BLE001
                        log.warning("%s %s 실패(%d): %s", coin, ms_iso(cursor), attempt + 1, e)
                        await asyncio.sleep(2 ** attempt)
                if text is None:
                    state.fail(coin=coin, cursor_ms=cursor, request=body)
                    break
                rows = json.loads(text)
                lim.charge(len(rows) // 20)
                if not rows:
                    break
                writer.write(body, text)
                writer.flush()
                for r in rows:
                    t = int(r["time"])
                    if prev_t is not None:
                        diffs[t - prev_t] += 1
                    prev_t = t
                first = first if first is not None else int(rows[0]["time"])
                last = int(rows[-1]["time"])
                n += len(rows)
                cursor = last + 1
                state.set(coin, {"cursor_ms": cursor, "last_ms": last, "updated_at": iso(utc_now())})
                if len(rows) < PAGE:
                    break
            interval = statistics.mode(diffs.elements()) if diffs else None
            report["coins"][coin] = {
                "rows_this_run": n,
                "first": ms_iso(first) if first else None,
                "last": ms_iso(last) if last else None,
                "interval_ms_mode": interval,
                "irregular_steps": sum(c for d, c in diffs.items() if d != interval),
            }
            if i % 20 == 0:
                log.info("%d/%d 코인 완료", i, len(coins))
    writer.close()
    report["finished_at"] = iso(utc_now())
    report["total_rows_this_run"] = sum(v["rows_this_run"] for v in report["coins"].values())
    report["failures_file"] = str(state.fail_path)
    report["report_file"] = str(write_report(root, SOURCE, report))
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="omniscope.backfill.hl_funding")
    ap.add_argument("--since", default="2023-01-01")
    ap.add_argument("--coins", default=None)
    ap.add_argument("--include-delisted", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--weight-per-min", type=int, default=600)
    ap.add_argument("--rest-url", default="https://api.hyperliquid.xyz/info")
    ap.add_argument("--data-root", default="data/raw")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    rep = run_locked(args.data_root, SOURCE, lambda: run(args))
    print(json.dumps({k: v for k, v in rep.items() if k != "coins"}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
