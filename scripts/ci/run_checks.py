"""push된 커밋에 L0(ruff), L1(단위 테스트), L2(인수 테스트)를 실행하고 결과를 기록한다.

서버 bare 저장소의 post-receive hook이 설치된 사본을 실행한다. 표준 라이브러리만 쓴다.
"""

import ast
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

STEP_TIMEOUT_SEC = 900
ZERO_SHA = "0" * 40
# 비밀값이 테스트로 넘어가지 않도록 허용한 변수만 전달한다.
ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")

STUB_BODY = 'raise NotImplementedError("ci stub")'
# 선언은 비우지 않는다. 컬럼이나 스키마 모양만 보는 테스트를 검증력 없음으로 드러내기 위해서다.
STUB_KEEP_DIRS = ("app/models/", "app/schemas/")
# 앱 시작과 마이그레이션에 쓰이는 함수를 찾는다. 이 함수까지 비우면 모든 테스트가 준비 단계에서
# 실패해 동작을 검증하지 않는 테스트도 검증력이 있는 것처럼 보인다.
TRACE_STARTUP = """
import importlib, inspect, json, pkgutil, sys
from pathlib import Path

root, output = Path(sys.argv[1]).resolve(), sys.argv[2]
seen = set()

def profile(frame, event, _arg):
    # CO_OPTIMIZED: 모듈과 클래스 본문을 빼고 함수만 남긴다.
    if event == "call" and frame.f_code.co_flags & inspect.CO_OPTIMIZED:
        path = Path(frame.f_code.co_filename)
        if path.is_relative_to(root):
            seen.add((path.relative_to(root).as_posix(), frame.f_code.co_firstlineno))

sys.path.insert(0, str(root))
sys.setprofile(profile)
if (root / "app").is_dir():
    import app
    for module in pkgutil.walk_packages(app.__path__, "app."):
        importlib.import_module(module.name)
if (root / "alembic.ini").exists():
    from alembic import command
    from alembic.config import Config
    command.upgrade(Config(str(root / "alembic.ini")), "head")
sys.setprofile(None)
Path(output).write_text(json.dumps(sorted(seen)))
"""


@dataclass
class StepResult:
    level: str
    name: str
    status: str  # pass, fail, empty(인수 테스트 없음), no_power(스텁에서도 통과하는 테스트 있음)
    exit_code: int | None = None
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    xfailed: int = 0
    log: str | None = None
    no_power: list[str] = field(default_factory=list)
    stub_kept: list[str] = field(default_factory=list)


def clean_env() -> dict[str, str]:
    return {key: os.environ[key] for key in ENV_ALLOWLIST if key in os.environ}


def has_acceptance_tests(root: Path) -> bool:
    directory = root / "tests" / "acceptance"
    return any(
        path.name.startswith("test_") or path.name.endswith("_test.py")
        for path in directory.rglob("*.py")
    )


def junit_outcomes(path: Path) -> dict[str, str]:
    outcomes: dict[str, str] = {}
    if not path.exists():
        return outcomes
    for case in ET.parse(path).getroot().iter("testcase"):
        skipped = case.find("skipped")
        if case.find("failure") is not None or case.find("error") is not None:
            outcome = "failed"
        elif skipped is None:
            outcome = "passed"
        elif skipped.get("type") == "pytest.xfail":
            outcome = "xfailed"
        else:
            outcome = "skipped"
        outcomes[f"{case.get('classname')}::{case.get('name')}"] = outcome
    return outcomes


def junit_counts(path: Path) -> dict[str, int]:
    counts = {"passed": 0, "failed": 0, "skipped": 0, "xfailed": 0}
    for outcome in junit_outcomes(path).values():
        counts[outcome] += 1
    return counts


def _run(command: list[str], cwd: Path, log: Path, extra_env: dict[str, str] | None = None) -> int:
    with log.open("w") as output:
        try:
            completed = subprocess.run(
                command,
                cwd=cwd,
                env={**clean_env(), **(extra_env or {})},
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                timeout=STEP_TIMEOUT_SEC,
            )
        except subprocess.TimeoutExpired:
            output.write(f"\n시간 초과: {STEP_TIMEOUT_SEC}초\n")
            return -1
    return completed.returncode


def _run_pytest(
    level: str, name: str, targets: list[str], python: str, workdir: Path, record_dir: Path
) -> StepResult:
    junit = record_dir / f"{name}.xml"
    command = [python, "-m", "pytest", *targets, "-q", f"--junitxml={junit}"]
    # 수집된 테스트가 0개인 경우(종료 코드 5)도 실패다. 비어 있는 인수 테스트는 호출 전에 걸러진다.
    exit_code = _run(command, workdir, record_dir / f"{name}.log")
    return StepResult(
        level=level,
        name=name,
        status="pass" if exit_code == 0 else "fail",
        exit_code=exit_code,
        log=f"{name}.log",
        **junit_counts(junit),
    )


