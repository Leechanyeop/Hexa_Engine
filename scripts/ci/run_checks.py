"""push된 커밋에 L0(ruff), L1(단위 테스트), L2(인수 테스트)를 실행하고 결과를 기록한다.

서버 bare 저장소의 post-receive hook이 설치된 사본을 실행한다. 표준 라이브러리만 쓴다.
"""

import ast
import ctypes
import io
import json
import os
import re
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
ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "UV_PYTHON_INSTALL_DIR")
# 복사하지 않는 폴더. 특히 push된 .venv는 어떤 단계에서도 쓰지 않는다.
COPY_IGNORE = (".venv", ".git", "__pycache__", ".pytest_cache", ".ruff_cache")

# push된 코드는 Landlock 안에서 실행한다. 같은 계정이어도 저장소와 기록, 홈 폴더에 접근할 수 없다.
SYS_LANDLOCK_CREATE_RULESET = 444
SYS_LANDLOCK_ADD_RULE = 445
SYS_LANDLOCK_RESTRICT_SELF = 446
LANDLOCK_CREATE_RULESET_VERSION = 1
LANDLOCK_RULE_PATH_BENEATH = 1
PR_SET_NO_NEW_PRIVS = 38
FS_EXECUTE, FS_WRITE_FILE, FS_READ_FILE, FS_READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
FS_TRUNCATE = 1 << 14
FS_READ = FS_EXECUTE | FS_READ_FILE | FS_READ_DIR
FS_WRITE_V1 = (1 << 13) - 1  # 쓰기, 삭제, 생성 권한 전부(ABI 1)
FS_REFER = 1 << 13  # ABI 2부터
FS_FILE_ONLY = FS_EXECUTE | FS_WRITE_FILE | FS_READ_FILE | FS_TRUNCATE
SANDBOX_READ_ROOTS = (
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib32",
    "/lib64",
    "/etc",
    "/proc",
    "/sys",
    "/run/systemd/resolve",
)
SANDBOX_WRITE_ROOTS = ("/dev",)

UV_PYTHON_DIR = Path(
    os.environ.get("UV_PYTHON_INSTALL_DIR", Path.home() / ".local" / "share" / "uv" / "python")
)
UV_CACHE_DIR = Path.home() / ".cache" / "uv"

MAIN_REF = "refs/heads/main"
# 인수 테스트는 이 브랜치에서만 바꿀 수 있다 (CLAUDE.md 세션 역할).
ACCEPTANCE_REF_PREFIX = "refs/heads/acceptance/"
ACCEPTANCE_PATH = "tests/acceptance"
BRANCH_REF_PREFIX = "refs/heads/"
# authorized_keys가 키마다 aos-git-role로 고정하는 역할. SSH 클라이언트가 바꿀 수 없다.
ROLE_ENV = "AOS_PUSH_ROLE"
# 이 역할의 키는 해당 브랜치에만 push하고, 다른 키는 해당 브랜치에 push하지 못한다.
ROLE_ONLY_PREFIXES = {
    "acceptance": ACCEPTANCE_REF_PREFIX,
    "review": "refs/heads/review/",
}
GENERAL_ROLES = ("owner", "impl")

# push된 설정으로 검사 범위를 줄이지 못하도록 러너의 설정을 쓴다. pyproject.toml의 [tool.ruff]와
# 같게 유지한다.
RUFF_CONFIG = """\
line-length = 100
target-version = "py312"
extend-exclude = ["docs"]

[lint]
select = ["E", "F", "I", "UP", "B"]

[lint.per-file-ignores]
"migrations/versions/*" = ["E501"]
"""
FILE_NOQA = re.compile(r"^\s*#\s*(ruff|flake8)\s*:\s*noqa\b", re.MULTILINE | re.IGNORECASE)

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
    # 파일에 선언되어 있는데 실행 결과에 없는 테스트
    missing: list[str] = field(default_factory=list)
    message: str | None = None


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
    if path.is_symlink() or not path.exists():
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


