"""디스크 보호 (설계안 O-9). 되돌릴 수 없는 원본은 자동으로 지우지 않는다.

데이터 디스크(원본 저장 위치) 사용률:
  ≥ alert_pct (80%)  → ALERT 기록
  ≥ book_pct  (90%)  → 새 호가 요약만 저장 중지 (체결·자산 상태·metrics는 계속), CRITICAL, 공백 cause=disk_guard
  ≥ halt_pct  (95%)  → 원본 저장 전체 중지 (파일을 깨끗이 닫음), CRITICAL, 공백 cause=disk_guard
자동 재개 (설계안 §10-1-1, 2026-11-09):
  - 사용률이 (기준 − resume_margin, 기본 2%p) 아래로 **resume_hold_sec(기본 600초 = 10분) 연속** 유지되면 한 단계 내려감
    (경계에서 켜졌다 꺼졌다 반복 방지). 중간에 한 번이라도 다시 올라가면 시간을 처음부터 다시 잰다.
  - **24시간 안에 같은 정지 단계(book_paused / halted)에 3번째로 들어가면 자동 재개 중단** →
    `run/OMNI_DISK_HOLD` 파일을 만들고 CRITICAL 기록. 이 파일이 있는 동안은 정지 단계에서 내려오지 않는다.
    사람이 공간을 확인하고 이 파일을 지우면 재개(그때도 기준 − 2%p 아래여야 함, 10분 대기 없음).
    사람이 지우면 그 단계의 24시간 정지 횟수도 비운다. 사람이 미리 파일을 만들어 두어도 같은 효과(재개 막기).
  - 정지·재개·중단은 모두 _alerts.jsonl에 남고, 공백 원인은 cause=disk_guard.
  - 정지 횟수는 data/raw/_state/disk_guard.json에 남겨 재시작해도 이어 센다.
감시만 하는 디스크(시스템 `/` 등): ≥ alert_pct → ALERT (동작 변화 없음).
기록: data/raw/_alerts.jsonl (Telegram 알림이 생기면 그쪽으로 이어 보냄)
"""
from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from .rawfile import append_jsonl, iso, utc_now, write_json_atomic

LEVELS = ("ok", "alert", "book_paused", "halted")


@dataclass
class GuardConfig:
    enabled: bool = True
    interval_sec: int = 60
    alert_pct: float = 80.0
    book_pct: float = 90.0
    halt_pct: float = 95.0
    resume_margin: float = 2.0
    resume_hold_sec: int = 600          # 기준 − margin 아래로 이만큼 연속 유지돼야 재개
    max_stops_24h: int = 3              # 같은 정지 단계에 이 횟수째 들어가면 자동 재개 중단
    hold_file: str | None = None        # 기본: {data_root}/../run/OMNI_DISK_HOLD  (서버에서 omniscope/data/run/)
    watch_paths: dict[str, str] = field(default_factory=lambda: {"system_root": "/app/config"})

    @classmethod
    def from_dict(cls, d: dict | None) -> "GuardConfig":
        d = d or {}
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


def used_pct(path: Path) -> float:
    du = shutil.disk_usage(path)
    return du.used / du.total * 100


STOP_LEVELS = ("book_paused", "halted")
THRESH = {"halted": "halt_pct", "book_paused": "book_pct", "alert": "alert_pct"}