class _Stubber(ast.NodeTransformer):
    def __init__(self, path: str, keep: set[tuple[str, int]]) -> None:
        self.path = path
        self.keep = keep

    def _stub(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.AST:
        first_line = min([node.lineno, *(item.lineno for item in node.decorator_list)])
        if (self.path, first_line) in self.keep:
            return self.generic_visit(node)
        node.body = ast.parse(STUB_BODY).body
        return node

    visit_FunctionDef = _stub
    visit_AsyncFunctionDef = _stub


def stub_functions(root: Path, directory: str, keep: set[tuple[str, int]]) -> None:
    """함수 본문을 예외로 바꾼다. 모듈과 클래스 구조, 시그니처는 그대로 둔다."""
    for path in sorted((root / directory).rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        if relative.startswith(STUB_KEEP_DIRS):
            continue
        tree = _Stubber(relative, keep).visit(ast.parse(path.read_text()))
        path.write_text(ast.unparse(tree))


def _surviving_tests(root: Path, name: str, python: str, record_dir: Path) -> set[str]:
    """스텁에서 실패하지 않은 테스트. 건너뜀과 xfail도 스텁을 잡아내지 못한 것으로 본다."""
    junit = record_dir / f"{name}.xml"
    exit_code = _run(
        [
            python,
            "-m",
            "pytest",
            "tests/acceptance",
            "-q",
            "--continue-on-collection-errors",
            f"--junitxml={junit}",
        ],
        root,
        record_dir / f"{name}.log",
    )
    if exit_code not in (0, 1):
        raise RuntimeError(f"스텁 검사 실패: {name} 종료 코드 {exit_code}")
    return {test for test, outcome in junit_outcomes(junit).items() if outcome != "failed"}


def run_stub_check(
    workdir: Path, record_dir: Path, python: str, passed: set[str]
) -> tuple[list[str], list[str]]:
    """실제 구현에서 통과한 테스트 중 두 스텁 모두에서 실패하지 않은 테스트를 찾는다.

    앱 스텁은 동작만 비우고 시작과 마이그레이션은 유지해 API 테스트를 가려내고,
    마이그레이션 스텁은 앱을 유지한 채 스키마 생성만 비워 스키마 테스트를 가려낸다.
    """
    ignore = shutil.ignore_patterns(".venv", ".git", "__pycache__", ".pytest_cache", ".ruff_cache")
    with tempfile.TemporaryDirectory(prefix="aos-ci-stub-") as tmp:
        app_stub = Path(tmp) / "app_stub"
        shutil.copytree(workdir, app_stub, ignore=ignore)
        migration_stub = Path(tmp) / "migration_stub"
        shutil.copytree(workdir, migration_stub, ignore=ignore)

        trace = Path(tmp) / "startup.json"
        exit_code = _run(
            [python, "-c", TRACE_STARTUP, str(app_stub), str(trace)],
            app_stub,
            record_dir / "stub_trace.log",
            {"DATABASE_URL": f"sqlite:///{tmp}/trace.db"},
        )
        if exit_code != 0:
            raise RuntimeError(f"스텁 검사 실패: 시작 함수 추적 종료 코드 {exit_code}")
        keep = {(path, line) for path, line in json.loads(trace.read_text())}

        if (app_stub / "app").is_dir():
            stub_functions(app_stub, "app", keep)
        survived = _surviving_tests(app_stub, "stub_app", python, record_dir)
        if (migration_stub / "migrations" / "versions").is_dir():
            stub_functions(migration_stub, "migrations/versions", set())
        survived &= _surviving_tests(migration_stub, "stub_migrations", python, record_dir)

    kept = sorted(f"{path}:{line}" for path, line in keep if path.startswith("app/") and line > 1)
    return sorted(passed & survived), kept


def run_checks(workdir: Path, record_dir: Path, python: str) -> list[StepResult]:
    ruff_exit = _run([python, "-m", "ruff", "check", "."], workdir, record_dir / "ruff.log")
    steps = [
        StepResult(
            level="L0",
            name="ruff",
            status="pass" if ruff_exit == 0 else "fail",
            exit_code=ruff_exit,
            log="ruff.log",
        ),
        _run_pytest(
            "L1",
            "unit",
            ["tests", "--ignore=tests/acceptance", "--ignore=tests/review"],
            python,
            workdir,
            record_dir,
        ),
    ]
    if has_acceptance_tests(workdir):
        acceptance = _run_pytest(
            "L2", "acceptance", ["tests/acceptance"], python, workdir, record_dir
        )
        if acceptance.passed:
            outcomes = junit_outcomes(record_dir / "acceptance.xml")
            passed = {test for test, outcome in outcomes.items() if outcome == "passed"}
            acceptance.no_power, acceptance.stub_kept = run_stub_check(
                workdir, record_dir, python, passed
            )
            if acceptance.no_power and acceptance.status == "pass":
                acceptance.status = "no_power"
        steps.append(acceptance)
    else:
        steps.append(StepResult(level="L2", name="acceptance", status="empty"))
    return steps


def overall_status(steps: list[StepResult]) -> str:
    return "pass" if all(step.status in ("pass", "empty") for step in steps) else "fail"


def export_commit(repo: Path, sha: str, destination: Path) -> None:
    archive = subprocess.run(
        ["git", "--git-dir", str(repo), "archive", "--format=tar", sha],
        env=clean_env(),
        check=True,
        capture_output=True,
    )
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(destination, filter="data")


def prepare_env(workdir: Path, record_dir: Path) -> str:
    exit_code = _run(["uv", "sync", "--frozen"], workdir, record_dir / "sync.log")
    if exit_code != 0:
        raise RuntimeError(f"uv sync 실패 (종료 코드 {exit_code})")
    return str(workdir / ".venv" / "bin" / "python")


def process_push(repo: Path, ref: str, sha: str) -> dict:
    records = repo / "ci"
    started_at = datetime.now(UTC)
    record_dir = records / "runs" / f"{started_at:%Y%m%dT%H%M%S%fZ}-{sha[:12]}"
    record_dir.mkdir(parents=True)

    summary: dict = {
        "ref": ref,
        "sha": sha,
        "started_at": started_at.isoformat(),
        "record_dir": str(record_dir),
        "steps": [],
    }
    # 준비 단계가 실패해도 push 기록은 남겨야 한다.
    try:
        with tempfile.TemporaryDirectory(prefix="aos-ci-") as tmp:
            workdir = Path(tmp)
            export_commit(repo, sha, workdir)
            steps = run_checks(workdir, record_dir, prepare_env(workdir, record_dir))
        summary["steps"] = [asdict(step) for step in steps]
        summary["overall"] = overall_status(steps)
    except Exception as exc:
        summary["overall"] = "error"
        summary["error"] = str(exc)
    summary["finished_at"] = datetime.now(UTC).isoformat()

    (record_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    with (records / "history.jsonl").open("a") as history:
        history.write(json.dumps(summary, ensure_ascii=False) + "\n")
    return summary


def commits_from_push(repo: Path, lines: list[str]) -> list[tuple[str, str]]:
    """post-receive 입력에서 (ref, 커밋 sha)를 뽑는다. ref 삭제와 커밋이 아닌 태그는 제외한다."""
    commits = []
    for line in lines:
        _old, new, ref = line.split()
        if new == ZERO_SHA:
            continue
        resolved = subprocess.run(
            ["git", "--git-dir", str(repo), "rev-parse", "--verify", "-q", f"{new}^{{commit}}"],
            env=clean_env(),
            capture_output=True,
            text=True,
        )
        if resolved.returncode == 0:
            commits.append((ref, resolved.stdout.strip()))
    return commits


def format_summary(summary: dict) -> str:
    lines = [f"[CI] {summary['ref']} {summary['sha'][:12]} {summary['overall'].upper()}"]
    if "error" in summary:
        lines.append(f"  오류: {summary['error']}")
    for step in summary["steps"]:
        if step["status"] == "empty":
            detail = "인수 테스트 없음 (실행 안 함, 통과로 세지 않음)"
        elif step["name"] == "ruff":
            detail = f"종료 코드 {step['exit_code']}"
        else:
            detail = (
                f"통과 {step['passed']}, 실패 {step['failed']}, "
                f"건너뜀 {step['skipped']}, xfail {step['xfailed']}"
            )
        lines.append(f"  {step['level']} {step['name']:<10} {step['status']:<5} {detail}")
        if step["no_power"]:
            count = len(step["no_power"])
            lines.append(f"     검증력 없음 {count}개 (스텁에서도 통과, L2 통과로 인정 안 함)")
            lines.extend(f"       {test}" for test in step["no_power"][:10])
    lines.append(f"  기록: {summary['record_dir']}")
    return "\n".join(lines)


def main() -> int:
    repo = Path(sys.argv[1]).resolve()
    for ref, sha in commits_from_push(repo, sys.stdin.read().splitlines()):
        print(f"[CI] {ref} {sha[:12]} 실행 중...", flush=True)
        print(format_summary(process_push(repo, ref, sha)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
