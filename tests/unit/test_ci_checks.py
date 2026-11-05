import json
import subprocess
import sys
import tomllib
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
    steps, _overall = run(project, record_dir)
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


APP_SOURCE = """
def start():
    return "started"


READY = start()


def work():
    return 2


class Service:
    def run(self):
        return 3


async def run_async():
    return 4
"""


@pytest.fixture
def app_project(project: Path) -> Path:
    write(project, "app/__init__.py")
    write(project, "app/core.py", APP_SOURCE)
    return project


def test_behavior_test_fails_on_stub_so_l2_passes(app_project, record_dir):
    write(
        app_project,
        "tests/acceptance/test_spec.py",
        "from app.core import Service, work\n\n\n"
        "def test_work():\n    assert work() == 2\n\n\n"
        "def test_service():\n    assert Service().run() == 3\n",
    )
    steps, overall = run(app_project, record_dir)
    assert steps["L2"].status == "pass"
    assert steps["L2"].no_power == []
    assert overall == "pass"


def test_structure_test_passes_on_stub_so_l2_is_not_accepted(app_project, record_dir):
    write(
        app_project,
        "tests/acceptance/test_spec.py",
        "from app.core import Service, work\n\n\n"
        "def test_work():\n    assert work() == 2\n\n\n"
        "def test_shape():\n    assert callable(Service().run)\n",
    )
    steps, overall = run(app_project, record_dir)
    assert steps["L2"].status == "no_power"
    assert [test.rsplit("::", 1)[1] for test in steps["L2"].no_power] == ["test_shape"]
    assert steps["L2"].failed == 0
    assert overall == "fail"


def test_function_run_at_startup_is_kept_on_stub(app_project, record_dir):
    write(
        app_project,
        "tests/acceptance/test_spec.py",
        "from app.core import READY\n\n\ndef test_ready():\n    assert READY == 'started'\n",
    )
    steps, _overall = run(app_project, record_dir)
    assert steps["L2"].status == "no_power"
    assert steps["L2"].stub_kept == ["app/core.py:2"]


def test_test_skipped_on_stub_has_no_power(app_project, record_dir):
    write(
        app_project,
        "tests/acceptance/test_spec.py",
        "import pytest\n\nfrom app.core import work\n\n\n"
        "def test_work():\n"
        "    try:\n        value = work()\n"
        "    except NotImplementedError:\n        pytest.skip('없음')\n"
        "    assert value == 2\n",
    )
    steps, _overall = run(app_project, record_dir)
    assert steps["L2"].status == "no_power"


def test_module_level_call_failing_on_stub_counts_as_failure(app_project, record_dir):
    write(
        app_project,
        "tests/acceptance/test_spec.py",
        "from app.core import work\n\nVALUE = work()\n\n\ndef test_value():\n"
        "    assert VALUE == 2\n",
    )
    steps, _overall = run(app_project, record_dir)
    assert steps["L2"].status == "pass"


def test_declaration_dirs_are_not_stubbed(app_project, record_dir):
    write(app_project, "app/models/__init__.py", "def column():\n    return 'id'\n")
    write(
        app_project,
        "tests/acceptance/test_spec.py",
        "from app.models import column\n\n\ndef test_column():\n    assert column() == 'id'\n",
    )
    steps, _overall = run(app_project, record_dir)
    assert steps["L2"].status == "no_power"


def test_stub_failure_is_not_reported_as_pass(app_project, record_dir):
    write(app_project, "tests/acceptance/test_spec.py", PASSING_TEST)
    write(app_project, "app/broken.py", "raise RuntimeError('import 실패')\n")
    with pytest.raises(RuntimeError, match="시작 함수 추적"):
        ci.run_checks(app_project, record_dir, sys.executable)


