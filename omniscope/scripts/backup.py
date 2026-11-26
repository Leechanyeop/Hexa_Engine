#!/usr/bin/env python3
"""OMNISCOPE 원본 백업 (설계안 O-8). 서버 호스트에서 실행 — 표준 라이브러리만 사용.

python3 scripts/backup.py                    # 하루 1회 (daily.sh가 부름)
python3 scripts/backup.py --restore-test 5   # 백업 파일 5개를 무작위로 꺼내 체크섬 확인 (월 1회)

규칙
- 대상: 실시간 원본 (data/raw/<observer>/<날짜>/<HH>.jsonl.zst) — **호가 요약 포함**
- 제외: 백필 (data/raw/backfill/ — 다시 받을 수 있음)
- 닫힌 시간 파일만: 그 시간이 끝나고 15분 지난 파일 (쓰는 중인 파일·재시작 꼬리 정리 대상 제외)
- **잘라 낸 꼬리 `<HH>.jsonl.zst.tail-<UTC>.bin`도 포함** (강제 종료 흔적이지만 원본 바이트, 설계안 §10-1-4).
  만들어진 뒤 바뀌지 않으므로 바로 대상
- **지우지 않는다**: 원본에서 사라져도 백업은 그대로 (`--delete` 같은 동작 없음)
- 이미 백업된 파일과 내용이 다르면 덮어쓰지 않고 `.conflict-<시각>`으로 따로 두고 경보
- 복사 후 sha256 비교, 목록 `_manifest.jsonl`에 기록
- 메타 파일(_gaps·_clock·_repairs·_alerts)은 날짜별 사본 `_meta/<날짜>/`
- 백업 디스크 80% 이상이면 경보 (data/raw/_alerts.jsonl)
한계: 같은 서버 안 백업이라 디스크 1장 고장만 막는다. 서버 밖 사본은 다음 단계.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

UTC = timezone.utc
HOUR_RE = re.compile(r"^(\d{2})\.jsonl\.zst$")
TAIL_RE = re.compile(r"^\d{2}\.jsonl\.zst\.tail-\d{8}T\d{6}Z\.bin$")
META = ("_gaps.jsonl", "_clock.jsonl", "_repairs.jsonl", "_alerts.jsonl")


def now():
    return datetime.now(UTC)


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def alert(raw: Path, severity: str, typ: str, **kw):
    with open(raw / "_alerts.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": now().isoformat(), "component": "backup", "type": typ, "severity": severity, **kw},
                           ensure_ascii=False) + "\n")


def closed_files(raw: Path, settle_min: int):
    limit = now() - timedelta(minutes=settle_min)
    for obs in sorted(p for p in raw.iterdir() if p.is_dir() and not p.name.startswith("_") and p.name != "backfill"):
        for day in sorted(p for p in obs.iterdir() if p.is_dir()):
            for f in sorted(day.iterdir()):
                if TAIL_RE.match(f.name):
                    yield f
                    continue
                m = HOUR_RE.match(f.name)
                if not m:
                    continue
                try:
                    end = datetime.strptime(f"{day.name} {m.group(1)}", "%Y-%m-%d %H").replace(tzinfo=UTC) + timedelta(hours=1)
                except ValueError:
                    continue
                if end <= limit:
                    yield f


def backup(raw: Path, dst: Path, settle_min: int = 15) -> dict:
    dst.mkdir(parents=True, exist_ok=True)
    man = dst / "_manifest.jsonl"
    stat = {"copied": 0, "already": 0, "conflicts": 0, "bytes": 0, "errors": 0}
    for f in closed_files(raw, settle_min):
        rel = f.relative_to(raw)
        t = dst / rel
        try:
            if t.exists():
                if t.stat().st_size == f.stat().st_size and sha256(t) == sha256(f):
                    stat["already"] += 1
                    continue
                side = t.with_name(t.name + f".conflict-{now():%Y%m%dT%H%M%SZ}")
                shutil.copy2(f, side)
                stat["conflicts"] += 1
                alert(raw, "alert", "backup_conflict", file=str(rel), kept_as=side.name)
                continue
            t.parent.mkdir(parents=True, exist_ok=True)
            tmp = t.with_name("." + t.name + ".part")
            shutil.copy2(f, tmp)
            hs, hd = sha256(f), sha256(tmp)
            if hs != hd:
                stat["errors"] += 1
                alert(raw, "critical", "backup_checksum_mismatch", file=str(rel))
                continue
            os.replace(tmp, t)
            with open(man, "a", encoding="utf-8") as m:
                m.write(json.dumps({"file": str(rel), "bytes": t.stat().st_size, "sha256": hd,
                                    "at": now().isoformat()}) + "\n")
            stat["copied"] += 1
            stat["bytes"] += t.stat().st_size
        except OSError as e:
            stat["errors"] += 1
            alert(raw, "alert", "backup_error", file=str(rel), error=str(e)[:200])
    snap = dst / "_meta" / now().strftime("%Y-%m-%d")
    snap.mkdir(parents=True, exist_ok=True)
    for name in META:
        if (raw / name).exists():
            shutil.copy2(raw / name, snap / name)
    du = shutil.disk_usage(dst)
    pct = du.used / du.total * 100
    stat["backup_disk_used_pct"] = round(pct, 2)
    if pct >= 80:
        alert(raw, "alert", "backup_disk_high", path=str(dst), used_pct=round(pct, 2),
              note="70%에서 호가 요약 제외 여부를 다시 정하기로 함 (설계안 O-8)")
    elif pct >= 70:
        alert(raw, "notice", "backup_disk_70", path=str(dst), used_pct=round(pct, 2))
    with open(dst / "_backup_log.jsonl", "a", encoding="utf-8") as lg:
        lg.write(json.dumps({"at": now().isoformat(), **stat}) + "\n")
    return stat


def restore_test(raw: Path, dst: Path, n: int) -> dict:
    lines = [json.loads(x) for x in (dst / "_manifest.jsonl").read_text().splitlines() if x.strip()]
    pick = random.sample(lines, min(n, len(lines)))
    out = {"tested": 0, "ok": 0, "bad": []}
    tmpd = dst / "_restore_test"
    tmpd.mkdir(exist_ok=True)
    for rec in pick:
        out["tested"] += 1
        src = dst / rec["file"]
        t = tmpd / Path(rec["file"]).name
        shutil.copy2(src, t)                       # 백업에서 꺼내기
        ok = sha256(t) == rec["sha256"]
        orig = raw / rec["file"]
        if orig.exists():
            ok = ok and sha256(orig) == rec["sha256"]
        if shutil.which("zstd"):
            ok = ok and os.system(f"zstd -tq '{t}'") == 0
        t.unlink()
        if ok:
            out["ok"] += 1
        else:
            out["bad"].append(rec["file"])
    if out["bad"]:
        alert(raw, "critical", "backup_restore_test_failed", files=out["bad"])
    with open(dst / "_backup_log.jsonl", "a", encoding="utf-8") as lg:
        lg.write(json.dumps({"at": now().isoformat(), "restore_test": out}) + "\n")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", default=os.environ.get("OMNI_RAW", str(Path(__file__).resolve().parents[1] / "data" / "raw")))
    ap.add_argument("--dst", default=os.environ.get("OMNI_BACKUP", "/srv/hexad-backup/omniscope/raw"))
    ap.add_argument("--settle-min", type=int, default=15)
    ap.add_argument("--restore-test", type=int, default=0)
    a = ap.parse_args(argv)
    raw, dst = Path(a.raw).resolve(), Path(a.dst)
    if not dst.parent.exists():
        print(f"[중단] 백업 위치 {dst.parent} 가 없습니다 (SSD 백업 공간을 먼저 만들어 주세요 — 절차서 §백업)", file=sys.stderr)
        return 2
    if raw.stat().st_dev == dst.parent.stat().st_dev:
        print(f"[경고] 백업 위치가 원본과 같은 디스크입니다 ({dst}) — 디스크 고장을 막지 못함", file=sys.stderr)
    if a.restore_test:
        r = restore_test(raw, dst, a.restore_test)
    else:
        r = backup(raw, dst, a.settle_min)
    print(json.dumps(r, ensure_ascii=False))
    return 0 if not r.get("errors") and not r.get("bad") else 1


if __name__ == "__main__":
    raise SystemExit(main())
