"""HL 원본 수집기 최소판 (명세 v1.2 §1A, D-008).

수집: WS trades(주소 포함) · WS l2Book(10초마다 코인별 최신 1줄) ·
      REST metaAndAssetCtxs(60초) · REST meta(1시간)
하지 않는 것: normalize, 이상치 감지, 이벤트 발행, 알림, 서명·주문 (키 없음, 읽기 전용)
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import shutil
import statistics
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiohttp
import websockets

from .binance_metrics import BinanceMetricsPoller, MetricsConfig
from .disk_guard import DiskGuard, GuardConfig
from .rawfile import HourlyZstdWriter, iso, raw_line, utc_now
from .state import GapLog, Heartbeat, clock_check, restart_gap

log = logging.getLogger("omniscope_raw")

OBSERVER = "hl_market"


@dataclass
class Config:
    rest_url: str = "https://api.hyperliquid.xyz/info"
    ws_url: str = "wss://api.hyperliquid.xyz/ws"
    data_root: str = "data/raw"
    coins: str | list[str] = "all"            # "all" = meta의 상장 코인 전부 (isDelisted 제외)
    include_delisted: bool = False
    asset_ctx_interval_sec: int = 60
    meta_refresh_sec: int = 3600
    book_summary_interval_sec: int = 10
    book_levels: int = 20                     # HL 기본 응답이 20단계
    coins_per_connection: int = 50            # 코인당 구독 2개(trades, l2Book) → 연결당 구독 100
    max_connections: int = 8                  # HL 한도 IP당 10, 여유 2
    no_message_timeout_sec: int = 60
    ping_interval_sec: int = 30
    subscribe_pause_sec: float = 0.05         # 보낸 메시지 한도 2000/분 대비 여유
    flush_interval_sec: float = 30.0
    zstd_level: int = 3
    heartbeat_interval_sec: int = 10
    clock_check_interval_sec: int = 6 * 3600
    clock_warn_ms: float = 100.0
    http_timeout_sec: float = 15.0
    poll_retry_sec: float = 2.0
    stop_after_sec: float | None = None       # 테스트용
    binance_metrics: dict | None = None       # 설정 파일 binance_metrics 블록 (없으면 끔)
    disk_guard: dict | None = None            # 설정 파일 disk_guard 블록

    @classmethod
    def from_dict(cls, d: dict) -> "Config":
        known = {k: v for k, v in (d or {}).items() if k in cls.__dataclass_fields__}
        return cls(**known)


@dataclass
class Shard:
    idx: int
    coins: list[str] = field(default_factory=list)
    ws: object | None = None
    last_data: datetime | None = None
    task: asyncio.Task | None = None

    @property
    def stream(self) -> str:
        return f"ws{self.idx}"


class RawCollector:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.root = Path(cfg.data_root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.writer = HourlyZstdWriter(self.root, OBSERVER, cfg.zstd_level, cfg.flush_interval_sec)
        self.gaps = GapLog(self.root)
        self.hb = Heartbeat(self.root)
        self.shards: list[Shard] = []
        self.coin_shard: dict[str, Shard] = {}
        self.books: dict[str, tuple[str, datetime]] = {}
        self.books_written: dict[str, datetime] = {}
        self.lag_samples: list[float] = []
        self.stopping = asyncio.Event()
        self.http: aiohttp.ClientSession | None = None
        self._tasks: list[asyncio.Task] = []
        self.guard = DiskGuard(self.root, GuardConfig.from_dict(cfg.disk_guard))
        self.metrics = None

    # ---------- 공통 ----------
    def guard_blocks(self, kind: str) -> bool:
        return self.guard.cfg.enabled and self.guard.blocks(kind)

    def http_timeout(self, sec: float):
        return aiohttp.ClientTimeout(total=sec)

    def _write(self, observed_at: datetime, raw_text: str) -> None:
        if self.guard_blocks("all"):
            return
        self.writer.write(observed_at, raw_line(observed_at, raw_text))

    async def _post(self, body: dict) -> tuple[str, datetime]:
        assert self.http is not None
        async with self.http.post(self.cfg.rest_url, json=body) as r:
            text = await r.text()
            received = utc_now()
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status}: {text[:200]}")
            return text, received

    async def _sleep_or_stop(self, sec: float) -> bool:
        """sec 동안 대기. 정지 신호가 오면 True."""
        try:
            await asyncio.wait_for(self.stopping.wait(), timeout=max(sec, 0))
            return True
        except asyncio.TimeoutError:
            return False

    # ---------- 코인 목록 / 샤드 ----------
    def _coins_from_meta(self, meta: dict) -> list[str]:
        uni = meta.get("universe", [])
        if isinstance(self.cfg.coins, list):
            wanted = set(self.cfg.coins)
            return [u["name"] for u in uni if u["name"] in wanted]
        return [u["name"] for u in uni if self.cfg.include_delisted or not u.get("isDelisted")]

    def _per_conn(self, total: int) -> int:
        per = self.cfg.coins_per_connection
        need = -(-total // per)
        if need > self.cfg.max_connections:
            per = -(-total // self.cfg.max_connections)
            log.warning("coins=%d → 연결당 코인 %d로 늘림 (max_connections=%d)", total, per, self.cfg.max_connections)
        return per

    def add_coins(self, coins: list[str]) -> list[str]:
        new = [c for c in coins if c not in self.coin_shard]
        if not new:
            return []
        total_subs = (len(self.coin_shard) + len(new)) * 2
        if total_subs > 950:  # HL 한도 IP당 구독 1000
            log.error("구독 %d개 > 950 — HL 한도(1000) 근접. coins 목록을 줄이세요", total_subs)
            if hasattr(self, "hb"):
                self.hb.extra["sub_limit_warning"] = total_subs
        per = self._per_conn(len(self.coin_shard) + len(new))
        for c in new:
            target = next((s for s in self.shards if len(s.coins) < per), None)
            if target is None:
                if len(self.shards) < self.cfg.max_connections:
                    target = Shard(idx=len(self.shards))
                    self.shards.append(target)
                else:
                    target = min(self.shards, key=lambda s: len(s.coins))
            target.coins.append(c)
            self.coin_shard[c] = target
            if target.ws is not None:  # 이미 연결된 샤드면 바로 구독
                asyncio.create_task(self._subscribe(target.ws, c))
            if target.task is None and self.http is not None:
                target.task = asyncio.create_task(self._ws_loop(target), name=target.stream)
                self._tasks.append(target.task)
        return new

    # ---------- REST ----------
    async def _meta_loop(self) -> None:
        first = True
        while not self.stopping.is_set():
            try:
                text, recv = await self._post({"type": "meta"})
                self._write(recv, '{"poll":"meta","resp":' + text + "}")
                self.hb.touch("poll:meta", recv)
                coins = self._coins_from_meta(json.loads(text))
                new = self.add_coins(coins)
                if new and not first:
                    log.info("new coins: %s", new)
                    self.hb.extra.setdefault("new_coins_seen", []).extend([[iso(recv), c] for c in new])
                self.hb.set("poll:meta", coins_total=len(self.coin_shard))
                first = False
                wait = self.cfg.meta_refresh_sec
            except Exception as e:  # noqa: BLE001
                log.warning("meta 실패: %s", e)
                self.hb.set("poll:meta", last_error=str(e)[:200])
                wait = 10 if first else 60
            if await self._sleep_or_stop(wait):
                return

    async def _asset_ctx_loop(self) -> None:
        stream = "poll:metaAndAssetCtxs"
        iv = self.cfg.asset_ctx_interval_sec
        last_ok: datetime | None = None
        while not self.stopping.is_set():
            # 매 분 정각 + 1초에 맞춘다 (1분 해상도 정렬)
            now = utc_now()
            nxt = (now.replace(second=0, microsecond=0) + timedelta(seconds=iv)) if iv == 60 else now + timedelta(seconds=iv)
            ok = False
            for attempt in range(3):
                try:
                    text, recv = await self._post({"type": "metaAndAssetCtxs"})
                    self._write(recv, '{"poll":"metaAndAssetCtxs","resp":' + text + "}")
                    self.hb.touch(stream, recv)
                    self.hb.count("asset_ctx_polls")
                    if self.gaps.is_open(stream):
                        self.gaps.close(stream, recv)
                    last_ok = recv
                    ok = True
                    break
                except Exception as e:  # noqa: BLE001
                    log.warning("metaAndAssetCtxs 실패(%d): %s", attempt + 1, e)
                    self.hb.set(stream, last_error=str(e)[:200])
                    if await self._sleep_or_stop(self.cfg.poll_retry_sec * (attempt + 1)):
                        return
            if not ok and last_ok is not None:
                self.gaps.open(stream, last_ok, "poll_failed")
            delay = (nxt + timedelta(seconds=1) - utc_now()).total_seconds() if iv == 60 else iv
            if await self._sleep_or_stop(delay):
                return

    # ---------- WS ----------
    async def _subscribe(self, ws, coin: str) -> None:
        for typ in ("trades", "l2Book"):
            await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": typ, "coin": coin}}))
            await asyncio.sleep(self.cfg.subscribe_pause_sec)

    async def _pinger(self, ws) -> None:
        while True:
            await asyncio.sleep(self.cfg.ping_interval_sec)
            await ws.send('{"method":"ping"}')

    async def _ws_loop(self, shard: Shard) -> None:
        backoff = 1.0
        while not self.stopping.is_set():
            reason = "unknown"
            pinger = None
            try:
                async with websockets.connect(
                    self.cfg.ws_url, ping_interval=None, max_size=None, open_timeout=15, close_timeout=5
                ) as ws:
                    shard.ws = ws
                    for c in list(shard.coins):
                        await self._subscribe(ws, c)
                    self.hb.set(shard.stream, connected=True, coins=len(shard.coins))
                    pinger = asyncio.create_task(self._pinger(ws))
                    last_data_mono = asyncio.get_running_loop().time()
                    while not self.stopping.is_set():
                        remain = self.cfg.no_message_timeout_sec - (asyncio.get_running_loop().time() - last_data_mono)
                        if remain <= 0:
                            raise asyncio.TimeoutError
                        msg = await asyncio.wait_for(ws.recv(), timeout=remain)
                        if self._handle(shard, msg if isinstance(msg, str) else msg.decode(), utc_now()):
                            last_data_mono = asyncio.get_running_loop().time()
                            backoff = 1.0
                    reason = "stopping"
            except asyncio.TimeoutError:
                reason = f"no_data_{self.cfg.no_message_timeout_sec}s"
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001  (ConnectionClosed, OSError, InvalidStatus ...)
                reason = f"{type(e).__name__}: {str(e)[:120]}"
            finally:
                if pinger:
                    pinger.cancel()
                shard.ws = None
                self.hb.set(shard.stream, connected=False, last_disconnect=reason)
            if self.stopping.is_set():
                return
            start = shard.last_data or utc_now()
            self.gaps.open(shard.stream, start, reason, coins=list(shard.coins))
            self.hb.count("ws_reconnects")
            log.warning("%s 끊김 (%s), %.0f초 후 재연결", shard.stream, reason, backoff)
            if await self._sleep_or_stop(backoff + random.uniform(0, 1)):
                return
            backoff = min(60.0, backoff * 2)

    def _handle(self, shard: Shard, text: str, now: datetime) -> bool:
        """메시지 처리. 데이터 메시지면 True."""
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            self.hb.count("bad_json")
            return False
        ch = obj.get("channel")
        if ch in ("pong", "subscriptionResponse"):
            if ch == "subscriptionResponse":
                self.hb.count("sub_acks")
            return False
        if ch == "error":
            self.hb.count("ws_errors")
            self.hb.set(shard.stream, last_error=str(obj.get("data"))[:200])
            log.warning("%s error: %s", shard.stream, obj.get("data"))
            return False
        if self.gaps.is_open(shard.stream):
            self.gaps.close(shard.stream, now)
        shard.last_data = now
        self.hb.touch(shard.stream, now)
        if ch == "trades":
            data = obj.get("data") or []
            self._write(now, text)
            self.hb.count("trade_msgs")
            self.hb.count("trades", len(data))
            if data:
                t = max(int(d.get("time", 0)) for d in data)
                if t:
                    self.lag_samples.append((now.timestamp() * 1000) - t)
        elif ch == "l2Book":
            coin = (obj.get("data") or {}).get("coin")
            if coin:
                self.books[coin] = (text, now)
            self.hb.count("book_msgs")
        else:  # 모르는 채널도 버리지 않는다
            self._write(now, text)
            self.hb.count("other_msgs")
        return True

    def _book_line(self, text: str) -> str:
        n = self.cfg.book_levels
        obj = json.loads(text)
        levels = obj.get("data", {}).get("levels")
        if levels and any(len(side) > n for side in levels):
            obj["data"]["levels"] = [side[:n] for side in levels]
            return json.dumps(obj, separators=(",", ":"))
        return text

    def flush_books(self) -> int:
        if self.guard_blocks("book"):
            return 0
        batch = []
        for coin, (text, recv) in self.books.items():
            if self.books_written.get(coin) != recv:
                batch.append((recv, coin, text))
        batch.sort()
        for recv, coin, text in batch:
            self._write(recv, self._book_line(text))
            self.books_written[coin] = recv
        self.hb.count("book_snapshots", len(batch))
        return len(batch)

    async def _book_loop(self) -> None:
        iv = self.cfg.book_summary_interval_sec
        while not self.stopping.is_set():
            now = utc_now()
            nxt = now.timestamp() // iv * iv + iv
            if await self._sleep_or_stop(nxt - now.timestamp()):
                return
            self.flush_books()

    # ---------- 감시 ----------
    def _heartbeat_once(self, clean_stop: bool = False) -> None:
        if self.lag_samples:
            s = sorted(self.lag_samples)
            self.hb.extra["trade_lag_ms"] = {
                "p50": round(statistics.median(s), 1),
                "p95": round(s[int(len(s) * 0.95) - 1 if len(s) > 1 else 0], 1),
                "min": round(s[0], 1),
                "n": len(s),
                "note": "observed_at - trade.time. 음수면 서버 시계가 늦음",
            }
            self.lag_samples = []
        du = shutil.disk_usage(self.root)
        self.hb.extra["disk"] = {"free_gb": round(du.free / 1e9, 2), "used_pct": round(du.used / du.total * 100, 1)}
        self.hb.extra["disk_guard"] = self.guard.last or {"level": self.guard.level}
        self.hb.extra["writer"] = {"lines": self.writer.lines, "bytes_uncompressed": self.writer.bytes_in}
        self.hb.extra["open_gaps"] = sorted(self.gaps._open)
        self.hb.write(clean_stop=clean_stop)

    async def _heartbeat_loop(self) -> None:
        while not self.stopping.is_set():
            self._heartbeat_once()
            if await self._sleep_or_stop(self.cfg.heartbeat_interval_sec):
                return

    def _apply_guard(self, prev: str, new: str) -> None:
        now = utc_now()
        order = ["ok", "alert", "book_paused", "halted"]
        if order.index(new) > order.index(prev):
            log.error("디스크 보호 단계 %s → %s (%s)", prev, new, self.guard.last)
            if new in ("book_paused", "halted"):
                for s in self.shards:
                    self.gaps.open(f"book:{s.stream}", now, "disk_guard_book", cause="disk_guard")
            if new == "halted":
                self.gaps.open("collector", now, "disk_guard_halt", cause="disk_guard")
                self.writer.close()
                if self.metrics:
                    self.metrics.writer.close()
        else:
            log.warning("디스크 보호 단계 %s → %s (%s)", prev, new, self.guard.last)
            if prev == "halted" and new != "halted":
                self.gaps.close("collector", now)
            if new in ("ok", "alert"):
                for s in self.shards:
                    self.gaps.close(f"book:{s.stream}", now)

    async def _guard_loop(self) -> None:
        while not self.stopping.is_set():
            try:
                prev, new = self.guard.check()
                if prev != new:
                    self._apply_guard(prev, new)
            except OSError as e:
                log.warning("디스크 확인 실패: %s", e)
            if await self._sleep_or_stop(self.guard.cfg.interval_sec):
                return

    async def _clock_loop(self) -> None:
        while not self.stopping.is_set():
            rec = await asyncio.to_thread(clock_check, self.root, self.cfg.clock_warn_ms)
            self.hb.extra["clock"] = rec
            if rec.get("status") == "warn":
                log.warning("시계 오프셋 %.1fms > %.0fms", rec["offset_ms"], self.cfg.clock_warn_ms)
            elif rec.get("status") == "unavailable":
                log.warning("chronyc 확인 불가: %s", rec.get("note"))
            if await self._sleep_or_stop(self.cfg.clock_check_interval_sec):
                return

    # ---------- 실행 ----------
    async def run(self) -> None:
        now = utc_now()
        rg = restart_gap(self.hb.load_previous(), now)
        if rg:
            self.gaps.record("collector", rg[0], now, rg[1])
            log.info("재시작 공백 기록: %s ~ %s (%s)", iso(rg[0]), iso(now), rg[1])
        timeout = aiohttp.ClientTimeout(total=self.cfg.http_timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            self.http = http
            self._tasks += [
                asyncio.create_task(self._meta_loop(), name="meta"),
                asyncio.create_task(self._asset_ctx_loop(), name="asset_ctx"),
                asyncio.create_task(self._book_loop(), name="book"),
                asyncio.create_task(self._heartbeat_loop(), name="heartbeat"),
                asyncio.create_task(self._clock_loop(), name="clock"),
            ]
            if self.guard.cfg.enabled:
                self._tasks.append(asyncio.create_task(self._guard_loop(), name="disk_guard"))
            mcfg = MetricsConfig.from_dict(self.cfg.binance_metrics) if self.cfg.binance_metrics else None
            if mcfg and mcfg.enabled:
                self.metrics = BinanceMetricsPoller(self, mcfg)
                self._tasks.append(asyncio.create_task(self.metrics.run(), name="binance_metrics"))
            for s in self.shards:  # meta 전에 add_coins가 불린 경우(테스트)
                if s.task is None:
                    s.task = asyncio.create_task(self._ws_loop(s), name=s.stream)
                    self._tasks.append(s.task)
            if self.cfg.stop_after_sec:
                asyncio.get_running_loop().call_later(self.cfg.stop_after_sec, self.stopping.set)
            await self.stopping.wait()
            await self._shutdown()

    async def _shutdown(self) -> None:
        log.info("정지 중: 버퍼 정리")
        for s in self.shards:
            if s.ws is not None:
                try:
                    await s.ws.close()
                except Exception:  # noqa: BLE001
                    pass
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self.flush_books()
        self.writer.close()
        if self.metrics:
            self.metrics.writer.close()
        self.gaps.flush_open_on_stop()
        self._heartbeat_once(clean_stop=True)
        log.info("정상 종료")

    def stop(self) -> None:
        self.stopping.set()