class DiskGuard:
    def __init__(self, data_root: Path, cfg: GuardConfig, usage_fn=used_pct, now_fn=utc_now):
        self.root = Path(data_root)
        self.cfg = cfg
        self.usage = usage_fn
        self.now = now_fn
        self.level = "ok"
        self.watch_level: dict[str, str] = {}
        self.last: dict = {}
        self.below_since: datetime | None = None
        self.hold_path = Path(cfg.hold_file) if cfg.hold_file else self.root.parent / "run" / "OMNI_DISK_HOLD"
        self.state_path = self.root / "_state" / "disk_guard.json"
        self.stops: dict[str, list[str]] = {lv: [] for lv in STOP_LEVELS}
        self._hold_seen = False
        self._released = False
        self._load_state()

    # ---- 상태 파일 (정지 횟수) ----
    def _load_state(self) -> None:
        try:
            d = json.loads(self.state_path.read_text())
            for lv in STOP_LEVELS:
                self.stops[lv] = list(d.get("stops", {}).get(lv, []))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            pass
        self._hold_seen = self.hold_path.exists()

    def _save_state(self) -> None:
        try:
            write_json_atomic(self.state_path, {"stops": self.stops, "updated_at": iso(self.now())})
        except OSError:
            pass

    def _recent_stops(self, lv: str, now: datetime) -> list[str]:
        lim = now - timedelta(hours=24)
        return [t for t in self.stops[lv] if datetime.fromisoformat(t) > lim]

    def held(self) -> bool:
        return self.hold_path.exists()

    def _thr(self, lv: str) -> float:
        return getattr(self.cfg, THRESH[lv])

    def _target_level(self, pct: float) -> str:
        c = self.cfg
        if pct >= c.halt_pct:
            return "halted"
        if pct >= c.book_pct:
            return "book_paused"
        if pct >= c.alert_pct:
            return "alert"
        return "ok"

    def _next_level(self, pct: float, now: datetime) -> str:
        """올라갈 때는 바로. 내려갈 때는 (기준 − margin) 아래로 resume_hold_sec 연속 유지 후 한 단계씩.
        정지 단계에서 내려오는 것은 HOLD 파일이 없을 때만."""
        target = self._target_level(pct)
        cur = LEVELS.index(self.level)
        if LEVELS.index(target) >= cur:
            self.below_since = None
            return target
        if self.level == "ok" or pct >= self._thr(self.level) - self.cfg.resume_margin:
            self.below_since = None
            return self.level
        if self.level in STOP_LEVELS and self.held():
            self.below_since = None
            return self.level
        if self._released:
            # 사람이 hold 파일을 지움 → 공간 기준만 맞으면 10분 대기 없이 내려감
            self._released = False
            self.below_since = None
            lvl = self.level
            while lvl != "ok" and pct < self._thr(lvl) - self.cfg.resume_margin:
                lvl = LEVELS[LEVELS.index(lvl) - 1]
            return lvl
        if self.below_since is None:
            self.below_since = now
        if (now - self.below_since).total_seconds() < self.cfg.resume_hold_sec:
            return self.level
        self.below_since = None
        return LEVELS[cur - 1]

    def alert(self, severity: str, typ: str, **fields) -> None:
        append_jsonl(self.root / "_alerts.jsonl",
                     {"at": iso(self.now()), "component": "disk_guard", "type": typ, "severity": severity, **fields})

    def _on_enter_stop(self, lv: str, now: datetime) -> None:
        recent = self._recent_stops(lv, now) + [iso(now)]
        self.stops[lv] = recent
        self._save_state()
        if len(recent) >= self.cfg.max_stops_24h and not self.held():
            try:
                self.hold_path.parent.mkdir(parents=True, exist_ok=True)
                self.hold_path.write_text(
                    f"{iso(now)} 디스크 보호: 24시간 안에 '{lv}' 정지 {len(recent)}번째 → 자동 재개 중단.\n"
                    "공간을 확인한 뒤 이 파일을 지우면 다시 저장합니다 (사람만).\n", encoding="utf-8")
            except OSError as e:
                self.alert("critical", "hold_file_write_failed", path=str(self.hold_path), error=str(e)[:200])
            self._hold_seen = True
            self.alert("critical", "auto_resume_disabled", level=lv, stops_24h=len(recent),
                       hold_file=str(self.hold_path), note="사람이 hold 파일을 지워야 재개")

    def _check_hold_release(self) -> None:
        now_held = self.held()
        if self._hold_seen and not now_held:
            for lv in STOP_LEVELS:
                self.stops[lv] = []
            self._save_state()
            self._released = True
            self.alert("info", "hold_released_by_human", hold_file=str(self.hold_path), level=self.level)
        elif not self._hold_seen and now_held:
            self.alert("alert", "hold_file_present", hold_file=str(self.hold_path), level=self.level)
        self._hold_seen = now_held

    def check(self) -> tuple[str, str]:
        """(이전 단계, 새 단계)를 돌려준다."""
        now = self.now()
        self._check_hold_release()
        pct = self.usage(self.root)
        prev = self.level
        new = self._next_level(pct, now)
        self.level = new
        self.last = {"data_used_pct": round(pct, 2), "level": new, "checked_at": iso(now), "hold": self.held()}
        if self.below_since is not None:
            self.last["resume_wait_sec"] = round((now - self.below_since).total_seconds())
        if new != prev:
            sev = {"ok": "info", "alert": "alert", "book_paused": "critical", "halted": "critical"}[new]
            self.alert(sev, f"data_disk_{new}", path=str(self.root), used_pct=round(pct, 2), previous=prev)
            # 정지 단계에 새로 들어감 (halted로 바로 뛰면 book_paused도 함께 센다)
            for lv in STOP_LEVELS:
                if LEVELS.index(new) >= LEVELS.index(lv) > LEVELS.index(prev):
                    self._on_enter_stop(lv, now)
        for name, p in self.cfg.watch_paths.items():
            try:
                wp = self.usage(Path(p))
            except OSError:
                continue
            wl = "alert" if wp >= self.cfg.alert_pct else "ok"
            if wl != self.watch_level.get(name, "ok"):
                self.alert("alert" if wl == "alert" else "info", f"{name}_disk_{wl}", path=p, used_pct=round(wp, 2),
                           note="어느 폴더가 큰지는 서버에서 python3 scripts/disk_report.py")
            self.watch_level[name] = wl
            self.last[f"{name}_used_pct"] = round(wp, 2)
        return prev, new

    def blocks(self, kind: str) -> bool:
        """kind: 'book' (호가 요약) | 'all' (모든 원본 저장)."""
        if kind == "book":
            return self.level in ("book_paused", "halted")
        return self.level == "halted"