def declared_tests(root: Path, directory: str, ignore: tuple[str, ...] = ()) -> set[str]:
    """파일을 직접 읽어 선언된 테스트를 찾는다. 수집을 건드려 테스트를 숨겨도 드러난다."""
    declared: set[str] = set()
    base = root / directory
    if not base.is_dir():
        return declared
    for path in base.rglob("*.py"):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink() or relative.startswith(ignore):
            continue
        if not (path.name.startswith("test_") or path.name.endswith("_test.py")):
            continue
        try:
            tree = ast.parse(path.read_text())
        except (SyntaxError, UnicodeDecodeError, ValueError):
            continue  # 수집 오류로 실패 처리된다.
        module = relative.removesuffix(".py").replace("/", ".")
        for node in tree.body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if node.name.startswith("test"):
                    declared.add(f"{module}::{node.name}")
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                declared.update(
                    f"{module}.{node.name}::{item.name}"
                    for item in node.body
                    if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef)
                    and item.name.startswith("test")
                )
    return declared


def _landlock_abi() -> int:
    libc = ctypes.CDLL(None, use_errno=True)
    version = libc.syscall(SYS_LANDLOCK_CREATE_RULESET, None, 0, LANDLOCK_CREATE_RULESET_VERSION)
    return max(version, 0)


class _PathRule(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def _enter_sandbox(abi: int, read: list[str], write: list[str]) -> None:
    """현재 프로세스와 자식의 파일 접근을 제한한다. 실패하면 예외로 실행 자체가 멈춘다."""
    libc = ctypes.CDLL(None, use_errno=True)
    full_write = FS_WRITE_V1 | (FS_REFER if abi >= 2 else 0) | (FS_TRUNCATE if abi >= 3 else 0)
    handled = ctypes.c_uint64(full_write | FS_READ)
    ruleset = libc.syscall(SYS_LANDLOCK_CREATE_RULESET, ctypes.byref(handled), 8, 0)
    if ruleset < 0:
        raise OSError(ctypes.get_errno(), "landlock_create_ruleset")
    for paths, access in ((read, FS_READ), (write, full_write | FS_READ)):
        for path in paths:
            try:
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            except OSError:
                continue  # 없는 경로는 허용할 것도 없다.
            allowed = access if os.path.isdir(path) else access & FS_FILE_ONLY
            rule = _PathRule(allowed, fd)
            if (
                libc.syscall(
                    SYS_LANDLOCK_ADD_RULE,
                    ruleset,
                    LANDLOCK_RULE_PATH_BENEATH,
                    ctypes.byref(rule),
                    0,
                )
                != 0
            ):
                raise OSError(ctypes.get_errno(), f"landlock_add_rule: {path}")
            os.close(fd)
    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl")
    if libc.syscall(SYS_LANDLOCK_RESTRICT_SELF, ruleset, 0) != 0:
        raise OSError(ctypes.get_errno(), "landlock_restrict_self")
    os.close(ruleset)


def _run(
    command: list[str],
    cwd: Path,
    log: Path,
    *,
    read: tuple[Path, ...] = (),
    write: tuple[Path, ...] = (),
    extra_env: dict[str, str] | None = None,
) -> int:
    abi = _landlock_abi()
    if abi < 1:
        raise RuntimeError("Landlock을 쓸 수 없어 push된 코드를 실행하지 않았습니다")
    read_paths = [*SANDBOX_READ_ROOTS, *(str(path) for path in read)]
    write_paths = [*SANDBOX_WRITE_ROOTS, *(str(path) for path in write)]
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
                preexec_fn=lambda: _enter_sandbox(abi, read_paths, write_paths),
            )
        except subprocess.TimeoutExpired:
            output.write(f"\n시간 초과: {STEP_TIMEOUT_SEC}초\n")
            return -1
    return completed.returncode


def _interpreter_roots(python: str) -> tuple[Path, ...]:
    """가상 환경과 그 기반 인터프리터, uv."""
    path = Path(python)
    uv = shutil.which("uv")
    roots = (path.parent.parent, path.resolve().parent.parent, UV_PYTHON_DIR)
    return (*roots, Path(uv).resolve()) if uv else roots


