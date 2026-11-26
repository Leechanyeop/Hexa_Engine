"""공백 기록, 하트비트, 시계 점검."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from .rawfile import append_jsonl, iso, utc_now, write_json_atomic


CAUSES = ("collector", "planned", "network", "exchange_maintenance", "disk_guard", "unknown")


def cause_for(reason: str) -> str:
    """공백 reason → 원인 분류. exchange_maintenance는 기록 시점에 알 수 없으므로
    raw_stats가 정비 시간표(config/maintenance_windows.yaml)와 겹치는 공백에 사후로 붙인다."""
    r = (reason or "").lower()
    if r.startswith("disk_guard"):
        return "disk_guard"
    if r == "restart_after_clean_stop" or r.startswith("planned"):
        return "planned"
    if r == "restart_after_crash":
        return "collector"
    if r.startswith("no_data"):
        return "unknown"  # 연결은 살아 있는데 데이터가 안 옴 — 거래소 쪽일 수도
    if r == "poll_failed" or any(k in r for k in ("connectionclosed", "oserror", "timeout", "invalidstatus",
                                                     "clientconnector", "serverdisconnected", "http ")):
        return "network"
    return "unknown"


class GapLog:
    """data/raw/_gaps.jsonl — {stream, gap_start, gap_end, reason, ...}.

    스트림이 끊기면 open(), 데이터가 다시 들어오면 close(). 끊긴 채 종료되면
    종료 시 gap_end=null 로 남기고, 다음 기동의 restart 공백이 이어서 덮는다.
    """

    def __init__(self, root: Path):
        self.path = Path(root) / "_gaps.jsonl"
        self._open: dict[str, dict] = {}

    def open(self, stream: str, start: datetime, reason: str, cause: str | None = None, **extra) -> None:
        if stream not in self._open:
            self._open[stream] = {"stream": stream, "gap_start": iso(start), "reason": reason,
                                  "cause": cause or cause_for(reason), **extra}

    def close(self, stream: str, end: datetime) -> dict | None:
        rec = self._open.pop(stream, None)
        if rec is None:
            return None
        rec["gap_end"] = iso(end)
        append_jsonl(self.path, rec)
        return rec

    def is_open(self, stream: str) -> bool:
        return stream in self._open

    def record(self, stream: str, start: datetime, end: datetime, reason: str, cause: str | None = None,
               **extra) -> dict:
        rec = {"stream": stream, "gap_start": iso(start), "gap_end": iso(end), "reason": reason,
               "cause": cause or cause_for(reason), **extra}
        append_jsonl(self.path, rec)
        return rec

    def flush_open_on_stop(self) -> None:
        for rec in list(self._open.values()):
            rec["gap_end"] = None
            rec["note"] = "open at shutdown; covered by next restart gap"
            append_jsonl(self.path, rec)
        self._open.clear()


class Heartbeat:
    """data/raw/_heartbeat.json — 스트림별 마지막 수신 시각 (정식 Manager 전까지 외부 감시용)."""

    def __init__(self, root: Path):
        self.path = Path(root) / "_heartbeat.json"
        self.started_at = utc_now()
        self.streams: dict[str, dict] = {}
        self.counters: dict[str, int] = {}
        self.extra: dict = {}

    def load_previous(self) -> dict | None:
        try:
            return json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    def touch(self, stream: str, when: datetime, **fields) -> None:
        s = self.streams.setdefault(stream, {})
        s["last_msg"] = iso(when)
        s.update(fields)

    def set(self, stream: str, **fields) -> None:
        self.streams.setdefault(stream, {}).update(fields)

    def count(self, key: str, n: int = 1) -> None:
        self.counters[key] = self.counters.get(key, 0) + n

    def write(self, clean_stop: bool = False) -> None:
        write_json_atomic(
            self.path,
            {
                "updated_at": iso(utc_now()),
                "started_at": iso(self.started_at),
                "clean_stop": clean_stop,
                "streams": self.streams,
                "counters": self.counters,
                **self.extra,
            },
        )


def restart_gap(prev: dict | None, now: datetime) -> tuple[datetime, str] | None:
    """이전 하트비트에서 마지막 수신 시각을 찾아 (gap_start, reason)."""
    if not prev:
        return None
    lasts = [v.get("last_msg") for v in prev.get("streams", {}).values() if v.get("last_msg")]
    start_s = max(lasts) if lasts else prev.get("updated_at")
    if not start_s:
        return None
    start = datetime.fromisoformat(start_s)
    if start >= now:
        return None
    return start, ("restart_after_clean_stop" if prev.get("clean_stop") else "restart_after_crash")


_OFFSET_RE = re.compile(r"^System time\s*:\s*([0-9.]+)\s+seconds\s+(fast|slow)", re.M)


def parse_chronyc(text: str) -> float | None:
    m = _OFFSET_RE.search(text)
    if not m:
        return None
    v = float(m.group(1))
    return v if m.group(2) == "fast" else -v


def clock_check(root: Path, warn_ms: float = 100.0) -> dict:
    """chronyc tracking 결과를 _clock.jsonl에 남긴다. 결과 dict 반환."""
    rec: dict = {"checked_at": iso(utc_now())}
    exe = shutil.which("chronyc")
    if not exe:
        rec.update(status="unavailable", note="chronyc not found")
    else:
        try:
            out = subprocess.run([exe, "-n", "tracking"], capture_output=True, text=True, timeout=5)
            off = parse_chronyc(out.stdout)
            if off is None:
                rec.update(status="unavailable", note=(out.stderr or out.stdout).strip()[:300])
            else:
                rec.update(offset_ms=round(off * 1000, 3))
                rec["status"] = "warn" if abs(off * 1000) > warn_ms else "ok"
                m = re.search(r"^Leap status\s*:\s*(.+)$", out.stdout, re.M)
                if m:
                    rec["leap_status"] = m.group(1).strip()
        except (OSError, subprocess.TimeoutExpired) as e:
            rec.update(status="unavailable", note=str(e)[:300])
    append_jsonl(Path(root) / "_clock.jsonl", rec)
    return rec


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s).astimezone(UTC)