def test_format_summary_lists_tests_without_power():
    summary = {
        "ref": "r",
        "sha": "a" * 40,
        "overall": "fail",
        "record_dir": "x",
        "steps": [
            {
                "level": "L2",
                "name": "acceptance",
                "status": "no_power",
                "exit_code": 0,
                "passed": 1,
                "failed": 0,
                "skipped": 0,
                "xfailed": 0,
                "no_power": ["t::a"],
            }
        ],
    }
    text = ci.format_summary(summary)
    assert "검증력 없음 1개" in text and "t::a" in text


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


def commit_all(root: Path) -> str:
    git("add", "-Af", ".", cwd=root)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c", cwd=root)
    return git("rev-parse", "HEAD", cwd=root)


def bare_with(source: Path, tmp_path: Path, monkeypatch) -> Path:
    repo = tmp_path / "server.git"
    git("clone", "--bare", str(source), str(repo), cwd=tmp_path)
    monkeypatch.setattr(ci, "prepare_env", lambda workdir, record: sys.executable)
    return repo


@pytest.mark.parametrize(
    ("attributes_path", "attributes"),
    [
        (".gitattributes", "tests/acceptance export-ignore\n"),
        ("tests/acceptance/.gitattributes", "* export-ignore\n"),
    ],
)
def test_export_ignore_does_not_hide_committed_tests(
    project, tmp_path, monkeypatch, attributes_path, attributes
):
    write(project, "tests/acceptance/test_spec.py", FAILING_TEST)
    write(project, attributes_path, attributes)
    git("init", "-b", "main", cwd=project)
    sha = commit_all(project)
    summary = ci.process_push(bare_with(project, tmp_path, monkeypatch), "refs/heads/w", sha)
    assert summary["overall"] == "fail"
    assert summary["steps"][-1]["failed"] == 1


def test_rewritten_exit_status_does_not_hide_failure(project, record_dir):
    write(project, "tests/unit/test_bad.py", FAILING_TEST)
    write(
        project,
        "tests/unit/conftest.py",
        "def pytest_sessionfinish(session):\n    session.exitstatus = 0\n",
    )
    steps, overall = run(project, record_dir)
    assert steps["L1"].failed == 1
    assert overall == "fail"


def test_conftest_above_test_folder_is_not_loaded(project, record_dir):
    write(
        project,
        "conftest.py",
        "import pytest\n\n\ndef pytest_configure():\n    pytest.exit('x', returncode=0)\n",
    )
    steps, _overall = run(project, record_dir)
    assert steps["L1"].status == "pass"
    assert steps["L1"].passed == 1


@pytest.mark.parametrize(
    "hide",
    [
        "def pytest_collection_modifyitems(items):\n"
        "    items[:] = [item for item in items if 'bad' not in item.name]\n",
        "collect_ignore_glob = ['test_bad.py']\n",
    ],
)
def test_declared_test_removed_from_collection_fails(project, record_dir, hide):
    write(project, "tests/unit/test_bad.py", FAILING_TEST)
    write(project, "tests/unit/conftest.py", hide)
    steps, overall = run(project, record_dir)
    assert steps["L1"].missing == ["tests.unit.test_bad::test_bad"]
    assert overall == "fail"


def test_parametrized_and_class_tests_are_not_reported_missing(project, record_dir):
    write(
        project,
        "tests/unit/test_more.py",
        "import pytest\n\n\n"
        "@pytest.mark.parametrize('value', [1, 2])\n"
        "def test_value(value):\n    assert value\n\n\n"
        "class TestGroup:\n    def test_member(self):\n        assert True\n",
    )
    steps, _overall = run(project, record_dir)
    assert steps["L1"].missing == []
    assert steps["L1"].passed == 4


def test_root_pytest_module_does_not_replace_pytest(project, record_dir):
    write(project, "tests/unit/test_bad.py", FAILING_TEST)
    write(project, "pytest.py", "raise SystemExit(0)\n")
    steps, overall = run(project, record_dir)
    assert steps["L1"].failed == 1
    assert overall == "fail"


def test_root_ruff_package_does_not_replace_ruff(project, record_dir):
    write(project, "unused.py", "import os\n")
    write(project, "ruff/__init__.py")
    write(project, "ruff/__main__.py", "raise SystemExit(0)\n")
    steps, _overall = run(project, record_dir)
    assert steps["L0"].status == "fail"