def _run_pushed(
    command: list[str],
    python: str,
    cwd: Path,
    scratch: Path,
    log: Path,
    extra_env: dict[str, str] | None = None,
) -> int:
    """push된 코드를 실행한다. cwd와 scratch에만 쓸 수 있고 HOME도 scratch다."""
    return _run(
        command,
        cwd,
        log,
        read=_interpreter_roots(python),
        write=(cwd, scratch),
        extra_env={
            "HOME": str(scratch),
            "TMPDIR": str(scratch),
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "UV_PYTHON_INSTALL_DIR": str(UV_PYTHON_DIR),
            **(extra_env or {}),
        },
    )


def _copy_tree(source: Path, destination: Path) -> None:
    shutil.copytree(source, destination, symlinks=True, ignore=shutil.ignore_patterns(*COPY_IGNORE))


def _pytest_command(
    python: str, cwd: Path, scratch: Path, targets: list[str], confcut: str, junit: Path
) -> list[str]:
    """push된 pytest 설정(addopts 등)과 confcut 위의 conftest를 쓰지 않는다."""
    ini = scratch / "pytest.ini"
    ini.write_text(f"[pytest]\npythonpath = {cwd}\n")
    return [
        python,
        "-P",
        "-m",
        "pytest",
        *targets,
        "-q",
        "-c",
        str(ini),
        f"--rootdir={cwd}",
        f"--confcutdir={cwd / confcut}",
        f"--junitxml={junit}",
    ]


def _save_junit(junit: Path, destination: Path) -> None:
    if junit.is_file() and not junit.is_symlink():
        shutil.copyfile(junit, destination)


def _run_pytest(
    level: str,
    name: str,
    targets: list[str],
    declared: set[str],
    confcut: str,
    python: str,
    workdir: Path,
    record_dir: Path,
) -> StepResult:
    junit = record_dir / f"{name}.xml"
    with tempfile.TemporaryDirectory(prefix="aos-ci-step-") as tmp:
        # 앞 단계의 테스트가 파일을 바꿨어도 영향받지 않도록 단계마다 새로 복사한다.
        cwd, scratch = Path(tmp) / "src", Path(tmp) / "scratch"
        _copy_tree(workdir, cwd)
        scratch.mkdir()
        step_junit = scratch / "junit.xml"
        command = _pytest_command(python, cwd, scratch, targets, confcut, step_junit)
        exit_code = _run_pushed(command, python, cwd, scratch, record_dir / f"{name}.log")
        _save_junit(step_junit, junit)
    counts = junit_counts(junit)
    outcomes = {test.split("[", 1)[0] for test in junit_outcomes(junit)}
    missing = sorted(declared - outcomes)
    # 수집된 테스트가 0개인 경우(종료 코드 5)도 실패다. 비어 있는 인수 테스트는 호출 전에 걸러진다.
    # 종료 코드는 push된 코드가 바꿀 수 있으므로 결과 파일과 대조한다. 통과가 한 건도 없으면
    # 실제로 검증한 것이 없으므로 통과가 아니다.
    passed = exit_code == 0 and counts["failed"] == 0 and counts["passed"] > 0 and not missing
    return StepResult(
        level=level,
        name=name,
        status="pass" if passed else "fail",
        exit_code=exit_code,
        log=f"{name}.log",
        missing=missing,
        **counts,
    )


def _files_with_noqa_exemption(root: Path) -> list[str]:
    """파일 전체를 검사에서 빼는 주석이 있는 파일. 줄 단위 noqa는 허용한다."""
    found = []
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink() or any(part in COPY_IGNORE for part in path.parts):
            continue
        try:
            if FILE_NOQA.search(path.read_text()):
                found.append(relative)
        except (OSError, UnicodeDecodeError):
            continue
    return found


