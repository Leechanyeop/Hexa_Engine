"""실행: python -m omniscope.raw_collector --config config/raw_collector.yaml"""
from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys

import yaml

from .collector import Config, RawCollector


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="omniscope.raw_collector")
    ap.add_argument("--config", default="config/raw_collector.yaml")
    ap.add_argument("--data-root", default=None)
    ap.add_argument("--stop-after", type=float, default=None, help="N초 뒤 정상 종료 (시험용)")
    ap.add_argument("--coins", default=None, help="쉼표 구분 코인 (시험용, 기본 all)")
    ap.add_argument("--no-binance", action="store_true", help="바이낸스 metrics 폴러 끄기")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format='{"ts":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}',
        stream=sys.stdout,
    )
    try:
        with open(args.config, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
    except FileNotFoundError:
        logging.warning("설정 파일 없음(%s) — 기본값 사용", args.config)
        raw = {}
    cfg = Config.from_dict(raw.get("hl_market", raw))
    cfg.binance_metrics = raw.get("binance_metrics")
    cfg.disk_guard = raw.get("disk_guard")
    if args.data_root:
        cfg.data_root = args.data_root
    if args.stop_after:
        cfg.stop_after_sec = args.stop_after
    if args.no_binance:
        cfg.binance_metrics = None
    if args.coins:
        cfg.coins = [c.strip() for c in args.coins.split(",") if c.strip()]

    async def runner() -> None:
        col = RawCollector(cfg)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, col.stop)
        await col.run()

    asyncio.run(runner())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