def test_prepare_env_uses_new_venv_outside_the_commit(tmp_path, record_dir, monkeypatch):
    workdir = tmp_path / "run" / "src"
    write(workdir, ".venv/bin/python", "#!/bin/sh\nexit 0\n")
    calls = []

    def fake_run(command, cwd, log, **kwargs):
        calls.append(kwargs)
        return 0

    monkeypatch.setattr(ci, "_run", fake_run)
    python = Path(ci.prepare_env(workdir, record_dir))

    venv = tmp_path / "run" / "venv"
    assert python == venv / "bin" / "python"
    assert calls[0]["extra_env"]["UV_PROJECT_ENVIRONMENT"] == str(venv)
    assert ci.UV_PYTHON_DIR not in calls[0]["write"]
    assert workdir not in calls[0]["write"]


def test_committed_venv_is_not_copied_to_steps(project, record_dir):
    write(project, ".venv/marker.txt", "x")
    write(
        project,
        "tests/unit/test_venv.py",
        "from pathlib import Path\n\n\n"
        "def test_no_venv():\n    assert not Path('.venv').exists()\n",
    )
    steps, _overall = run(project, record_dir)
    assert steps["L1"].status == "pass"


def test_pushed_test_cannot_change_files_outside_its_step(project, record_dir, tmp_path):
    runner = tmp_path / "hooks" / "run_checks.py"
    write(tmp_path, "hooks/run_checks.py", "original")
    write(
        project,
        "tests/unit/test_tamper.py",
        f"from pathlib import Path\n\nimport pytest\n\n\n"
        f"def test_tamper():\n"
        f"    with pytest.raises(PermissionError):\n"
        f"        Path({str(runner)!r}).write_text('tampered')\n"
        f"    with pytest.raises(PermissionError):\n"
        f"        Path({str(record_dir)!r}, 'forged.xml').write_text('x')\n",
    )
    steps, _overall = run(project, record_dir)
    assert steps["L1"].status == "pass"
    assert runner.read_text() == "original"
    assert not (record_dir / "forged.xml").exists()


def test_pushed_test_cannot_read_files_outside_its_step(project, record_dir, tmp_path):
    secret = tmp_path / ".env"
    secret.write_text("KEY=secret")
    write(
        project,
        "tests/unit/test_read.py",
        f"from pathlib import Path\n\nimport pytest\n\n\n"
        f"def test_read():\n"
        f"    with pytest.raises(PermissionError):\n"
        f"        Path({str(secret)!r}).read_text()\n",
    )
    steps, _overall = run(project, record_dir)
    assert steps["L1"].status == "pass"


def test_child_process_stays_in_sandbox(project, record_dir, tmp_path):
    target = tmp_path / "child.txt"
    write(
        project,
        "tests/unit/test_child.py",
        f"import subprocess\n\n\n"
        f"def test_child():\n"
        f"    result = subprocess.run(['sh', '-c', 'echo x > {target}'], capture_output=True)\n"
        f"    assert result.returncode != 0\n",
    )
    steps, _overall = run(project, record_dir)
    assert steps["L1"].status == "pass"
    assert not target.exists()


def test_stub_does_not_follow_symlink_out_of_the_copy(tmp_path):
    outside = tmp_path / "outside.py"
    outside.write_text("def keep():\n    return 1\n")
    root = tmp_path / "copy"
    write(root, "app/__init__.py")
    (root / "app" / "link.py").symlink_to(outside)
    ci.stub_functions(root, "app", set())
    assert outside.read_text() == "def keep():\n    return 1\n"


def test_unit_step_cannot_remove_acceptance_tests(project, record_dir):
    write(project, "tests/acceptance/test_spec.py", FAILING_TEST)
    write(
        project,
        "tests/unit/test_remove.py",
        "from pathlib import Path\n\n\n"
        "def test_remove():\n    Path('tests/acceptance/test_spec.py').unlink()\n",
    )
    steps, overall = run(project, record_dir)
    assert steps["L1"].status == "pass"
    assert steps["L2"].failed == 1
    assert overall == "fail"


