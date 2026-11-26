"""원본 파일 쓰기·읽기 (명세 §5.5 / §1A 형식).

경로: {root}/{observer}/{YYYY-MM-DD}/{HH}.jsonl.zst  (UTC 기준 시각)
한 줄: {"observed_at": "<ISO UTC>", "raw": <원본 메시지 그대로>}

- 같은 시간대 파일이 이미 있으면 뒤에 새 zstd 프레임을 덧붙인다 (재시작 안전).
- flush_interval_sec마다 프레임을 닫고 fsync → 비정상 종료 시 잃는 양은 최대 그 간격.
- 읽기는 여러 프레임을 이어 읽고, 마지막 프레임이 잘려 있으면 거기까지만 읽는다.
"""
from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterator

import zstandard as zstd


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    """UTC ISO 문자열 (마이크로초, +00:00)."""
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


def raw_line(observed_at: datetime, raw_text: str) -> bytes:
    """원본 텍스트를 다시 직렬화하지 않고 그대로 끼워 넣는다 (숫자 문자열·순서 보존)."""
    return b'{"observed_at":"' + iso(observed_at).encode() + b'","raw":' + raw_text.encode() + b"}\n"


def repair_tail(p: Path) -> int:
    """이어 쓰기 전에 파일 끝의 덜 끝난 프레임을 잘라 낸다 (강제 종료 흔적).

    잘라 낸 바이트는 지우지 않고 `{파일}.tail-{UTC시각}.bin`으로 옮겨 둔다 (자동 삭제 금지 원칙).
    잘라 낸 바이트 수를 돌려준다 (0 = 정상).
    """
    if not p.exists():
        return 0
    data = p.read_bytes()
    if not data:
        return 0
    good = last_good_offset(data)
    if good >= len(data):
        return 0
    cut = data[good:]
    side = p.with_name(p.name + f".tail-{utc_now():%Y%m%dT%H%M%SZ}.bin")
    side.write_bytes(cut)
    with open(p, "r+b") as f:
        f.truncate(good)
        f.flush()
        os.fsync(f.fileno())
    append_jsonl(p.parents[2] / "_repairs.jsonl",
                 {"at": iso(utc_now()), "file": str(p), "cut_bytes": len(cut), "kept_as": side.name})
    return len(cut)


class HourlyZstdWriter:
    """observer 하나의 시간 단위 원본 파일 기록기."""

    def __init__(self, root: Path, observer: str, level: int = 3, flush_interval_sec: float = 30.0):
        self.root = Path(root)
        self.observer = observer
        self.level = level
        self.flush_interval_sec = flush_interval_sec
        self._key: tuple[str, str] | None = None
        self._fh: io.BufferedWriter | None = None
        self._zw = None
        self._last_flush = time.monotonic()
        self.bytes_in = 0
        self.lines = 0

    def path_for(self, dt: datetime) -> Path:
        dt = dt.astimezone(UTC)
        return self.root / self.observer / dt.strftime("%Y-%m-%d") / f"{dt:%H}.jsonl.zst"

    def _open(self, dt: datetime) -> None:
        p = self.path_for(dt)
        p.parent.mkdir(parents=True, exist_ok=True)
        repair_tail(p)
        self._fh = open(p, "ab")
        self._zw = zstd.ZstdCompressor(level=self.level).stream_writer(self._fh, closefd=False)
        self._key = (dt.strftime("%Y-%m-%d"), f"{dt:%H}")

    def _close_frame(self) -> None:
        if self._zw is not None:
            self._zw.flush(zstd.FLUSH_FRAME)
            self._zw.close()
            self._zw = None
        if self._fh is not None:
            self._fh.flush()
            os.fsync(self._fh.fileno())

    def write(self, observed_at: datetime, line: bytes) -> None:
        dt = observed_at.astimezone(UTC)
        key = (dt.strftime("%Y-%m-%d"), f"{dt:%H}")
        if key != self._key:
            self.close()
            self._open(dt)
        elif self._zw is None:  # 프레임을 닫은 뒤 다시 쓰기
            self._zw = zstd.ZstdCompressor(level=self.level).stream_writer(self._fh, closefd=False)
        self._zw.write(line)
        self.bytes_in += len(line)
        self.lines += 1
        if time.monotonic() - self._last_flush >= self.flush_interval_sec:
            self.flush()

    def flush(self) -> None:
        self._close_frame()
        self._last_flush = time.monotonic()

    def close(self) -> None:
        self._close_frame()
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        self._key = None


ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def scan_frames(data: bytes):
    """이어 붙은 zstd 프레임을 하나씩 푼다 (메모리는 프레임 1개 분량만).

    yield (kind, offset, payload)
      kind = "frame"   : 정상 프레임, payload = 풀린 바이트
             "skip"    : 깨진 구간을 건너뜀, payload = 건너뛴 바이트 수
             "partial" : 파일 끝의 덜 끝난 프레임, payload = 그 프레임에서 풀린 바이트
    깨진 프레임을 만나면 다음 프레임 시작 표시(magic)를 찾아 다시 읽는다.
    (강제 종료로 덜 쓰인 프레임 뒤에 재시작 후 새 프레임이 이어 붙은 경우를 살린다)
    """
    dctx = zstd.ZstdDecompressor()
    pos = 0
    n = len(data)
    while pos < n:
        d = dctx.decompressobj()
        chunk = data[pos:]
        try:
            out = d.decompress(chunk)
            ok = d.eof
        except zstd.ZstdError:
            out, ok = b"", False
        if ok:
            used = len(chunk) - len(d.unused_data)
            yield "frame", pos, out
            pos += used
            continue
        nxt = data.find(ZSTD_MAGIC, pos + 1)
        if nxt == -1:
            yield "partial", pos, out
            return
        yield "skip", pos, nxt - pos
        pos = nxt


