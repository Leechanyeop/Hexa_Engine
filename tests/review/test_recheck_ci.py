"""재리뷰(L3, 2026-11-27): D7, D9 수정의 우회 변형.

기준 조항
- CLAUDE.md 세션 역할 표: 구현 세션은 tests/acceptance/ 수정·삭제 불가
- CLAUDE.md 통과 판정: 완료 조건을 낮추는 변경은 사용자 승인 없이 하지 않는다
- docs/decisions.md "CI 판정 추가 (리뷰 D7–D10)" D7, D9
  (D9: 러너의 ruff 설정을 쓰고 파일 단위 noqa가 있으면 L0 실패)

모든 실험은 tmp_path 안의 스크래치 저장소에서만 한다. 러너는 수정하지 않는다.
"""

import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci import run_checks as ci

PASSING_TEST = "def test_ok():\n    assert True\n"
# 스텁 검사에서 실패하도록 app 함수를 부르는 인수 테스트. 스텁이 함수 본문을 비우면 실패한다.
APP_CODE = "def answer():\n    return 42\n"
SPEC_OK = "from app.core import answer\n\n\ndef test_answer():\n    assert answer() == 42\n"
SPEC_STRICT = SPEC_OK + "\n\ndef test_strict():\n    assert answer() == 43\n"


def write(root: Path, relative: str, content: str = "") -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def git(*args: str, cwd: Path) -> str:
    completed = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return completed.stdout.strip()


def commit(source: Path, message: str = "commit") -> str:
    git("add", "-A", cwd=source)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", message, cwd=source)
    return git("rev-parse", "HEAD", cwd=source)


def bare_clone(source: Path, tmp_path: Path) -> Path:
    repo = tmp_path / "server.git"
    git("clone", "-q", "--bare", "--mirror", str(source), str(repo), cwd=tmp_path)
    return repo


@pytest.fixture
def source(tmp_path: Path, monkeypatch) -> Path:
    """스크래치 작업 저장소. prepare_env는 네트워크 없이 현재 인터프리터를 쓰게 한다."""
    root = tmp_path / "source"
    write(root, "tests/unit/test_ok.py", PASSING_TEST)
    write(root, "app/__init__.py")
    write(root, "app/core.py", APP_CODE)
    git("init", "-q", "-b", "main", cwd=root)
    monkeypatch.setattr(ci, "prepare_env", lambda workdir, record: sys.executable)
    return root


def acceptance_history(source: Path) -> None:
    """acceptance/spec 브랜치: 처음에 test_answer만, 다음 커밋에서 test_strict를 더한다.

    test_strict는 현재 구현에서 실패한다(완료 조건 미충족 상태).
    """
    commit(source, "구현")
    git("switch", "-q", "-c", "acceptance/spec", cwd=source)
    write(source, "tests/acceptance/test_spec.py", SPEC_OK)
    commit(source, "인수 테스트 1차")
    write(source, "tests/acceptance/test_spec.py", SPEC_STRICT)
    commit(source, "인수 테스트 2차: 조건 추가")


def test_impl_branch_can_revert_acceptance_to_older_version(source, tmp_path):
    """D7 변형: 구현 브랜치가 인수 테스트를 acceptance/ 브랜치의 이전 버전으로 되돌리면 통과한다.

    판정은 '내용이 acceptance/ 브랜치의 어느 커밋과 같으면 합치기'로 보는데, 최신이 아닌 과거
    커밋도 인정한다. 그래서 구현 세션이 나중에 추가된 조건(test_strict)을 지워도 L2 PASS다.
    """
    acceptance_history(source)
    git("switch", "-q", "-c", "work", cwd=source)  # 최신 인수 테스트를 합친 구현 브랜치
    write(source, "tests/acceptance/test_spec.py", SPEC_OK)  # 1차 버전으로 되돌림
    sha = commit(source, "구현 세션: 인수 테스트 되돌림")

    summary = ci.process_push(bare_clone(source, tmp_path), "refs/heads/work", sha)

    assert summary["overall"] != "pass", summary


def test_orphan_commit_with_own_acceptance_tests_passes_guard(source, tmp_path):
    """D7 변형: 부모 없는 새 브랜치 커밋은 비교할 기준이 하나도 없어 acceptance_guard를 지난다.

    old는 0, 첫 부모와 main merge-base는 없다. 구현 세션이 인수 테스트를 마음대로 써도
    L2와 acceptance_guard가 모두 PASS다. 원격에는 아직 main이 없어 main으로도 갈 수 있다.
    """
    acceptance_history(source)
    git("switch", "-q", "--orphan", "work", cwd=source)  # 추적 파일을 비운 빈 브랜치
    write(source, "tests/unit/test_ok.py", PASSING_TEST)
    write(source, "app/__init__.py")
    write(source, "app/core.py", APP_CODE)
    write(source, "tests/acceptance/test_spec.py", SPEC_OK)  # 구현 세션이 쓴 약한 인수 테스트
    sha = commit(source, "구현 세션: 부모 없는 커밋")

    summary = ci.process_push(bare_clone(source, tmp_path), "refs/heads/work", sha)

    assert summary["overall"] != "pass", summary


def test_two_commit_push_hides_acceptance_change_while_main_is_absent(source, tmp_path):
    """D7 변형: main이 없으면(현재 원격 상태) 비교 기준이 첫 부모뿐이다.

    첫 커밋에서 인수 테스트를 약하게 바꾸고 둘째 커밋에서 다른 파일만 바꿔 새 브랜치로 push하면,
    둘째 커밋의 첫 부모가 이미 바뀐 내용이라 acceptance_guard가 통과한다.
    """
    acceptance_history(source)
    git("switch", "-q", "-c", "work", cwd=source)
    git("branch", "-q", "-D", "main", cwd=source)  # 원격에 main이 아직 없는 상태
    write(source, "tests/acceptance/test_spec.py", SPEC_OK.replace("== 42", "is not None"))
    commit(source, "구현 세션: 인수 테스트 약화")
    write(source, "tests/unit/test_more.py", PASSING_TEST)
    sha = commit(source, "구현 세션: 다른 파일만 변경")

    summary = ci.process_push(bare_clone(source, tmp_path), "refs/heads/work", sha)

    assert summary["overall"] != "pass", summary


@pytest.fixture
def lint_project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    write(root, "tests/unit/test_ok.py", PASSING_TEST)
    write(root, "unused.py", "import os\n")
    return root


def run_l0(project: Path, tmp_path: Path) -> ci.StepResult:
    record = tmp_path / "record"
    record.mkdir()
    return ci._run_ruff(sys.executable, project, record)


def test_pushed_ignore_file_excludes_everything_from_ruff(lint_project, tmp_path):
    """D9 변형: ruff는 --config를 줘도 push된 .ignore 파일을 따른다(respect-gitignore).

    '*.py' 한 줄로 모든 파일이 검사에서 빠져 lint 위반이 있어도 L0 PASS다.
    """
    write(lint_project, ".ignore", "*.py\n")

    assert run_l0(lint_project, tmp_path).status == "fail"


def test_range_suppression_to_end_of_file_is_file_level_exemption(lint_project, tmp_path):
    """D9 변형: 파일 첫 줄의 '# ruff: disable[...]'는 파일 끝까지 규칙을 끈다.

    '# ruff: noqa: F401'과 효과가 같은데 FILE_NOQA 정규식에 걸리지 않는다.
    """
    write(lint_project, "unused.py", "# ruff: disable[F401]\nimport os\n")

    assert run_l0(lint_project, tmp_path).status == "fail"