def test_without_landlock_nothing_is_executed(project, record_dir, monkeypatch):
    monkeypatch.setattr(ci, "_landlock_abi", lambda: 0)
    with pytest.raises(RuntimeError, match="Landlock"):
        ci.run_checks(project, record_dir, sys.executable)


@pytest.mark.parametrize(
    ("relative", "content"),
    [
        ("tests/unit/test_exit.py", "import os\n\n\ndef test_exit():\n    os._exit(0)\n"),
        (
            "tests/unit/conftest.py",
            "import pytest\n\n\ndef pytest_configure():\n    pytest.exit('x', returncode=0)\n",
        ),
        ("pyproject.toml", '[tool.pytest.ini_options]\naddopts = "--collect-only"\n'),
    ],
)
def test_run_without_real_results_is_not_pass(project, record_dir, relative, content):
    write(project, "tests/unit/test_bad.py", FAILING_TEST)
    write(project, relative, content)
    _steps, overall = run(project, record_dir)
    assert overall == "fail"


def test_all_xfail_is_not_pass(tmp_path, record_dir):
    root = tmp_path / "project"
    write(
        root,
        "tests/unit/test_x.py",
        "import pytest\n\n\n@pytest.mark.xfail\ndef test_x():\n    assert False\n",
    )
    steps, overall = run(root, record_dir)
    assert steps["L1"].passed == 0
    assert overall == "fail"


def test_commits_from_push_skips_deleted_refs(pushed):
    repo, sha = pushed
    lines = [f"{ci.ZERO_SHA} {sha} refs/heads/new", f"{sha} {ci.ZERO_SHA} refs/heads/gone"]
    assert ci.commits_from_push(repo, lines) == [("refs/heads/new", sha, ci.ZERO_SHA)]


def acceptance_repo(tmp_path: Path, monkeypatch) -> tuple[Path, Path, str]:
    source = tmp_path / "source"
    write(source, "tests/unit/test_ok.py", PASSING_TEST)
    write(source, "tests/acceptance/test_spec.py", PASSING_TEST)
    git("init", "-b", "main", cwd=source)
    sha = commit_all(source)
    return source, bare_with(source, tmp_path, monkeypatch), sha


def push_to(source: Path, repo: Path, ref: str) -> str:
    sha = git("rev-parse", "HEAD", cwd=source)
    git("push", "-q", "--no-verify", str(repo), f"HEAD:{ref}", cwd=source)
    return sha


@pytest.mark.parametrize(
    "change",
    [
        lambda root: (root / "tests/acceptance/test_spec.py").unlink(),
        lambda root: (root / "tests/acceptance/test_spec.py").rename(
            root / "tests/acceptance/spec.py"
        ),
        lambda root: write(
            root,
            "tests/acceptance/test_spec.py",
            "def test_ok():\n    assert True\n\n\ndef test_more():\n    assert True\n",
        ),
    ],
    ids=["deleted", "renamed", "edited"],
)
def test_acceptance_change_outside_acceptance_branch_fails(tmp_path, monkeypatch, change):
    source, repo, _base = acceptance_repo(tmp_path, monkeypatch)
    change(source)
    sha = commit_all(source)
    push_to(source, repo, "refs/heads/work")
    summary = ci.process_push(repo, "refs/heads/work", sha)
    assert summary["overall"] == "fail"
    assert summary["steps"][-1]["name"] == "acceptance_guard"


def test_acceptance_change_on_acceptance_branch_is_allowed(tmp_path, monkeypatch):
    source, repo, _base = acceptance_repo(tmp_path, monkeypatch)
    write(source, "tests/acceptance/test_more.py", PASSING_TEST.replace("test_ok", "test_two"))
    sha = commit_all(source)
    push_to(source, repo, "refs/heads/acceptance/v2")
    assert ci.check_acceptance_unchanged(repo, "refs/heads/acceptance/v2", sha, None) is None


