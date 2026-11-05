"""리뷰·공격 실험 세션을 Landlock 안에서 시작한다.

쓰기는 독립 clone과 세션 임시 폴더, Claude Code와 uv의 캐시 폴더로 제한한다. 사용 예:
    python3 scripts/ci/sandbox_session.py --clone ~/aos-review -- claude
"""

import argparse
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import run_checks as ci  # noqa: E402


def sandbox_paths(clone: Path, scratch: Path, command: str) -> tuple[list[str], list[str]]:
    home = Path.home()
    binary = shutil.which(command)
    read = [
        *ci.SANDBOX_READ_ROOTS,
        str(clone),
        str(home / ".local" / "bin"),
        str(home / ".local" / "share" / "uv"),
        str(home / ".local" / "share" / "claude"),
        # push에 쓰는 전용 키만 읽는다. 다른 키와 홈의 나머지는 읽지 못한다.
        str(home / ".ssh" / "aos_git_ed25519"),
        str(home / ".ssh" / "aos_git_ed25519.pub"),
        str(home / ".ssh" / "known_hosts"),
        str(home / ".ssh" / "config"),
        "/usr/local",
    ]
    if binary:
        # nvm처럼 명령이 설치 폴더의 bin/에 있으면 그 설치 폴더 전체가 필요하다.
        read.append(str(Path(binary).parent.parent))
    write = [
        *ci.SANDBOX_WRITE_ROOTS,
        str(clone),
        str(scratch),
        str(home / ".claude"),
        str(home / ".claude.json"),
        str(home / ".cache" / "uv"),
        str(home / ".cache" / "claude"),
        f"/tmp/claude-{os.getuid()}",
    ]
    return read, write


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clone", type=Path, required=True, help="세션이 쓸 독립 clone")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- 뒤에 실행할 명령")
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    clone = args.clone.resolve()
    if not command:
        parser.error("실행할 명령이 없습니다")
    if not (clone / ".git").is_dir():
        parser.error(f"{clone}은 독립 clone이 아닙니다 (worktree는 원본 .git에 쓰게 됩니다)")
    abi = ci._landlock_abi()
    if abi < 1:
        print("Landlock을 쓸 수 없어 세션을 시작하지 않았습니다", file=sys.stderr)
        return 1

    scratch = Path(tempfile.mkdtemp(prefix="aos-session-"))
    read, write = sandbox_paths(clone, scratch, command[0])
    os.environ["TMPDIR"] = str(scratch)
    os.chdir(clone)
    ci._enter_sandbox(abi, read, write)
    os.execvp(command[0], command)


if __name__ == "__main__":
    sys.exit(main())
