"""원본 파일 점검: 줄 수·시간 범위·손상 위치·디스크 사용량·공백 비율(원인별)·하트비트 상태.

python -m omniscope.tools.raw_stats [--data-root data/raw] [--hours 24] [--quick] [--json]

0단계 완료 기준 확인용: 스트림별 공백(거래소 정비 제외) 1% 미만이면 PASS.

손상 판정:
  - 파일 끝만 덜 쓰임 + 그 시각에 재시작 공백 기록 있음 → "재시작 경계" (정상 범위, 경보 아님)
  - 그 밖의 손상(파일 중간 깨짐, 공백 기록과 안 겹치는 끝 손상, JSON 아닌 줄) → 경보
공백 원인(cause): collector / planned / network / exchange_maintenance / disk_guard / unknown
  - exchange_maintenance는 config/maintenance_windows.yaml 시간표와 겹치는 공백에 붙인다 (사후 분류)
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ..raw_collector.rawfile import check_file, iter_lines
from ..raw_collector.state import cause_for

BOUNDARY_SEC = 120  # 손상 지점과 재시작 공백 시작이 이 안에 있으면 "재시작 경계"


def parse(s):
    return datetime.fromisoformat(s).astimezone(UTC) if s else None


def file_hour(p: Path) -> datetime | None:
    try:
        return datetime.strptime(f"{p.parent.name} {p.name[:2]}", "%Y-%m-%d %H").replace(tzinfo=UTC)
    except ValueError:
        return None


def merge(intervals):
    out = []
    for s, e in sorted(intervals):
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


def load_maintenance(path: Path) -> list[tuple[datetime, datetime, str]]:
    try:
        import yaml

        doc = yaml.safe_load(path.read_text()) or {}
    except (FileNotFoundError, OSError):
        return []
    out = []
    for w in doc.get("windows", []) or []:
        try:
            out.append((parse(str(w["start"])), parse(str(w["end"])), str(w.get("exchange", ""))))
        except (KeyError, ValueError, TypeError):
            continue
    return out


def load_gaps(root: Path, maint) -> list[dict]:
    gp = root / "_gaps.jsonl"
    out = []
    if not gp.exists():
        return out
    for line in gp.read_text().splitlines():
        try:
            g = json.loads(line)
        except json.JSONDecodeError:
            continue
        s, e = parse(g.get("gap_start")), parse(g.get("gap_end"))
        if s is None:
            continue
        cause = g.get("cause") or cause_for(g.get("reason", ""))
        if e is not None and cause not in ("planned", "disk_guard"):
            for ms, me, _ in maint:
                if ms and me and s < me and e > ms:
                    cause = "exchange_maintenance"
                    break
        out.append({**g, "_s": s, "_e": e, "_cause": cause})
    return out


def classify_damage(st: dict, gaps: list[dict]) -> str:
    kinds = st["damage"]
    if kinds == ["none"]:
        return "none"
    if kinds == ["tail"]:
        t = parse(st.get("last_ok_before_damage") or st.get("last"))
        if t:
            for g in gaps:
                if g["stream"] == "collector" and abs((g["_s"] - t).total_seconds()) <= BOUNDARY_SEC:
                    return "restart_boundary"
        return "tail_alert"
    if "middle" in kinds:
        t = parse(st.get("last_ok_before_damage"))
        near = t and any(g["stream"] == "collector" and abs((g["_s"] - t).total_seconds()) <= BOUNDARY_SEC
                         for g in gaps)
        # 0단계 이전 버전(이어 쓰기 전 꼬리 정리 없음)이 강제 종료 뒤 같은 파일에 이어 쓴 흔적이면 경계로 본다
        return "restart_boundary_appended" if near else "middle_alert"
    return "bad_json_alert"


def stats(root: Path, hours: float | None, quick: bool, maint_path: Path | None = None) -> dict:
    now = datetime.now(UTC)
    since = now - timedelta(hours=hours) if hours else None
    maint = load_maintenance(maint_path) if maint_path else []
    gaps = load_gaps(root, maint)
    res: dict = {"data_root": str(root), "generated_at": now.isoformat(), "window_hours": hours, "observers": {}}

    # ---- 실시간 원본 ----
    first_seen = last_seen = None
    damaged = []
    for obs_dir in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("_") and p.name != "backfill"):
        files = sorted(obs_dir.rglob("*.jsonl.zst"))
        per_day = defaultdict(lambda: {"files": 0, "lines": 0, "bytes": 0, "damaged_files": 0})
        chans: Counter = Counter()
        trades = 0
        total_bytes = 0
        counted = set()
        for f in files:
            h = file_hour(f)
            if since and h and h + timedelta(hours=1) < since:
                continue
            counted.add((f.parent.name, f.name))
            st = check_file(f)
            size = f.stat().st_size
            total_bytes += size
            d = per_day[f.parent.name]
            d["files"] += 1
            d["lines"] += st["lines"]
            d["bytes"] += size
            cls = classify_damage(st, gaps)
            if cls != "none":
                d["damaged_files"] += 1
                damaged.append({"file": str(f.relative_to(root)), "class": cls, "damage": st["damage"],
                                "skipped_bytes": st["skipped_bytes"], "bad_json": st["bad_json"],
                                "last_ok_before_damage": st["last_ok_before_damage"]})
            for k in ("first", "last"):
                t = parse(st[k])
                if t:
                    first_seen = t if first_seen is None or t < first_seen else first_seen
                    last_seen = t if last_seen is None or t > last_seen else last_seen
            if not quick:
                for ln in iter_lines(f):
                    r = ln.get("raw") or {}
                    k = r.get("channel") or (f"poll:{r['poll']}" if "poll" in r else "other")
                    chans[k] += 1
                    if k == "trades":
                        trades += len(r.get("data") or [])
        n_hours = max(len(counted), 1)
        res["observers"][obs_dir.name] = {
            "days": dict(per_day),
            "total_bytes": total_bytes,
            "total_mb": round(total_bytes / 1e6, 2),
            "mb_per_day_est": round(total_bytes / 1e6 / n_hours * 24, 1),
            "gb_90d_est": round(total_bytes / 1e9 / n_hours * 24 * 90, 2),
            "messages": dict(chans) if not quick else "skipped (--quick)",
            "trades": trades if not quick else None,
        }
    res["damaged_files"] = damaged
    res["damage_alerts"] = [d for d in damaged if d["class"].endswith("_alert")]

    # ---- 공백 ----
    win_start = max(since, first_seen) if (since and first_seen) else (first_seen or since)
    win_end = last_seen or now
    window_sec = (win_end - win_start).total_seconds() if win_start else 0
    by_stream = defaultdict(list)
    for g in gaps:
        e = g["_e"] or win_end
        s = max(g["_s"], win_start) if win_start else g["_s"]
        e = min(e, win_end)
        if e > s:
            by_stream[g["stream"]].append((s, e, g["_cause"]))
    collector = by_stream.pop("collector", [])
    streams = set(by_stream)
    hb = {}
    try:
        hb = json.loads((root / "_heartbeat.json").read_text())
        streams |= set(hb.get("streams", {}))
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    gap_rep = {}
    for stname in sorted(streams or {"all"}):
        items = by_stream.get(stname, []) + collector
        counted_iv = merge([(s, e) for s, e, c in items if c != "exchange_maintenance"])
        maint_iv = merge([(s, e) for s, e, c in items if c == "exchange_maintenance"])
        sec = sum((e - s).total_seconds() for s, e in counted_iv)
        msec = sum((e - s).total_seconds() for s, e in maint_iv)
        by_cause = Counter()
        for s, e, c in items:
            by_cause[c] += (e - s).total_seconds()
        pct = (sec / window_sec * 100) if window_sec else None
        gap_rep[stname] = {
            "gap_sec": round(sec, 1),
            "gap_pct": round(pct, 4) if pct is not None else None,
            "pass_lt_1pct": (pct is not None and pct < 1.0),
            "gaps": len(counted_iv),
            "maintenance_sec_excluded": round(msec, 1),
            "by_cause_sec": {k: round(v, 1) for k, v in sorted(by_cause.items())},
        }
    res["window"] = {"start": win_start.isoformat() if win_start else None, "end": win_end.isoformat(),
                     "hours": round(window_sec / 3600, 2)}
    res["collector_restart_gaps"] = Counter(c for _, _, c in collector)
    res["gaps"] = gap_rep
    try:
        res["repairs"] = sum(1 for _ in (root / "_repairs.jsonl").open())
    except FileNotFoundError:
        res["repairs"] = 0
    try:
        res["alerts_file_lines"] = sum(1 for _ in (root / "_alerts.jsonl").open())
    except FileNotFoundError:
        res["alerts_file_lines"] = 0

    # ---- 하트비트 ----
    if hb:
        upd = parse(hb.get("updated_at"))
        res["heartbeat"] = {
            "updated_age_sec": round((now - upd).total_seconds(), 1) if upd else None,
            "clean_stop": hb.get("clean_stop"),
            "streams": {k: {"last_msg_age_sec": round((now - parse(v["last_msg"])).total_seconds(), 1) if v.get("last_msg") else None,
                            "connected": v.get("connected")} for k, v in hb.get("streams", {}).items()},
            "counters": hb.get("counters"),
            "trade_lag_ms": hb.get("trade_lag_ms"),
            "clock": hb.get("clock"),
            "disk": hb.get("disk"),
            "disk_guard": hb.get("disk_guard"),
        }

    # ---- 백필 ----
    bf = root / "backfill"
    if bf.exists():
        out = {}
        for src in sorted(p for p in bf.iterdir() if p.is_dir() and not p.name.startswith("_")):
            fs = sorted(src.glob("*.jsonl.zst"))
            lines = sum(check_file(f)["lines"] for f in fs)
            out[src.name] = {"files": len(fs), "responses": lines, "mb": round(sum(f.stat().st_size for f in fs) / 1e6, 2)}
        fails = {p.stem: sum(1 for _ in p.open()) for p in (bf / "_state").glob("*_failures.jsonl")} if (bf / "_state").exists() else {}
        reps = sorted((bf / "_reports").glob("*.json")) if (bf / "_reports").exists() else []
        res["backfill"] = {"sources": out, "failures": fails, "latest_reports": [str(r) for r in reps[-5:]]}
    return res


CAUSE_KO = {"collector": "수집기", "planned": "계획 정지", "network": "네트워크", "exchange_maintenance": "거래소 정비",
            "disk_guard": "디스크 보호", "unknown": "모름"}
CLASS_KO = {"restart_boundary": "재시작 경계(정상 범위)", "restart_boundary_appended": "재시작 경계·이어 쓰기(읽기 복구됨)",
            "tail_alert": "⚠ 끝 손상(공백 기록 없음)", "middle_alert": "⚠ 중간 손상", "bad_json_alert": "⚠ JSON 아닌 줄"}


def print_human(r: dict) -> None:
    print(f"== OMNISCOPE 원본 점검  {r['generated_at']}  (root {r['data_root']})")
    w = r["window"]
    rg = ", ".join(f"{CAUSE_KO.get(k, k)} {v}회" for k, v in r["collector_restart_gaps"].items()) or "없음"
    print(f"구간: {w['start']} ~ {w['end']}  ({w['hours']}시간), 수집기 재시작: {rg}")
    for name, o in r["observers"].items():
        print(f"\n[{name}] {o['total_mb']} MB  → 하루 약 {o['mb_per_day_est']} MB, 90일 약 {o['gb_90d_est']} GB")
        for d, v in sorted(o["days"].items()):
            bad = f"  손상 {v['damaged_files']}" if v["damaged_files"] else ""
            print(f"  {d}: 파일 {v['files']}  줄 {v['lines']:,}  {v['bytes'] / 1e6:.1f} MB{bad}")
        if isinstance(o["messages"], dict):
            print("  메시지:", ", ".join(f"{k} {v:,}" for k, v in sorted(o["messages"].items())), f"| 체결 {o['trades']:,}건")
    if r["damaged_files"]:
        print("\n손상 파일")
        for d in r["damaged_files"]:
            print(f"  {CLASS_KO.get(d['class'], d['class'])}: {d['file']}  (건너뛴 {d['skipped_bytes']} B, JSON 아닌 줄 {d['bad_json']})")
    print(f"꼬리 정리 기록(_repairs.jsonl): {r['repairs']}건 | 경보 기록(_alerts.jsonl): {r['alerts_file_lines']}줄")
    print("\n공백 (기준: 거래소 정비 제외 1% 미만)")
    for s, g in r["gaps"].items():
        mark = "PASS" if g["pass_lt_1pct"] else "FAIL"
        causes = ", ".join(f"{CAUSE_KO.get(k, k)} {v}초" for k, v in g["by_cause_sec"].items()) or "-"
        print(f"  {s:28s} {g['gap_sec']:>9.1f}초  {g['gap_pct']}%  ({g['gaps']}건)  {mark}   원인: {causes}")
    hb = r.get("heartbeat")
    if hb:
        print(f"\n하트비트: {hb['updated_age_sec']}초 전 갱신, clean_stop={hb['clean_stop']}")
        for s, v in hb["streams"].items():
            print(f"  {s:28s} 마지막 수신 {v['last_msg_age_sec']}초 전  connected={v['connected']}")
        print("  시계:", hb.get("clock"))
        print("  체결 지연(ms):", hb.get("trade_lag_ms"))
        print("  디스크:", hb.get("disk"), "| 디스크 보호:", hb.get("disk_guard"))
    if "backfill" in r:
        print("\n백필:", json.dumps(r["backfill"], ensure_ascii=False))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="omniscope.tools.raw_stats")
    ap.add_argument("--data-root", default="data/raw")
    ap.add_argument("--hours", type=float, default=None, help="최근 N시간만 (기본 전체)")
    ap.add_argument("--quick", action="store_true", help="메시지 종류별 집계 생략")
    ap.add_argument("--maintenance", default="config/maintenance_windows.yaml")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    r = stats(Path(args.data_root), args.hours, args.quick, Path(args.maintenance))
    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=1, default=str))
    else:
        print_human(r)
    return 1 if r["damage_alerts"] else 0


if __name__ == "__main__":
    sys.exit(main())
