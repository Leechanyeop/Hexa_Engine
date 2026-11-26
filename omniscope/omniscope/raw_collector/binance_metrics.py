"""바이낸스 USDⓈ-M metrics 실시간 폴러 (OMNISCOPE 0단계 확장, 설계안 O-6).

- 5분 봉이 닫힌 뒤 `delay_after_close_sec`(기본 60초) 기다렸다가 조회
- 코인 × 지표 엔드포인트, 키 없음, 읽기 전용
- 원본 파일: data/raw/binance_metrics/{YYYY-MM-DD}/{HH}.jsonl.zst
  한 줄 = {"observed_at", "raw": {"poll": "binance_metrics", "endpoint", "symbol", "req", "status", "resp"}}
  (source_kind = live — 원본 파일 위치로 구분, 백필은 data/raw/backfill/ 아래)
- 응답의 `timestamp`가 행 시각. 공개 지연 = observed_at − 그 시각 (일일 보고 tools/metrics_daily.py)
- 같은 행을 여러 번 받으면(limit>1) 가장 먼저 받은 시각이 그 값의 available_at
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from .rawfile import HourlyZstdWriter, raw_line, utc_now

log = logging.getLogger("omniscope_raw.binance_metrics")

OBSERVER = "binance_metrics"
STREAM = "poll:binance_metrics"

# [확인 필요: 공식 문서 경로·필드 재확인 — 매일 대조(tools/metrics_daily.py)가 실제로 맞는지 검증]
DEFAULT_ENDPOINTS = {
    "openInterestHist": "/futures/data/openInterestHist",
    "topLongShortAccountRatio": "/futures/data/topLongShortAccountRatio",
    "topLongShortPositionRatio": "/futures/data/topLongShortPositionRatio",
    "globalLongShortAccountRatio": "/futures/data/globalLongShortAccountRatio",
    "takerlongshortRatio": "/futures/data/takerlongshortRatio",
}
DEFAULT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT", "ADAUSDT", "AVAXUSDT",
                   "LINKUSDT", "LTCUSDT"]


@dataclass
class MetricsConfig:
    enabled: bool = True
    base_url: str = "https://fapi.binance.com"
    symbols: list[str] = field(default_factory=lambda: list(DEFAULT_SYMBOLS))
    endpoints: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_ENDPOINTS))
    period: str = "5m"
    period_sec: int = 300
    delay_after_close_sec: float = 60.0
    limit: int = 3                 # 최근 3칸 — 늦게 올라온 행도 잡는다
    request_pause_sec: float = 0.1  # 50건 ≈ 5초. 바이낸스 이 엔드포인트 묶음 한도 IP당 5분 1000회
    retries: int = 2
    http_timeout_sec: float = 10.0

    @classmethod
    def from_dict(cls, d: dict | None) -> "MetricsConfig":
        d = d or {}
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


def next_poll_time(now: datetime, period_sec: int, delay: float) -> datetime:
    """다음 봉 닫힘 + delay 시각."""
    ts = now.timestamp()
    close = (ts - delay) // period_sec * period_sec + period_sec
    return datetime.fromtimestamp(close + delay, UTC)


class BinanceMetricsPoller:
    def __init__(self, collector, cfg: MetricsConfig):
        self.c = collector
        self.cfg = cfg
        self.writer = HourlyZstdWriter(collector.root, OBSERVER, collector.cfg.zstd_level,
                                       collector.cfg.flush_interval_sec)
        self.last_ok: datetime | None = None
        self.cycles = 0

    def write(self, observed_at: datetime, obj: dict) -> None:
        if self.c.guard_blocks("all"):
            return
        self.writer.write(observed_at, raw_line(observed_at, json.dumps(obj, separators=(",", ":"))))

    async def _get(self, endpoint: str, path: str, symbol: str):
        params = {"symbol": symbol, "period": self.cfg.period, "limit": self.cfg.limit}
        url = self.cfg.base_url + path
        last_err = None
        for attempt in range(self.cfg.retries + 1):
            try:
                async with self.c.http.get(url, params=params,
                                           timeout=self.c.http_timeout(self.cfg.http_timeout_sec)) as r:
                    text = await r.text()
                    recv = utc_now()
                    try:
                        body = json.loads(text)
                    except json.JSONDecodeError:
                        body = text[:500]
                    self.write(recv, {"poll": "binance_metrics", "endpoint": endpoint, "symbol": symbol,
                                      "req": params, "status": r.status, "resp": body})
                    if r.status == 200:
                        return True
                    last_err = f"HTTP {r.status}"
                    if r.status in (418, 429):
                        await asyncio.sleep(5 * (attempt + 1))
            except Exception as e:  # noqa: BLE001
                last_err = f"{type(e).__name__}: {str(e)[:100]}"
            if attempt < self.cfg.retries:
                await asyncio.sleep(1 + attempt)
        self.c.hb.set(STREAM, last_error=f"{endpoint} {symbol}: {last_err}")
        self.c.hb.count("bm_errors")
        return False

    async def poll_once(self) -> tuple[int, int]:
        ok = fail = 0
        for symbol in self.cfg.symbols:
            for endpoint, path in self.cfg.endpoints.items():
                if self.c.stopping.is_set():
                    return ok, fail
                if await self._get(endpoint, path, symbol):
                    ok += 1
                else:
                    fail += 1
                await asyncio.sleep(self.cfg.request_pause_sec)
        return ok, fail

    async def run(self) -> None:
        while not self.c.stopping.is_set():
            t = next_poll_time(utc_now(), self.cfg.period_sec, self.cfg.delay_after_close_sec)
            if await self.c._sleep_or_stop((t - utc_now()).total_seconds()):
                break
            if self.c.guard_blocks("all"):
                continue
            ok, fail = await self.poll_once()
            self.cycles += 1
            now = utc_now()
            self.c.hb.count("bm_cycles")
            self.c.hb.count("bm_requests_ok", ok)
            self.c.hb.set(STREAM, last_cycle_ok=ok, last_cycle_fail=fail)
            if ok:
                self.c.hb.touch(STREAM, now)
                if self.c.gaps.is_open(STREAM):
                    self.c.gaps.close(STREAM, now)
                self.last_ok = now
            elif self.last_ok is not None:
                self.c.gaps.open(STREAM, self.last_ok, "poll_failed")
        self.writer.close()