def _run_ruff(python: str, workdir: Path, record_dir: Path) -> StepResult:
    with tempfile.TemporaryDirectory(prefix="aos-ci-step-") as tmp:
        cwd, scratch = Path(tmp) / "src", Path(tmp) / "scratch"
        _copy_tree(workdir, cwd)
        scratch.mkdir()
        config = scratch / "ruff.toml"
        config.write_text(RUFF_CONFIG)
        exit_code = _run_pushed(
            [python, "-P", "-m", "ruff", "check", "--config", str(config), "."],
            python,
            cwd,
            scratch,
            record_dir / "ruff.log",
        )
    exempted = _files_with_noqa_exemption(workdir)
    return StepResult(
        level="L0",
        name="ruff",
        status="pass" if exit_code == 0 and not exempted else "fail",
        exit_code=exit_code,
        log="ruff.log",
        message=f"파일 단위 noqa 금지: {', '.join(exempted)}" if exempted else None,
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
        # 러너는 격리 밖에서 실행되므로 심볼릭 링크를 따라 쓰면 저장소 밖 파일을 바꾸게 된다.
        if relative.startswith(STUB_KEEP_DIRS) or path.is_symlink():
            continue
        tree = _Stubber(relative, keep).visit(ast.parse(path.read_text()))
        path.write_text(ast.unparse(tree))


def _surviving_tests(
    root: Path, name: str, python: str, record_dir: Path, scratch: Path
) -> set[str]:
    """스텁에서 실패하지 않은 테스트. 건너뜀과 xfail도 스텁을 잡아내지 못한 것으로 본다."""
    junit = record_dir / f"{name}.xml"
    step_junit = scratch / f"{name}.xml"
    command = _pytest_command(
        python, root, scratch, ["tests/acceptance"], "tests/acceptance", step_junit
    )
    command.append("--continue-on-collection-errors")
    exit_code = _run_pushed(command, python, root, scratch, record_dir / f"{name}.log")
    _save_junit(step_junit, junit)
    if exit_code not in (0, 1) or not junit.exists():
        raise RuntimeError(f"스텁 검사 실패: {name} 종료 코드 {exit_code}")
    return {test for test, outcome in junit_outcomes(junit).items() if outcome != "failed"}


def run_stub_check(
    workdir: Path, record_dir: Path, python: str, passed: set[str]
) -> tuple[list[str], list[str]]:
    """실제 구현에서 통과한 테스트 중 두 스텁 모두에서 실패하지 않은 테스트를 찾는다.

    앱 스텁은 동작만 비우고 시작과 마이그레이션은 유지해 API 테스트를 가려내고,
    마이그레이션 스텁은 앱을 유지한 채 스키마 생성만 비워 스키마 테스트를 가려낸다.
    """
    with tempfile.TemporaryDirectory(prefix="aos-ci-stub-") as tmp:
        app_stub = Path(tmp) / "app_stub"
        _copy_tree(workdir, app_stub)
        migration_stub = Path(tmp) / "migration_stub"
        _copy_tree(workdir, migration_stub)
        scratch = Path(tmp) / "scratch"
        scratch.mkdir()

        trace = scratch / "startup.json"
        exit_code = _run_pushed(
            [python, "-P", "-c", TRACE_STARTUP, str(app_stub), str(trace)],
            python,
            app_stub,
            scratch,
            record_dir / "stub_trace.log",
            {"DATABASE_URL": f"sqlite:///{scratch}/trace.db"},
        )
        if exit_code != 0:
            raise RuntimeError(f"스텁 검사 실패: 시작 함수 추적 종료 코드 {exit_code}")
        keep = {(path, line) for path, line in json.loads(trace.read_text())}

        if (app_stub / "app").is_dir():
            stub_functions(app_stub, "app", keep)
        survived = _surviving_tests(app_stub, "stub_app", python, record_dir, scratch)
        if (migration_stub / "migrations" / "versions").is_dir():
            stub_functions(migration_stub, "migrations/versions", set())
        survived &= _surviving_tests(migration_stub, "stub_migrations", python, record_dir, scratch)

    kept = sorted(f"{path}:{line}" for path, line in keep if path.startswith("app/"))
    return sorted(passed & survived), kept


def run_checks(workdir: Path, record_dir: Path, python: str) -> list[StepResult]:
    steps = [
        _run_ruff(python, workdir, record_dir),
        _run_pytest(
            "L1",
            "unit",
            ["tests", "--ignore=tests/acceptance", "--ignore=tests/review"],
            declared_tests(workdir, "tests", ("tests/acceptance/", "tests/review/")),
            "tests",
            python,
            workdir,
            record_dir,
        ),
    ]
    if has_acceptance_tests(workdir):
        acceptance = _run_pytest(
            "L2",
            "acceptance",
            ["tests/acceptance"],
            declared_tests(workdir, "tests/acceptance"),
            "tests/acceptance",
            python,
            workdir,
            record_dir,
        )
        if acceptance.passed:
            outcomes = junit_outcomes(record_dir / "acceptance.xml")
            passed = {test for test, outcome in outcomes.items() if outcome == "passed"}
            acceptance.no_power, acceptance.stub_kept = run_stub_check(
                workdir, record_dir, python, passed
            )
            if acceptance.no_power and acceptance.status == "pass":
                acceptance.status = "no_power"
        if acceptance.skipped or acceptance.xfailed:
            # 인수 테스트의 skip과 xfail은 사용자 승인이 필요하다. 승인 경로가 없으므로 실패다.
            acceptance.status = "fail"
            acceptance.message = "인수 테스트에 건너뜀 또는 xfail이 있습니다"
        steps.append(acceptance)
    else:
        steps.append(StepResult(level="L2", name="acceptance", status="empty"))
    return steps


def overall_status(steps: list[StepResult]) -> str:
    return "pass" if all(step.status in ("pass", "empty") for step in steps) else "fail"


def export_commit(repo: Path, sha: str, destination: Path) -> None:
    # info/attributes가 커밋 안의 .gitattributes보다 우선한다. 파일이 빠지거나 바뀌지 않게 한다.
    (repo / "info").mkdir(exist_ok=True)
    (repo / "info" / "attributes").write_text("* -export-ignore -export-subst\n")
    archive = subprocess.run(
        ["git", "--git-dir", str(repo), "archive", "--format=tar", sha],
        env=clean_env(),
        check=True,
        capture_output=True,
    )
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(destination, filter="data")


def _git(repo: Path, *args: str) -> str | None:
    completed = subprocess.run(
        ["git", "--git-dir", str(repo), *args], env=clean_env(), capture_output=True, text=True
    )
    return completed.stdout.strip() if completed.returncode == 0 else None


def _acceptance_tree(repo: Path, commit: str) -> str | None:
    return _git(repo, "rev-parse", "--verify", "-q", f"{commit}:{ACCEPTANCE_PATH}")


def check_acceptance_unchanged(repo: Path, ref: str, sha: str, old: str | None) -> str | None:
    """acceptance/ 브랜치 밖에서 인수 테스트가 바뀌었으면 이유를 돌려준다.

    합치기를 허용하기 위해, acceptance/ 브랜치의 어느 커밋에 있던 폴더 내용과 같으면 통과시킨다.
    """
    if ref.startswith(ACCEPTANCE_REF_PREFIX):
        return None
    bases = [old] if old and old != ZERO_SHA else []
    bases.append(_git(repo, "rev-parse", "--verify", "-q", f"{sha}^1"))
    bases.append(_git(repo, "merge-base", MAIN_REF, sha))
    tree = _acceptance_tree(repo, sha)
    changed = [
        base for base in bases if base and base != sha and _acceptance_tree(repo, base) != tree
    ]
    if not changed:
        return None
    if tree:
        commits = _git(repo, "log", "--branches=acceptance/*", "--format=%H", "--", ACCEPTANCE_PATH)
        if any(_acceptance_tree(repo, commit) == tree for commit in (commits or "").split()):
            return None
    return (
        f"{ACCEPTANCE_PATH}가 {changed[0][:12]} 대비 바뀌었습니다 (acceptance/ 브랜치에서만 가능)"
    )


def prepare_env(workdir: Path, record_dir: Path) -> str:
    # venv는 커밋 밖 새 경로에 만든다. push된 .venv나 공유 인터프리터에 설치되지 않는다.
    venv = workdir.parent / "venv"
    venv.mkdir()
    UV_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    uv = shutil.which("uv")
    exit_code = _run(
        ["uv", "sync", "--frozen", "--no-config", "--python", "3.12"],
        workdir,
        record_dir / "sync.log",
        read=(workdir, *([Path(uv).resolve()] if uv else []), UV_PYTHON_DIR),
        write=(venv, UV_CACHE_DIR),
        extra_env={"UV_PROJECT_ENVIRONMENT": str(venv), "UV_PYTHON_DOWNLOADS": "never"},
    )
    if exit_code != 0:
        raise RuntimeError(f"uv sync 실패 (종료 코드 {exit_code})")
    return str(venv / "bin" / "python")


def process_push(repo: Path, ref: str, sha: str, old: str | None = None) -> dict:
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
            workdir = Path(tmp) / "src"
            workdir.mkdir()
            export_commit(repo, sha, workdir)
            steps = run_checks(workdir, record_dir, prepare_env(workdir, record_dir))
        problem = check_acceptance_unchanged(repo, ref, sha, old)
        if problem:
            steps.append(
                StepResult(level="L2", name="acceptance_guard", status="fail", message=problem)
            )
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


def commits_from_push(repo: Path, lines: list[str]) -> list[tuple[str, str, str]]:
    """post-receive 입력에서 (ref, sha, 이전 sha)를 뽑는다. ref 삭제와 커밋이 아닌 태그는 뺀다."""
    commits = []
    for line in lines:
        old, new, ref = line.split()
        if new == ZERO_SHA:
            continue
        resolved = _git(repo, "rev-parse", "--verify", "-q", f"{new}^{{commit}}")
        if resolved:
            commits.append((ref, resolved, old))
    return commits


def _latest_record(repo: Path, sha: str) -> dict | None:
    history = repo / "ci" / "history.jsonl"
    if not history.exists():
        return None
    latest = None
    for line in history.read_text().splitlines():
        record = json.loads(line)
        if record.get("sha") == sha:
            latest = record
    return latest


def _l2_missing(record: dict) -> bool:
    """인수 테스트가 실행되지 않은 기록인가. L2 단계가 없는 기록도 실행되지 않은 것으로 본다."""
    steps = [
        step
        for step in record.get("steps", [])
        if step.get("level") == "L2" and step.get("name") != "acceptance_guard"
    ]
    return not steps or any(step.get("status") == "empty" for step in steps)


def _approvals(repo: Path, sha: str) -> list[dict]:
    path = repo / "ci" / "approvals.jsonl"
    if not path.exists():
        return []
    records = [json.loads(line) for line in path.read_text().splitlines()]
    return [record for record in records if record["sha"] == sha]


def _role_ref_problem(role: str | None, ref: str) -> str | None:
    if role in ROLE_ONLY_PREFIXES:
        prefix = ROLE_ONLY_PREFIXES[role]
        return None if ref.startswith(prefix) else f"{role} 키는 {prefix}*에만 push할 수 있습니다"
    if role not in GENERAL_ROLES:
        return f"역할이 지정되지 않은 push입니다 (역할: {role})"
    if not ref.startswith(BRANCH_REF_PREFIX):
        return f"{role} 키는 브랜치에만 push할 수 있습니다"
    for only_role, prefix in ROLE_ONLY_PREFIXES.items():
        if ref.startswith(prefix):
            return f"{prefix}*에는 {only_role} 키만 push할 수 있습니다"
    return None


def check_push_role(role: str | None, lines: list[str]) -> list[str]:
    """이 역할의 키가 push할 수 없는 ref의 이유. 역할이 없으면 모두 거부한다."""
    problems = []
    for line in lines:
        _old, _new, ref = line.split()
        problem = _role_ref_problem(role, ref)
        if problem:
            problems.append(f"{ref}: {problem}")
    return problems


def check_main_push(repo: Path, lines: list[str]) -> list[str]:
    """main으로 가는 push를 받으면 안 되는 이유. PASS 기록과 사용자 승인이 모두 있어야 한다."""
    problems = []
    for line in lines:
        _old, new, ref = line.split()
        if ref != MAIN_REF or new == ZERO_SHA:
            continue
        record = _latest_record(repo, new)
        status = record.get("overall") if record else None
        if status != "pass":
            problems.append(f"{new[:12]}: CI PASS 기록이 없습니다 (최근 결과: {status})")
        approvals = _approvals(repo, new)
        if not approvals:
            problems.append(f"{new[:12]}: 사용자 승인 표시가 없습니다")
        elif (
            record
            and _l2_missing(record)
            and not any(approval.get("no_l2_reason") for approval in approvals)
        ):
            problems.append(f"{new[:12]}: L2 없음을 승인한 이유(--no-l2)가 없습니다")
    return problems


def approve(repo: Path, sha: str, no_l2_reason: str | None = None) -> str | None:
    """승인 표시를 남긴다. 승인할 수 없으면 이유를 돌려준다.

    PASS 기록이 없으면 거부한다. L2가 실행되지 않았으면 no_l2_reason이 있을 때만 승인한다.
    """
    latest = _latest_record(repo, sha)
    status = latest.get("overall") if latest else None
    if status != "pass":
        return f"{sha[:12]}: CI PASS 기록이 없어 승인할 수 없습니다 (최근 결과: {status})"
    reason = no_l2_reason.strip() if no_l2_reason is not None else None
    if _l2_missing(latest):
        if not reason:
            return f'{sha[:12]}: L2가 없습니다. 그래도 승인하려면 --no-l2 "이유"를 주세요'
    elif no_l2_reason is not None:
        return f"{sha[:12]}: L2가 실행된 커밋에는 --no-l2를 쓸 수 없습니다"
    record = {
        "sha": sha,
        "approved_at": datetime.now(UTC).isoformat(),
        "by": os.environ.get("SUDO_USER") or os.environ.get("USER"),
    }
    if reason:
        record["no_l2_reason"] = reason
    with (repo / "ci" / "approvals.jsonl").open("a") as approvals:
        approvals.write(json.dumps(record, ensure_ascii=False) + "\n")
    return None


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
        if step["name"] == "acceptance_guard":
            detail = step["message"]
        elif step.get("message"):
            detail = f"{detail} ({step['message']})"
        lines.append(f"  {step['level']} {step['name']:<10} {step['status']:<5} {detail}")
        if step["no_power"]:
            count = len(step["no_power"])
            lines.append(f"     검증력 없음 {count}개 (스텁에서도 통과, L2 통과로 인정 안 함)")
            lines.extend(f"       {test}" for test in step["no_power"][:10])
        if step.get("missing"):
            lines.append(f"     선언됐지만 실행되지 않음 {len(step['missing'])}개")
            lines.extend(f"       {test}" for test in step["missing"][:10])
    lines.append(f"  기록: {summary['record_dir']}")
    return "\n".join(lines)


def main() -> int:
    args = sys.argv[1:]
    if args[0] == "--pre-receive":
        lines = sys.stdin.read().splitlines()
        problems = check_push_role(os.environ.get(ROLE_ENV), lines)
        problems += check_main_push(Path(args[1]).resolve(), lines)
        for problem in problems:
            print(f"[CI] push 거부: {problem}", flush=True)
        return 1 if problems else 0
    if args[0] == "--approve":
        # hooks/approve가 인자 형식을 확인한다: <sha> [--no-l2 <이유>]
        problem = approve(Path(args[1]).resolve(), args[2], args[4] if len(args) > 4 else None)
        print(f"[CI] 승인 거부: {problem}" if problem else f"[CI] 승인 표시: {args[2]}", flush=True)
        return 1 if problem else 0
    repo = Path(args[0]).resolve()
    for ref, sha, old in commits_from_push(repo, sys.stdin.read().splitlines()):
        print(f"[CI] {ref} {sha[:12]} 실행 중...", flush=True)
        print(format_summary(process_push(repo, ref, sha, old)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