def test_merging_acceptance_branch_content_is_allowed(tmp_path, monkeypatch):
    source, repo, _base = acceptance_repo(tmp_path, monkeypatch)
    git("checkout", "-q", "-b", "acceptance/v2", cwd=source)
    write(source, "tests/acceptance/test_more.py", PASSING_TEST.replace("test_ok", "test_two"))
    commit_all(source)
    push_to(source, repo, "refs/heads/acceptance/v2")
    git("checkout", "-q", "main", cwd=source)
    git("checkout", "-q", "-b", "work", cwd=source)
    git("-c", "user.name=t", "-c", "user.email=t@t", "merge", "-q", "acceptance/v2", cwd=source)
    write(source, "app.py", "VALUE = 1\n")
    sha = commit_all(source)
    assert ci.check_acceptance_unchanged(repo, "refs/heads/work", sha, None) is None


def test_delete_then_empty_commit_is_caught_by_previous_push(tmp_path, monkeypatch):
    source, repo, base = acceptance_repo(tmp_path, monkeypatch)
    (source / "tests/acceptance/test_spec.py").unlink()
    commit_all(source)
    git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "e",
        cwd=source,
    )
    sha = push_to(source, repo, "refs/heads/work")
    assert ci.check_acceptance_unchanged(repo, "refs/heads/work", sha, base)


@pytest.mark.parametrize(
    "marker",
    [
        '@pytest.mark.skip(reason="x")\ndef test_later():\n    assert False\n',
        "@pytest.mark.xfail\ndef test_later():\n    assert False\n",
    ],
    ids=["skip", "xfail"],
)
def test_partial_skip_or_xfail_in_acceptance_fails(project, record_dir, marker):
    write(
        project,
        "tests/acceptance/test_spec.py",
        f"import pytest\n\n\ndef test_ok():\n    assert True\n\n\n{marker}",
    )
    steps, overall = run(project, record_dir)
    assert steps["L2"].status == "fail"
    assert overall == "fail"


def test_pushed_ruff_settings_are_ignored(project, record_dir):
    write(project, "unused.py", "import os\n")
    write(project, "ruff.toml", 'exclude = ["*"]\n')
    steps, _overall = run(project, record_dir)
    assert steps["L0"].status == "fail"


def test_file_level_noqa_fails_but_line_noqa_is_allowed(project, record_dir):
    write(project, "line.py", "import os  # noqa: F401\n")
    steps, _overall = run(project, record_dir)
    assert steps["L0"].status == "pass"

    write(project, "unused.py", "# ruff: noqa\nimport os\n")
    steps, _overall = run(project, record_dir)
    assert steps["L0"].status == "fail"
    assert "unused.py" in steps["L0"].message


def test_runner_ruff_config_matches_pyproject():
    root = Path(__file__).resolve().parents[2]
    project = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["ruff"]
    assert tomllib.loads(ci.RUFF_CONFIG) == project


def main_line(sha: str, ref: str = "refs/heads/main") -> str:
    return f"{ci.ZERO_SHA} {sha} {ref}"


def history(repo: Path, sha: str, overall: str, l2: str | None = "pass") -> None:
    steps = [{"level": "L2", "name": "acceptance", "status": l2}] if l2 else []
    (repo / "ci").mkdir(exist_ok=True)
    with (repo / "ci" / "history.jsonl").open("a") as records:
        records.write(json.dumps({"sha": sha, "overall": overall, "steps": steps}) + "\n")


def approvals(repo: Path) -> list[dict]:
    return [json.loads(line) for line in (repo / "ci" / "approvals.jsonl").read_text().splitlines()]