def last_good_offset(data: bytes) -> int:
    """마지막 정상 프레임이 끝나는 위치 (쓰기 전 꼬리 정리용)."""
    end = 0
    for kind, off, payload in scan_frames(data):
        if kind == "frame":
            end = off + _frame_len(data, off)
    return end


def _frame_len(data: bytes, off: int) -> int:
    d = zstd.ZstdDecompressor().decompressobj()
    chunk = data[off:]
    d.decompress(chunk)
    return len(chunk) - len(d.unused_data)


def _walk(path: Path):
    """(줄 목록 생성기, 손상 정보 dict). 손상 정보는 생성기를 다 돈 뒤 채워진다."""
    data = Path(path).read_bytes()
    info = {"skipped_bytes": 0, "skips": [], "partial_tail": False, "incomplete_last_line": False,
            "lines_before_first_damage": None}

    def gen():
        carry = b""
        count = 0
        for kind, off, payload in scan_frames(data):
            if kind == "skip":
                info["skipped_bytes"] += payload
                info["skips"].append({"offset": off, "bytes": payload, "after_line": count})
                if info["lines_before_first_damage"] is None:
                    info["lines_before_first_damage"] = count
                if carry:  # 깨진 구간 앞의 미완성 줄은 버린다
                    carry = b""
                continue
            buf = carry + payload
            parts = buf.split(b"\n")
            carry = parts.pop()
            for ln in parts:
                if ln:
                    count += 1
                    yield ln
            if kind == "partial":
                info["partial_tail"] = True
                if info["lines_before_first_damage"] is None:
                    info["lines_before_first_damage"] = count
        if carry:
            info["incomplete_last_line"] = True

    return gen(), info


def iter_text_lines(path: Path) -> Iterator[str]:
    g, _ = _walk(path)
    for ln in g:
        yield ln.decode()


def iter_lines(path: Path) -> Iterator[dict]:
    """원본 파일을 한 줄씩 dict로. 손상된 줄·구간은 건너뛴다 (check_file로 확인)."""
    for text in iter_text_lines(path):
        try:
            yield json.loads(text)
        except json.JSONDecodeError:
            continue


def check_file(path: Path) -> dict:
    """줄 수, 시간 범위, 손상 위치.

    damage:
      none        손상 없음
      tail        파일 끝만 덜 쓰임 (강제 종료 순간 — 정상 범위일 수 있음, 공백 기록과 대조)
      middle      파일 중간에 깨진 구간 (강제 종료 후 같은 파일에 이어 쓴 경우 포함) — 건너뛰고 뒤를 읽음
      bad_json    풀리기는 했는데 JSON이 아닌 줄
    """
    g, info = _walk(path)
    n = bad = 0
    first = last = None
    last_before_damage = None
    bad_at = []
    for ln in g:
        try:
            ts = json.loads(ln).get("observed_at")
        except json.JSONDecodeError:
            bad += 1
            bad_at.append(n)
            continue
        n += 1
        if first is None:
            first = ts
        last = ts
        if info["lines_before_first_damage"] is None:
            last_before_damage = ts
    truncated = info["partial_tail"] or info["incomplete_last_line"]
    kinds = []
    if info["skips"]:
        kinds.append("middle")
    if truncated:
        kinds.append("tail")
    if bad:
        kinds.append("bad_json")
    return {
        "lines": n, "bad_json": bad, "bad_json_at": bad_at[:20], "truncated": truncated,
        "first": first, "last": last,
        "damage": kinds or ["none"],
        "skipped_bytes": info["skipped_bytes"], "skips": info["skips"][:20],
        "last_ok_before_damage": last_before_damage,
    }


def append_jsonl(path: Path, obj: dict) -> None:
    """작은 메타 파일(_gaps.jsonl, _clock.jsonl) 한 줄 추가 + fsync."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def write_json_atomic(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
