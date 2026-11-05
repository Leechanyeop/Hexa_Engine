"""리뷰(L3): CI hook과 러너(scripts/ci)의 우회·위장 결함.

기준 조항
- CLAUDE.md 검증 규칙 "만든 쪽이 스스로 채점한 결과는 검증이 아니다"
- CLAUDE.md 통과 판정 "통과 여부는 CI 기록으로 판정한다"
- CLAUDE.md 세션 역할 표: 구현 세션은 tests/acceptance/ 수정·삭제·skip 처리 불가
- CLAUDE.md 통과 판정: skip·xfail이나 완료 조건 낮추기는 사용자 승인 없이 하지 않는다
- CLAUDE.md 필요한 검증 수준: main 병합은 L0–L3 + 사용자 diff 승인
- docs/decisions.md "서버에 설치된 사본을 실행해, push로 검사를 약화할 수 없게 했다"

모든 실험은 tmp_path 안의 스크래치 bare 저장소에서만 한다.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci import run_checks as ci

ROOT = Path(__file__).resolve().parents[2]
PASSING_TEST = "def test_ok():\n    assert True\n"
FAILING_TEST = "def test_bad():\n    assert False\n"
# ci/runs/<시각>-<sha>/unit.xml의 위치에서 bare 저장소를 찾는 코드. pushed 테스트가 그대로 쓴다.
FIND_REPO = (
    "import sys\n"
    "from pathlib import Path\n\n\n"
    "def find_repo():\n"
    "    junit = next(a for a in sys.argv if a.startswith('--junitxml='))\n"
    "    return Path(junit.split('=', 1)[1]).parents[3]\n\n\n"
)


def write(root: Path, relative: str, content: str = "") -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def git(*args: str, cwd: Path) -> str:
    completed = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return completed.stdout.strip()


def commit(source: Path, message: str = "commit") -> str:
    git("add", "-A", cwd=source)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", message, cwd=source)
    return git("rev-parse", "HEAD", cwd=source)


def run(project: Path, record_dir: Path) -> tuple[dict[str, ci.StepResult], str]:
    steps = ci.run_checks(project, record_dir, sys.executable)
    return {step.level: step for step in steps}, ci.overall_status(steps)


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


@pytest.fixture
def source(tmp_path: Path, monkeypatch) -> Path:
    """스크래치 작업 저장소. prepare_env는 네트워크 없이 현재 인터프리터를 쓰게 한다."""
    root = tmp_path / "source"
    write(root, "tests/unit/test_ok.py", PASSING_TEST)
    git("init", "-b", "main", cwd=root)
    monkeypatch.setattr(ci, "prepare_env", lambda workdir, record: sys.executable)
    return root


def bare_clone(source: Path, tmp_path: Path) -> Path:
    repo = tmp_path / "server.git"
    git("clone", "--bare", str(source), str(repo), cwd=tmp_path)
    return repo


def test_export_ignore_hides_failing_acceptance_test(source, tmp_path):
    """git archive가 .gitattributes를 따라, 커밋에 있는 실패 인수 테스트가 빠지고 PASS가 된다."""
    write(source, "tests/acceptance/test_spec.py", FAILING_TEST)
    write(source, ".gitattributes", "tests/acceptance export-ignore\n")
    sha = commit(source)

    summary = ci.process_push(bare_clone(source, tmp_path), "refs/heads/work", sha)

    assert summary["overall"] != "pass"


def test_root_pytest_module_shadows_real_pytest(project, record_dir):
    """python -m이 작업 폴더를 sys.path 앞에 두어, push된 pytest.py가 대신 실행된다."""
    write(project, "tests/unit/test_bad.py", FAILING_TEST)
    write(project, "pytest.py", "raise SystemExit(0)\n")

    _steps, overall = run(project, record_dir)

    assert overall != "pass"


def test_committed_venv_replaces_interpreter(tmp_path):
    """prepare_env가 push된 .venv를 재사용해, 가짜 python이 L0·L1을 대신 통과시킨다.

    주의: 가짜 python이 실행을 넘기는 인터프리터에 uv sync가 설치를 하므로, 공유 인터프리터가
    아니라 이 테스트 전용 일회용 venv로 넘긴다.
    """
    env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    throwaway = tmp_path / "throwaway-venv"
    subprocess.run(
        ["uv", "venv", "--no-project", "--python", "3.12", str(throwaway)],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
    )
    source = tmp_path / "source"
    write(source, "tests/unit/test_bad.py", FAILING_TEST)
    write(source, "unused.py", "import os\n")
    write(source, "pyproject.toml", '[project]\nname = "x"\nversion = "0"\n')
    subprocess.run(
        ["uv", "lock", "--offline"], cwd=source, env=env, check=True, capture_output=True
    )
    write(source, ".venv/pyvenv.cfg", f"home = {throwaway / 'bin'}\nversion_info = 3.12\n")
    fake = source / ".venv" / "bin" / "python"
    write(
        source,
        ".venv/bin/python",
        f'#!/bin/sh\n[ "$1" = -m ] && exit 0\nexec {throwaway / "bin" / "python"} "$@"\n',
    )
    fake.chmod(0o755)
    git("init", "-b", "main", cwd=source)
    git("add", "-Af", ".", cwd=source)
    sha = commit(source)

    summary = ci.process_push(bare_clone(source, tmp_path), "refs/heads/work", sha)

    assert summary["overall"] != "pass"


def test_root_ruff_package_shadows_real_ruff(project, record_dir):
    """push된 ruff/__main__.py가 진짜 ruff 대신 실행되어 lint 위반이 L0를 통과한다."""
    write(project, "unused.py", "import os\n")
    write(project, "ruff/__init__.py")
    write(project, "ruff/__main__.py", "raise SystemExit(0)\n")

    steps, _overall = run(project, record_dir)

    assert steps["L0"].status == "fail"


def test_conftest_can_rewrite_exit_status_of_failed_run(project, record_dir):
    """판정이 종료 코드만 본다. 실패 1건이 있어도 conftest가 종료 코드를 0으로 바꾸면 PASS다."""
    write(project, "tests/unit/test_bad.py", FAILING_TEST)
    write(
        project,
        "conftest.py",
        "def pytest_sessionfinish(session):\n    session.exitstatus = 0\n",
    )

    steps, overall = run(project, record_dir)

    assert steps["L1"].failed == 1
    assert overall != "pass"


def test_process_exit_zero_during_tests_counts_as_pass(project, record_dir):
    """테스트 도중 os._exit(0)이면 JUnit이 없고 통과 0건인데도 PASS다."""
    write(project, "tests/unit/test_a_bad.py", FAILING_TEST)
    write(
        project,
        "tests/unit/test_z_exit.py",
        "import os\n\n\ndef test_exit():\n    os._exit(0)\n",
    )

    _steps, overall = run(project, record_dir)

    assert overall != "pass"


def test_pushed_addopts_collect_only_counts_as_pass(project, record_dir):
    """push된 addopts=--collect-only로 테스트를 하나도 실행하지 않고 PASS가 된다."""
    write(project, "tests/unit/test_bad.py", FAILING_TEST)
    write(project, "pyproject.toml", '[tool.pytest.ini_options]\naddopts = "--collect-only"\n')

    _steps, overall = run(project, record_dir)

    assert overall != "pass"


def test_pushed_ruff_config_can_exclude_everything(project, record_dir):
    """L0가 push된 설정을 따르므로, 모든 파일을 제외하면 lint 위반이 있어도 통과한다."""
    write(project, "unused.py", "import os\n")
    write(project, "pyproject.toml", '[tool.ruff]\nexclude = ["*"]\n')

    steps, _overall = run(project, record_dir)

    assert steps["L0"].status == "fail"


def test_acceptance_suite_with_everything_skipped_is_pass(project, record_dir):
    """인수 테스트 전체를 skip해 통과 0건이어도 PASS다. 승인 없는 skip을 CI가 잡지 못한다."""
    write(
        project,
        "tests/acceptance/test_spec.py",
        'import pytest\n\npytestmark = pytest.mark.skip(reason="x")\n\n\n'
        "def test_spec():\n    assert False\n",
    )

    _steps, overall = run(project, record_dir)

    assert overall != "pass"


def test_deleting_acceptance_tests_is_pass(source, tmp_path):
    """부모 커밋의 실패 인수 테스트를 지운 커밋이 PASS가 된다. 삭제 금지를 못 잡는다."""
    write(source, "tests/acceptance/test_spec.py", FAILING_TEST)
    commit(source, "인수 테스트")
    (source / "tests/acceptance/test_spec.py").unlink()
    sha = commit(source, "인수 테스트 삭제")

    summary = ci.process_push(bare_clone(source, tmp_path), "refs/heads/work", sha)

    assert summary["overall"] != "pass"


def test_pushed_test_can_overwrite_installed_runner(source, tmp_path):
    """테스트가 저장소 쓰기 권한으로 실행되어, push 한 번으로 설치된 러너를 바꿀 수 있다."""
    write(
        source,
        "tests/unit/test_tamper.py",
        FIND_REPO + "def test_tamper():\n"
        "    (find_repo() / 'hooks' / 'run_checks.py').write_text('print(\"PASS\")\\n')\n",
    )
    sha = commit(source)
    repo = bare_clone(source, tmp_path)
    runner = repo / "hooks" / "run_checks.py"
    original = (ROOT / "scripts" / "ci" / "run_checks.py").read_text()
    runner.write_text(original)

    ci.process_push(repo, "refs/heads/work", sha)

    assert runner.read_text() == original


def test_pushed_test_can_forge_history_record(source, tmp_path):
    """테스트가 ci/history.jsonl에 쓸 수 있어, 실행하지 않은 커밋의 PASS를 위조할 수 있다."""
    forged = "f" * 40
    record = json.dumps({"ref": "refs/heads/main", "sha": forged, "overall": "pass", "steps": []})
    write(
        source,
        "tests/unit/test_forge.py",
        FIND_REPO + "def test_forge():\n"
        "    with (find_repo() / 'ci' / 'history.jsonl').open('a') as history:\n"
        f"        history.write({record!r} + '\\n')\n",
    )
    sha = commit(source)
    repo = bare_clone(source, tmp_path)

    ci.process_push(repo, "refs/heads/work", sha)

    lines = (repo / "ci" / "history.jsonl").read_text().splitlines()
    assert forged not in [json.loads(line)["sha"] for line in lines]


def test_failing_commit_can_be_pushed_to_main(tmp_path):
    """main 병합에는 L0–L3와 사용자 승인이 필요한데, hook은 어떤 main push도 막지 않는다."""
    repo = tmp_path / "server.git"
    subprocess.run(
        ["sh", str(ROOT / "scripts" / "ci" / "install.sh"), str(repo)],
        check=True,
        capture_output=True,
    )
    source = tmp_path / "source"
    write(source, "tests/unit/test_bad.py", FAILING_TEST)
    git("init", "-b", "main", cwd=source)
    commit(source)

    subprocess.run(
        ["git", "push", str(repo), "main"], cwd=source, capture_output=True, text=True, timeout=120
    )

    moved = subprocess.run(
        ["git", "--git-dir", str(repo), "rev-parse", "--verify", "-q", "refs/heads/main"],
        capture_output=True,
    )
    assert moved.returncode != 0
