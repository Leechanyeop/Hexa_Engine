#!/usr/bin/env python3
"""디스크 사용률 보고 (설계안 O-9) — 서버 호스트에서 실행, 표준 라이브러리만.

데이터 디스크(/srv/hexad-data), 시스템 디스크(/), 백업 디스크(/srv/hexad-backup) 사용률을 보고,
80% 이상이면 data/raw/_alerts.jsonl에 경보. 시스템 디스크 경보에는 큰 폴더 상위 5개를 함께 적는다.
지우는 동작은 없다 (삭제는 사람만).
"""
from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

RAW = Path(__file__).resolve().parents[1] / "data" / "raw"
DISKS = {"data": "/srv/hexad-data", "system_root": "/", "backup": "/srv/hexad-backup"}


def top_dirs(path: str, n: int = 5) -> list[str]:
    try:
        out = subprocess.run(["du", "-x", "-h", "--max-depth=2", path], capture_output=True, text=True, timeout=300).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    rows = [ln.split("\t") for ln in out.splitlines() if "\t" in ln]
    units = {"K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12}

    def size(s):
        try:
            return float(s[:-1]) * units.get(s[-1], 1) if s[-1].isalpha() else float(s)
        except ValueError:
            return 0

    rows = [r for r in rows if r[1] != path]
    rows.sort(key=lambda r: size(r[0]), reverse=True)
    return [f"{s}\t{p}" for s, p in rows[:n]]


def main() -> int:
    rep = {"at": datetime.now(timezone.utc).isoformat(), "disks": {}}
    for name, p in DISKS.items():
        if not Path(p).exists() or (name != "system_root" and not Path(p).is_mount()):
            rep["disks"][name] = {"path": p, "mounted": False}
            continue
        du = shutil.disk_usage(p)
        pct = round(du.used / du.total * 100, 2)
        rep["disks"][name] = {"path": p, "used_pct": pct, "free_gb": round(du.free / 1e9, 1)}
        if pct >= 80:
            extra = {"top_dirs": top_dirs(p)} if name == "system_root" else {}
            with open(RAW / "_alerts.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({"at": rep["at"], "component": "disk_report", "type": f"{name}_disk_high",
                                    "severity": "alert", "path": p, "used_pct": pct, **extra},
                                   ensure_ascii=False) + "\n")
            rep["disks"][name].update(extra)
    print(json.dumps(rep, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
