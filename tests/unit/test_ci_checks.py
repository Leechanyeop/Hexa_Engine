import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci import run_checks as ci

PASSING_TEST = "def test_ok():\n    assert True\n"
FAILING_TEST = "def test_bad():\n    assert False\n"


def write(root: Path, relative: str, content: str = "") -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    write(root, "tests/unit/test_ok.py", PASSING_TEST)
    return root


@pytest.fixture
def record_dir(tmp_path: Path) -> Path:
    path = tmp_path / "record"
    path.mkdir()
    return path


def run(project: Path, record_dir: Path) -> tuple[dict[str, ci.StepResult], str]:
    steps = ci.run_checks(project, record_dir, sys.executable)
    return {step.level: step for step in steps}, ci.overall_status(steps)


def test_missing_acceptance_folder_does_not_fail_and_is_not_counted_as_passed(project, record_dir):
    steps, overall = run(project, record_dir)
    assert overall == "pass"
    assert steps["L2"].status == "empty"
    assert steps["L2"].passed == 0


def test_acceptance_folder_without_test_files_does_not_fail(project, record_dir):
    write(project, "tests/acceptance/__init__.py")
    write(project, "tests/acceptance/conftest.py")
    steps, overall = run(project, record_dir)
    assert overall == "pass"
    assert steps["L2"].status == "empty"


def test_failing_acceptance_test_fails_the_run(project, record_dir):
    write(project, "tests/acceptance/test_spec.py", FAILING_TEST)
    steps, overall = run(project, record_dir)
    assert overall == "fail"
    assert steps["L2"].status == "fail"
    assert steps["L2"].failed == 1


def test_acceptance_file_that_collects_nothing_fails(project, record_dir):
    write(project, "tests/acceptance/test_spec.py", "VALUE = 1\n")
    steps, overall = run(project, record_dir)
    assert overall == "fail"
    assert steps["L2"].exit_code == 5


def test_acceptance_collection_error_fails(project, record_dir):
    write(project, "tests/acceptance/test_spec.py", "import missing_module\n")
    steps, overall = run(project, record_dir)
    assert overall == "fail"
    assert steps["L2"].failed == 1


def test_zero_unit_tests_fails(tmp_path, record_dir):
    root = tmp_path / "project"
    write(root, "tests/unit/helper.py")
    steps, overall = run(root, record_dir)
    assert overall == "fail"
    assert steps["L1"].exit_code == 5


def test_ruff_failure_fails_the_run_and_tests_still_run(project, record_dir):
    write(project, "unused.py", "import os\n")
    steps, overall = run(project, record_dir)
    assert overall == "fail"
    assert steps["L0"].status == "fail"
    assert steps["L1"].passed == 1


def test_counts_skip_and_xfail_separately(project, record_dir):
    write(
        project,
        "tests/acceptance/test_spec.py",
        "import pytest\n\n\n"
        "def test_ok():\n    assert True\n\n\n"
        '@pytest.mark.skip(reason="x")\ndef test_skip():\n    assert True\n\n\n'
        '@pytest.mark.xfail(reason="x")\ndef test_xfail():\n    assert False\n',
    )
    steps, overall = run(project, record_dir)
    assert overall == "pass"
    assert (steps["L2"].passed, steps["L2"].skipped, steps["L2"].xfailed) == (1, 1, 1)


def test_unit_step_excludes_acceptance_and_review(project, record_dir):
    write(project, "tests/acceptance/test_spec.py", PASSING_TEST)
    write(project, "tests/review/test_defect.py", FAILING_TEST)
    steps, _overall = run(project, record_dir)
    assert steps["L1"].passed == 1
    assert steps["L1"].status == "pass"
    assert steps["L2"].passed == 1


def test_secrets_are_not_passed_to_tests(project, record_dir, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    write(
        project,
        "tests/unit/test_env.py",
        "import os\n\n\ndef test_no_secret():\n    assert 'ANTHROPIC_API_KEY' not in os.environ\n",
    )
    steps, _overall = run(project, record_dir)
    assert steps["L1"].status == "pass"


def git(*args: str, cwd: Path) -> str:
    completed = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return completed.stdout.strip()


@pytest.fixture
def pushed(tmp_path: Path, monkeypatch) -> tuple[Path, str]:
    source = tmp_path / "source"
    write(source, "tests/unit/test_ok.py", PASSING_TEST)
    git("init", "-b", "main", cwd=source)
    git("add", ".", cwd=source)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "init", cwd=source)
    repo = tmp_path / "server.git"
    git("clone", "--bare", str(source), str(repo), cwd=tmp_path)
    monkeypatch.setattr(ci, "prepare_env", lambda workdir, record: sys.executable)
    return repo, git("rev-parse", "HEAD", cwd=source)


def test_process_push_writes_summary_and_history(pushed):
    repo, sha = pushed
    summary = ci.process_push(repo, "refs/heads/main", sha)
    assert summary["overall"] == "pass"

    assert json.loads((Path(summary["record_dir"]) / "summary.json").read_text())["sha"] == sha
    ci.process_push(repo, "refs/heads/work", sha)
    history = (repo / "ci" / "history.jsonl").read_text().splitlines()
    assert [json.loads(line)["ref"] for line in history] == ["refs/heads/main", "refs/heads/work"]


def test_setup_failure_is_recorded_as_error(pushed):
    repo, _sha = pushed
    summary = ci.process_push(repo, "refs/heads/main", "f" * 40)
    assert summary["overall"] == "error"
    assert json.loads((repo / "ci" / "history.jsonl").read_text())["overall"] == "error"
    assert "ERROR" in ci.format_summary(summary)


def test_commits_from_push_skips_deleted_refs(pushed):
    repo, sha = pushed
    lines = [f"{ci.ZERO_SHA} {sha} refs/heads/new", f"{sha} {ci.ZERO_SHA} refs/heads/gone"]
    assert ci.commits_from_push(repo, lines) == [("refs/heads/new", sha)]
