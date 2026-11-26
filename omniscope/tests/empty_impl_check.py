"""D-017 빈 구현 시험 (자체 점검용).

python tests/empty_impl_check.py [--jobs 4] [--only rawfile]

핵심 함수의 몸통을 "아무것도 안 하는 코드"(return None / 빈 생성기)로 바꾼 복사본을 만들어
테스트를 돌린다. **테스트가 실패해야 정상**(그 함수를 테스트가 실제로 검증한다는 뜻).
테스트가 그대로 통과하면 "살아남음" = 그 함수는 테스트로 지켜지지 않는다 → 보고.

최종 인수는 구현에 참여하지 않은 검증 세션이 다시 한다 (D-017).
"""
from __future__ import annotations

import argparse
import ast
import json
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

TARGETS = [
    ("omniscope/raw_collector/rawfile.py", "raw_line"),
    ("omniscope/raw_collector/rawfile.py", "HourlyZstdWriter.write"),
    ("omniscope/raw_collector/rawfile.py", "HourlyZstdWriter._close_frame"),
    ("omniscope/raw_collector/rawfile.py", "scan_frames"),
    ("omniscope/raw_collector/rawfile.py", "repair_tail"),
    ("omniscope/raw_collector/rawfile.py", "check_file"),
    ("omniscope/raw_collector/rawfile.py", "iter_lines"),
    ("omniscope/raw_collector/state.py", "GapLog.open"),
    ("omniscope/raw_collector/state.py", "GapLog.close"),
    ("omniscope/raw_collector/state.py", "restart_gap"),
    ("omniscope/raw_collector/state.py", "cause_for"),
    ("omniscope/raw_collector/state.py", "parse_chronyc"),
    ("omniscope/raw_collector/state.py", "Heartbeat.write"),
    ("omniscope/raw_collector/collector.py", "RawCollector._handle"),
    ("omniscope/raw_collector/collector.py", "RawCollector.flush_books"),
    ("omniscope/raw_collector/collector.py", "RawCollector._ws_loop"),
    ("omniscope/raw_collector/collector.py", "RawCollector.add_coins"),
    ("omniscope/raw_collector/collector.py", "RawCollector._coins_from_meta"),
    ("omniscope/raw_collector/collector.py", "RawCollector._asset_ctx_loop"),
    ("omniscope/raw_collector/collector.py", "RawCollector._apply_guard"),
    ("omniscope/raw_collector/collector.py", "RawCollector._shutdown"),
    ("omniscope/raw_collector/binance_metrics.py", "BinanceMetricsPoller.poll_once"),
    ("omniscope/raw_collector/binance_metrics.py", "next_poll_time"),
    ("omniscope/raw_collector/disk_guard.py", "DiskGuard.check"),
    ("omniscope/raw_collector/disk_guard.py", "DiskGuard.blocks"),
    ("omniscope/raw_collector/disk_guard.py", "DiskGuard._next_level"),
    ("omniscope/raw_collector/disk_guard.py", "DiskGuard._on_enter_stop"),
    ("omniscope/raw_collector/disk_guard.py", "DiskGuard._check_hold_release"),
    ("omniscope/raw_collector/disk_guard.py", "DiskGuard._load_state"),
    ("omniscope/features/hl_funding.py", "load_backfill"),
    ("omniscope/features/hl_funding.py", "load_live"),
    ("omniscope/features/hl_funding.py", "build_coin"),
    ("omniscope/features/hl_funding.py", "write_months"),
    ("omniscope/features/hl_funding.py", "build"),
    ("omniscope/tools/hl_funding_daily.py", "run"),
    ("omniscope/features/trust.py", "recompute"),
    ("omniscope/features/trust.py", "update"),
    ("omniscope/features/trust.py", "live_ok_dates"),
    ("scripts/backup.py", "closed_files"),
    ("scripts/backup.py", "backup"),
    ("omniscope/backfill/common.py", "BackfillWriter.write"),
    ("omniscope/backfill/common.py", "SourceLock.__enter__"),
    ("omniscope/backfill/common.py", "State.set"),
    ("omniscope/backfill/hl_funding.py", "run"),
    ("omniscope/backfill/binance_metrics.py", "run"),
    ("omniscope/backfill/binance_metrics.py", "list_dates"),
    ("omniscope/features/binance_metrics.py", "load_backfill"),
    ("omniscope/features/binance_metrics.py", "load_live"),
    ("omniscope/features/binance_metrics.py", "_asof_best"),
    ("omniscope/features/binance_metrics.py", "build_symbol"),
    ("omniscope/features/binance_metrics.py", "build"),
    ("omniscope/tools/metrics_daily.py", "run"),
    ("omniscope/tools/metrics_daily.py", "_pick_offset"),
    ("omniscope/tools/hub_status.py", "build"),
    ("omniscope/tools/hub_status.py", "_latest"),
    ("omniscope/tools/raw_stats.py", "classify_damage"),
    ("omniscope/tools/raw_stats.py", "load_gaps"),
    ("omniscope/tools/raw_stats.py", "load_maintenance"),
    ("omniscope/tools/raw_stats.py", "stats"),
]


