"""백필 공통: 원본 기록, 이어받기 상태, 실패 기록, 가중치 속도 제한.

원본: data/raw/backfill/{source}/{YYYY-MM-DD}.jsonl.zst  (날짜 = 실제로 내려받은 날, UTC)
한 줄: {"observed_at": <실제 받은 시각>, "source_kind": "backfill", "request": {...}, "raw": <원본>}
D-008: observed_at은 다른 값으로 바꾸지 않는다. 사건 시각은 raw 안의 값.
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from pathlib import Path

import zstandard as zstd

from ..raw_collector.rawfile import append_jsonl, iso, repair_tail, utc_now, write_json_atomic


class BackfillWriter:
    def __init__(self, root: Path, source: str, flush_every: int = 50):
        self.dir = Path(root) / "backfill" / source
        self.dir.mkdir(parents=True, exist_ok=True)
        self.flush_every = flush_every
        self._day = None
        self._fh = None
        self._zw = None
        self._pending = 0
        self.lines = 0

    def write(self, request: dict, raw_text: str, observed_at: datetime | None = None) -> datetime:
        observed_at = observed_at or utc_now()
        day = observed_at.strftime("%Y-%m-%d")
        if day != self._day:
            self.close()
            path = self.dir / f"{day}.jsonl.zst"
            repair_tail(path)
            self._fh = open(path, "ab")
            self._day = day
        if self._zw is None:
            self._zw = zstd.ZstdCompressor(level=6).stream_writer(self._fh, closefd=False)
        line = (
            b'{"observed_at":"' + iso(observed_at).encode() + b'","source_kind":"backfill","request":'
            + json.dumps(request, separators=(",", ":")).encode() + b',"raw":' + raw_text.encode() + b"}\n"
        )
        self._zw.write(line)
        self.lines += 1
        self._pending += 1
        if self._pending >= self.flush_every:
            self.flush()
        return observed_at

    def flush(self) -> None:
        if self._zw is not None:
            self._zw.flush(zstd.FLUSH_FRAME)
            self._zw.close()
            self._zw = None
        if self._fh is not None:
            self._fh.flush()
        self._pending = 0

    def close(self) -> None:
        self.flush()
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        self._day = None


class State:
    """이어받기 상태: data/raw/backfill/_state/{source}.json"""

    def __init__(self, root: Path, source: str):
        self.path = Path(root) / "backfill" / "_state" / f"{source}.json"
        self.fail_path = Path(root) / "backfill" / "_state" / f"{source}_failures.jsonl"
        try:
            self.data = json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            self.data = {}

    def get(self, key: str, default=None):
        return self.data.get(key, default)

    def set(self, key: str, value) -> None:
        self.data[key] = value
        write_json_atomic(self.path, self.data)

    def fail(self, **rec) -> None:
        append_jsonl(self.fail_path, {"at": iso(utc_now()), **rec})


class WeightLimiter:
    """분당 가중치 한도 (슬라이딩 60초)."""

    def __init__(self, per_min: int):
        self.per_min = per_min
        self.events: list[tuple[float, int]] = []

    async def acquire(self, weight: int) -> None:
        while True:
            now = time.monotonic()
            self.events = [(t, w) for t, w in self.events if now - t < 60]
            used = sum(w for _, w in self.events)
            if used + weight <= self.per_min:
                self.events.append((now, weight))
                return
            wait = 60 - (now - self.events[0][0]) + 0.05
            await asyncio.sleep(max(wait, 0.05))

    def charge(self, weight: int) -> None:
        if weight > 0:
            self.events.append((time.monotonic(), weight))


def date_ms(s: str) -> int:
    return int(datetime.fromisoformat(s).replace(tzinfo=UTC).timestamp() * 1000)


def ms_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat()


def write_report(root: Path, source: str, report: dict) -> Path:
    p = Path(root) / "backfill" / "_reports" / f"{source}_{utc_now():%Y%m%dT%H%M%SZ}.json"
    write_json_atomic(p, report)
    return p


class SourceLock:
    """소스별 백필 잠금 — 같은 소스 백필은 서버 전체에서 동시에 하나만.

    `data/raw/backfill/_state/{source}.lock`에 flock (같은 디스크를 쓰는 다른 컨테이너끼리도 통함).
    잡지 못하면 AlreadyRunning을 올린다 → 실행 스크립트가 이유를 출력하고 종료 코드 3으로 끝난다.
    """

    def __init__(self, root: Path, source: str):
        self.path = Path(root) / "backfill" / "_state" / f"{source}.lock"
        self.source = source
        self._fh = None

    def __enter__(self):
        import fcntl
        import os
        import socket

        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.seek(0)
            holder = fh.read().strip() or "(정보 없음)"
            fh.close()
            raise AlreadyRunning(f"{self.source} 백필이 이미 실행 중입니다 — 잡고 있는 쪽: {holder}")
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps({"pid": os.getpid(), "host": socket.gethostname(), "since": iso(utc_now())}))
        fh.flush()
        self._fh = fh
        return self

    def __exit__(self, *exc):
        import fcntl

        if self._fh:
            self._fh.seek(0)
            self._fh.truncate()
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None
        return False


class AlreadyRunning(RuntimeError):
    pass


def run_locked(root, source: str, coro_factory):
    """잠금을 잡고 asyncio로 실행. 이미 실행 중이면 종료 코드 3."""
    import asyncio
    import sys

    try:
        with SourceLock(root, source):
            return asyncio.run(coro_factory())
    except AlreadyRunning as e:
        print(f"[중단] {e}. 두 개가 동시에 돌면 HL 가중치 한도(1200/분)를 넘을 수 있어 막았습니다.", file=sys.stderr)
        raise SystemExit(3)