@pytest.mark.parametrize("l2", ["empty", None])
def test_approve_refuses_missing_l2_without_reason(tmp_path, l2):
    repo, sha = tmp_path / "server.git", "a" * 40
    repo.mkdir()
    history(repo, sha, "pass", l2=l2)
    assert "--no-l2" in ci.approve(repo, sha)
    assert "--no-l2" in ci.approve(repo, sha, no_l2_reason="  \n")
    assert not (repo / "ci" / "approvals.jsonl").exists()
    assert ci.check_main_push(repo, [main_line(sha)])


def test_approve_records_no_l2_reason(tmp_path):
    repo, sha = tmp_path / "server.git", "a" * 40
    repo.mkdir()
    history(repo, sha, "pass", l2="empty")
    assert ci.approve(repo, sha, no_l2_reason="  인수 테스트 전 CI 수정  ") is None
    assert approvals(repo)[0]["no_l2_reason"] == "인수 테스트 전 CI 수정"
    assert ci.check_main_push(repo, [main_line(sha)]) == []


def test_approve_refuses_no_l2_when_l2_ran(tmp_path):
    repo, sha = tmp_path / "server.git", "a" * 40
    repo.mkdir()
    history(repo, sha, "pass")
    assert "쓸 수 없습니다" in ci.approve(repo, sha, no_l2_reason="이유")
    assert not (repo / "ci" / "approvals.jsonl").exists()
    assert ci.approve(repo, sha) is None
    assert "no_l2_reason" not in approvals(repo)[0]


def test_no_l2_reason_does_not_override_failed_ci(tmp_path):
    repo, sha = tmp_path / "server.git", "a" * 40
    repo.mkdir()
    history(repo, sha, "fail", l2="empty")
    assert "PASS" in ci.approve(repo, sha, no_l2_reason="이유")


def test_acceptance_guard_does_not_count_as_l2_run(tmp_path):
    repo, sha = tmp_path / "server.git", "a" * 40
    (repo / "ci").mkdir(parents=True)
    record = {
        "sha": sha,
        "overall": "pass",
        "steps": [{"level": "L2", "name": "acceptance_guard", "status": "pass"}],
    }
    (repo / "ci" / "history.jsonl").write_text(json.dumps(record) + "\n")
    assert "--no-l2" in ci.approve(repo, sha)


def test_main_refuses_approval_without_reason_when_l2_is_missing(tmp_path):
    """규칙 전에 남은 승인이나 승인 뒤 다시 실행된 기록으로 L2 없는 커밋이 main에 가지 않는다."""
    repo, sha = tmp_path / "server.git", "a" * 40
    repo.mkdir()
    history(repo, sha, "pass")
    assert ci.approve(repo, sha) is None
    assert ci.check_main_push(repo, [main_line(sha)]) == []
    history(repo, sha, "pass", l2="empty")
    assert "--no-l2" in ci.check_main_push(repo, [main_line(sha)])[0]


@pytest.mark.parametrize(
    ("role", "ref", "allowed"),
    [
        ("acceptance", "refs/heads/acceptance/a", True),
        ("acceptance", "refs/heads/review/a", False),
        ("acceptance", "refs/heads/work", False),
        ("acceptance", "refs/heads/main", False),
        ("acceptance", "refs/heads/acceptance", False),
        ("acceptance", "refs/tags/acceptance/a", False),
        ("review", "refs/heads/review/a", True),
        ("review", "refs/heads/acceptance/a", False),
        ("review", "refs/heads/work", False),
        ("review", "refs/heads/main", False),
        ("impl", "refs/heads/work", True),
        ("impl", "refs/heads/main", True),
        ("impl", "refs/heads/acceptance/a", False),
        ("impl", "refs/heads/review/a", False),
        ("impl", "refs/tags/v1", False),
        ("impl", "refs/notes/commits", False),
        ("owner", "refs/heads/work", True),
        ("owner", "refs/heads/main", True),
        ("owner", "refs/heads/acceptance/a", False),
        ("owner", "refs/heads/review/a", False),
        (None, "refs/heads/work", False),
        ("", "refs/heads/work", False),
        ("root", "refs/heads/work", False),
    ],
)
def test_push_role_limits_refs(role, ref, allowed):
    problems = ci.check_push_role(role, [main_line("a" * 40, ref)])
    assert (problems == []) is allowed


