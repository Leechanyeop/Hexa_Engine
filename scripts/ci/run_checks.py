"""push된 커밋에 L0(ruff), L1(단위 테스트), L2(인수 테스트)를 실행하고 결과를 기록한다.

서버 bare 저장소의 post-receive hook이 설치된 사본을 실행한다. 표준 라이브러리만 쓴다.
"""

import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

STEP_TIMEOUT_SEC = 900
ZERO_SHA = "0" * 40
# 비밀값이 테스트로 넘어가지 않도록 허용한 변수만 전달한다.
ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")


@dataclass
class StepResult:
    level: str
    name: str
    status: str  # pass, fail, empty(인수 테스트 없음)
    exit_code: int | None = None
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    xfailed: int = 0
    log: str | None = None


def clean_env() -> dict[str, str]:
    return {key: os.environ[key] for key in ENV_ALLOWLIST if key in os.environ}


def has_acceptance_tests(root: Path) -> bool:
    directory = root / "tests" / "acceptance"
    return any(
        path.name.startswith("test_") or path.name.endswith("_test.py")
        for path in directory.rglob("*.py")
    )


def junit_counts(path: Path) -> dict[str, int]:
    counts = {"passed": 0, "failed": 0, "skipped": 0, "xfailed": 0}
    if not path.exists():
        return counts
    for case in ET.parse(path).getroot().iter("testcase"):
        skipped = case.find("skipped")
        if case.find("failure") is not None or case.find("error") is not None:
            counts["failed"] += 1
        elif skipped is None:
            counts["passed"] += 1
        elif skipped.get("type") == "pytest.xfail":
            counts["xfailed"] += 1
        else:
            counts["skipped"] += 1
    return counts


def _run(command: list[str], cwd: Path, log: Path) -> int:
    with log.open("w") as output:
        try:
            completed = subprocess.run(
                command,
                cwd=cwd,
                env=clean_env(),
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
        steps.append(
            _run_pytest("L2", "acceptance", ["tests/acceptance"], python, workdir, record_dir)
        )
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
