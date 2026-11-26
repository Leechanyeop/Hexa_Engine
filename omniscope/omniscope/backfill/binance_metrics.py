"""바이낸스 USDⓈ-M 선물 일별 metrics(OI·롱숏 비율) 백필 — data.binance.vision.

python -m omniscope.backfill.binance_metrics --since 2022-01-01 --symbols BTCUSDT,ETHUSDT

- 파일: data/futures/um/daily/metrics/{S}/{S}-metrics-{YYYY-MM-DD}.zip (+ .CHECKSUM, sha256)
- 있는 날짜는 S3 목록(XML)으로 먼저 확인 → 없는 날을 404로 하나씩 두드리지 않음.
  목록이 막히면 날짜를 하나씩 시도(--no-listing).
- 원본은 CSV 텍스트를 그대로 저장. 해상도(행 간격)·컬럼은 실측해서 보고서에 남긴다
  (명세 [확인 필요: 해상도 5분/일, 파일 경로·컬럼]).
- 공개 지연: 일별 파일은 다음 날 공개 (명세 §12, get_features 규칙).
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import io
import json
import logging
import re
import sys
import zipfile
from collections import Counter
from datetime import UTC, date, datetime, timedelta

import aiohttp

from ..raw_collector.rawfile import iso, utc_now
from .common import run_locked, BackfillWriter, State, write_report

log = logging.getLogger("backfill.binance_metrics")
SOURCE = "binance_metrics"
BASE = "https://data.binance.vision/data/futures/um/daily/metrics"
LIST_URL = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
DEFAULT_SYMBOLS = "BTCUSDT,ETHUSDT,SOLUSDT,BNBUSDT,XRPUSDT,DOGEUSDT,ADAUSDT,AVAXUSDT,LINKUSDT,LTCUSDT"


async def list_dates(http, symbol: str, list_url: str) -> set[str] | None:
    prefix = f"data/futures/um/daily/metrics/{symbol}/"
    dates: set[str] = set()
    marker = ""
    for _ in range(50):
        params = {"delimiter": "/", "prefix": prefix}
        if marker:
            params["marker"] = marker
        async with http.get(list_url, params=params) as r:
            if r.status != 200:
                return None
            xml = await r.text()
        keys = re.findall(r"<Key>([^<]+)</Key>", xml)
        for k in keys:
            m = re.search(r"-metrics-(\d{4}-\d{2}-\d{2})\.zip$", k)
            if m:
                dates.add(m.group(1))
        if "<IsTruncated>true</IsTruncated>" not in xml or not keys:
            break
        marker = keys[-1]
    return dates


async def fetch(http, url: str) -> tuple[int, bytes]:
    async with http.get(url) as r:
        return r.status, await r.read()


def parse_csv(text: str) -> tuple[list[str], list[list[str]]]:
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return [], []
    return rows[0], rows[1:]


async def one_day(http, sem, symbol: str, d: str, base: str) -> dict:
    name = f"{symbol}-metrics-{d}.zip"
    url = f"{base}/{symbol}/{name}"
    async with sem:
        for attempt in range(4):
            try:
                st, data = await fetch(http, url)
                if st == 404:
                    return {"date": d, "status": "missing"}
                if st != 200:
                    raise RuntimeError(f"HTTP {st}")
                cst, cdata = await fetch(http, url + ".CHECKSUM")
                received = utc_now()
                sha = hashlib.sha256(data).hexdigest()
                checksum_ok = None
                if cst == 200:
                    checksum_ok = cdata.decode().split()[0].strip().lower() == sha
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    inner = z.namelist()[0]
                    text = z.read(inner).decode()
                return {"date": d, "status": "ok", "url": url, "sha256": sha, "checksum_ok": checksum_ok,
                        "inner": inner, "csv": text, "received": received}
            except Exception as e:  # noqa: BLE001
                err = str(e)[:200]
                await asyncio.sleep(2 ** attempt)
        return {"date": d, "status": "error", "error": err}


def analyze(header: list[str], rows: list[list[str]], prev_last: str | None) -> tuple[Counter, str | None]:
    diffs: Counter = Counter()
    if not header or "create_time" not in header:
        return diffs, prev_last
    i = header.index("create_time")
    last = prev_last
    for r in rows:
        if len(r) <= i:
            continue
        t = r[i]
        if last:
            try:
                dt = (datetime.fromisoformat(t) - datetime.fromisoformat(last)).total_seconds()
                diffs[int(dt)] += 1
            except ValueError:
                pass
        last = t
    return diffs, last


async def run(args) -> dict:
    root = args.data_root
    writer = BackfillWriter(root, SOURCE)
    state = State(root, SOURCE)
    sem = asyncio.Semaphore(args.concurrency)
    start = date.fromisoformat(args.since)
    end = date.fromisoformat(args.until) if args.until else (datetime.now(UTC).date() - timedelta(days=1))
    report = {"source": SOURCE, "started_at": iso(utc_now()), "since": str(start), "until": str(end), "symbols": {}}
    headers: Counter = Counter()
    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as http:
        for symbol in [s.strip().upper() for s in args.symbols.split(",") if s.strip()]:
            done_until = state.get(symbol, {}).get("done_until")
            first_day = max(start, date.fromisoformat(done_until) + timedelta(days=1)) if done_until else start
            all_days = [str(first_day + timedelta(days=k)) for k in range((end - first_day).days + 1)]
            listed = None if args.no_listing else await list_dates(http, symbol, args.list_url)
            if listed is not None:
                days = [d for d in all_days if d in listed]
                not_listed = len(all_days) - len(days)
            else:
                days, not_listed = all_days, None
            log.info("%s: 대상 %d일 (목록에 없음 %s)", symbol, len(days), not_listed)
            ok = missing = errors = rows_total = 0
            bad_checksum = 0
            diffs: Counter = Counter()
            last_ct = None
            first_ok = last_ok = None
            blocked = False  # 오류가 난 날 이후로는 이어받기 지점을 올리지 않는다 (재실행 시 다시 시도)
            for chunk_start in range(0, len(days), 30):
                chunk = days[chunk_start:chunk_start + 30]
                results = await asyncio.gather(*(one_day(http, sem, symbol, d, args.base) for d in chunk))
                for res in sorted(results, key=lambda r: r["date"]):
                    if res["status"] == "missing":
                        missing += 1
                        continue
                    if res["status"] == "error":
                        errors += 1
                        state.fail(symbol=symbol, date=res["date"], error=res.get("error"))
                        continue
                    if res["checksum_ok"] is False:
                        bad_checksum += 1
                        state.fail(symbol=symbol, date=res["date"], error="checksum_mismatch")
                    raw = json.dumps({"file": res["inner"], "sha256": res["sha256"],
                                      "checksum_ok": res["checksum_ok"], "csv": res["csv"]}, separators=(",", ":"))
                    writer.write({"url": res["url"], "symbol": symbol, "date": res["date"]}, raw, res["received"])
                    header, rows = parse_csv(res["csv"])
                    headers[",".join(header)] += 1
                    d2, last_ct = analyze(header, rows, last_ct)
                    diffs.update(d2)
                    rows_total += len(rows)
                    ok += 1
                    first_ok = first_ok or res["date"]
                    last_ok = res["date"]
                writer.flush()
                # 이어받기: 이 묶음에서 오류 없이 처리된 마지막 날짜까지
                if any(r["status"] == "error" for r in results):
                    blocked = True
                if chunk and not blocked:
                    state.set(symbol, {"done_until": chunk[-1], "updated_at": iso(utc_now())})
            report["symbols"][symbol] = {
                "days_ok": ok, "days_missing_404": missing, "days_error": errors, "not_in_listing": not_listed,
                "checksum_mismatch": bad_checksum, "rows": rows_total, "first": first_ok, "last": last_ok,
                "row_interval_sec_top": diffs.most_common(5),
            }
    writer.close()
    report["csv_headers_seen"] = headers.most_common()
    report["finished_at"] = iso(utc_now())
    report["failures_file"] = str(state.fail_path)
    report["report_file"] = str(write_report(root, SOURCE, report))
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="omniscope.backfill.binance_metrics")
    ap.add_argument("--since", default="2022-01-01")
    ap.add_argument("--until", default=None, help="기본: 어제(UTC)")
    ap.add_argument("--symbols", default=DEFAULT_SYMBOLS)
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--list-url", default=LIST_URL)
    ap.add_argument("--no-listing", action="store_true")
    ap.add_argument("--data-root", default="data/raw")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    rep = run_locked(args.data_root, SOURCE, lambda: run(args))
    print(json.dumps(rep, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