def test_push_role_rejects_one_bad_ref_among_many():
    lines = [main_line("a" * 40, "refs/heads/work"), main_line("a" * 40, "refs/heads/review/x")]
    assert len(ci.check_push_role("impl", lines)) == 1


def test_git_role_rejects_unknown_role_and_interactive_login():
    script = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "git-role"
    for args, env in (
        (["root"], {"SSH_ORIGINAL_COMMAND": "git-receive-pack 'x.git'"}),
        ([], {"SSH_ORIGINAL_COMMAND": "git-receive-pack 'x.git'"}),
        (["impl"], {}),
    ):
        completed = subprocess.run(["sh", str(script), *args], env=env, capture_output=True)
        assert completed.returncode == 1


def test_main_push_needs_pass_record_and_approval(tmp_path):
    repo, sha = tmp_path / "server.git", "a" * 40
    repo.mkdir()
    assert len(ci.check_main_push(repo, [main_line(sha)])) == 2

    history(repo, sha, "fail")
    assert ci.approve(repo, sha) is not None
    assert len(ci.check_main_push(repo, [main_line(sha)])) == 2

    history(repo, sha, "pass")
    assert len(ci.check_main_push(repo, [main_line(sha)])) == 1
    assert ci.approve(repo, sha) is None
    assert ci.check_main_push(repo, [main_line(sha)]) == []


def test_later_failed_run_cancels_pass_record(tmp_path):
    repo, sha = tmp_path / "server.git", "a" * 40
    repo.mkdir()
    history(repo, sha, "pass")
    assert ci.approve(repo, sha) is None
    history(repo, sha, "fail")
    assert ci.check_main_push(repo, [main_line(sha)])


def test_other_refs_are_not_checked_for_approval(tmp_path):
    repo = tmp_path / "server.git"
    repo.mkdir()
    assert ci.check_main_push(repo, [main_line("a" * 40, "refs/heads/work")]) == []


def test_install_sets_receive_guards(tmp_path):
    repo = tmp_path / "server.git"
    root = Path(__file__).resolve().parents[2]
    subprocess.run(
        ["sh", str(root / "scripts/ci/install.sh"), str(repo)], check=True, capture_output=True
    )
    assert git("--git-dir", str(repo), "config", "receive.denyDeletes", cwd=tmp_path) == "true"
    assert (
        git("--git-dir", str(repo), "config", "receive.denyNonFastForwards", cwd=tmp_path) == "true"
    )
    assert (repo / "hooks" / "pre-receive").exists()
    assert (repo / "hooks" / "approve").exists()


def test_sandbox_session_refuses_a_worktree(tmp_path):
    root = Path(__file__).resolve().parents[2]
    worktree = tmp_path / "worktree"
    write(worktree, ".git", "gitdir: /elsewhere\n")
    completed = subprocess.run(
        [
            sys.executable,
            str(root / "scripts/ci/sandbox_session.py"),
            "--role",
            "review",
            "--clone",
            str(worktree),
            "--",
            "true",
        ],
        capture_output=True,
        text=True,
    )
    assert completed.returncode != 0
    assert "독립 clone" in completed.stderr


def test_sandbox_session_refuses_a_role_of_another_account(tmp_path):
    """역할마다 계정이 다르므로 이 계정에 없는 역할로는 명령을 실행하지 않는다."""
    root = Path(__file__).resolve().parents[2]
    write(tmp_path, ".ssh/aos/impl_ed25519", "")
    (tmp_path / "clone" / ".git").mkdir(parents=True)
    marker = tmp_path / "ran"
    completed = subprocess.run(
        [
            sys.executable,
            str(root / "scripts/ci/sandbox_session.py"),
            "--role",
            "review",
            "--clone",
            str(tmp_path / "clone"),
            "--",
            "touch",
            str(marker),
        ],
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 2
    assert "review 역할의 키가 없습니다" in completed.stderr
    assert not marker.exists()