class Stub(ast.NodeTransformer):
    def __init__(self, qual: str):
        self.path = qual.split(".")
        self.stack: list[str] = []
        self.hit = False

    def _visit_def(self, node):
        self.stack.append(node.name)
        if self.stack == self.path:
            is_gen = any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(node))
            body = [ast.Return(value=None)]
            if is_gen:
                body.append(ast.Expr(ast.Yield(value=None)))
            node.body = body
            self.hit = True
        else:
            self.generic_visit(node)
        self.stack.pop()
        return node

    visit_FunctionDef = _visit_def
    visit_AsyncFunctionDef = _visit_def

    def visit_ClassDef(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()
        return node


def mutate(src: str, qual: str) -> str:
    tree = ast.parse(src)
    st = Stub(qual)
    tree = st.visit(tree)
    if not st.hit:
        raise KeyError(qual)
    return ast.unparse(ast.fix_missing_locations(tree))


def one(target, timeout, tests=("tests",)):
    rel, qual = target
    tmp = Path(tempfile.mkdtemp(prefix="d017_"))
    try:
        shutil.copytree(ROOT / "omniscope", tmp / "omniscope", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "tests", tmp / "tests", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "scripts", tmp / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(ROOT / "pytest.ini", tmp / "pytest.ini")
        f = tmp / rel
        f.write_text(mutate(f.read_text(), qual))
        t0 = time.time()
        try:
            p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *tests],
                               cwd=tmp, capture_output=True, text=True, timeout=timeout)
            killed = p.returncode != 0
            tail = (p.stdout.strip().splitlines() or [""])[-1]
        except subprocess.TimeoutExpired:
            killed, tail = True, f"timeout {timeout}s (테스트가 멈춤 = 실패로 봄)"
        return {"target": f"{rel}::{qual}", "killed": killed, "sec": round(time.time() - t0, 1), "pytest": tail}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--only", default=None)
    ap.add_argument("--timeout", type=int, default=240)
    ap.add_argument("--json", default=None)
    ap.add_argument("--tests", default="tests", help="쉼표 구분 테스트 파일 (기본 전체)")
    a = ap.parse_args(argv)
    targets = [t for t in TARGETS if not a.only or a.only in t[0] or a.only in t[1]]
    with ThreadPoolExecutor(a.jobs) as ex:
        res = list(ex.map(lambda t: one(t, a.timeout, a.tests.split(",")), targets))
    killed = sum(r["killed"] for r in res)
    for r in res:
        mark = "잡힘(정상)" if r["killed"] else "⚠ 살아남음"
        print(f"{mark:10s} {r['target']:70s} {r['sec']:>6}s  {r['pytest']}")
    print(f"\n빈 구현 {len(res)}개 중 {killed}개를 테스트가 잡음, {len(res) - killed}개 살아남음")
    if a.json:
        Path(a.json).write_text(json.dumps({"total": len(res), "killed": killed, "results": res},
                                           ensure_ascii=False, indent=1))
    return 0 if killed == len(res) else 1


if __name__ == "__main__":
    raise SystemExit(main())
