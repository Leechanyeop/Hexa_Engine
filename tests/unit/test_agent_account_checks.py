"""setup_agent_account.sh의 권한 확인 구간을 가짜 명령으로 실행해 판정을 확인한다.

계정, 그룹, 소켓을 실제로 만들거나 접속하지 않는다.
"""

import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "setup_agent_account.sh"


def checks_section() -> str:
    match = re.search(r"^# >>> 권한 확인.*?^# <<< 권한 확인$", SCRIPT.read_text(), re.M | re.S)
    assert match, "권한 확인 구간 표시가 없습니다"
    return match.group(0)


def stub(folder: Path, name: str, body: str) -> None:
    path = folder / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def run_checks(
    tmp_path: Path,
    *,
    groups: str = "agent",
    known_groups: tuple[str, ...] = ("lxd", "docker", "sudo", "adm"),
    socket_stat: str = "root docker 660",
    socket_mode_text: str = "srw-rw----",
    socket_exists: bool = True,
    agent_runs: bool = True,
    agent_commands_succeed: bool = False,
    create_targets: bool = True,
) -> subprocess.CompletedProcess:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    known = " ".join(known_groups)
    stub(
        bin_dir,
        "id",
        f"""case "$1" in
    -nG) echo "{groups}" ;;
    *) echo "uid=1001(agent) gid=1001(agent) groups={groups}" ;;
esac""",
    )
    stub(bin_dir, "getent", f'case " {known} " in *" $2 "*) exit 0 ;; *) exit 2 ;; esac')
    stub(bin_dir, "stat", f'echo "{socket_stat}"')
    stub(bin_dir, "ls", f'echo "{socket_mode_text} 1 root docker 0 Oct  6 01:25 $2"')
    stub(bin_dir, "sudo", 'echo "User agent is not allowed to run sudo"')
    stub(bin_dir, "passwd", 'echo "agent L 2026-11-05"')
    stub(bin_dir, "ss", "exit 0")

    home, work, repo, git_home = (tmp_path / n for n in ("home", "work", "repo", "git"))
    authorized = git_home / ".ssh" / "authorized_keys"
    socket = tmp_path / "docker.sock"
    runner = tmp_path / "lib" / "sandbox_session.py"
    if socket_exists:
        socket.touch()
    if create_targets:
        for path in (
            home / ".ssh" / "aos_git_ed25519",
            work / ".env",
            authorized,
            repo / "hooks" / "run_checks.py",
            repo / "ci" / "history.jsonl",
            git_home / "git-shell-commands" / "aos-git-role",
            runner,
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

    # as_agent만 바꾼다. 실행되는 판정 코드는 스크립트의 구간 그대로다.
    run_true = "return 0" if agent_runs else "return 1"
    run_other = "return 0" if agent_commands_succeed else "return 1"
    script = f"""set -eu
agent=agent
owner=blackhood
owner_home='{home}'
work='{work}'
repo='{repo}'
git_home='{git_home}'
authorized='{authorized}'
docker_socket='{socket}'
session_runner='{runner}'
as_agent() {{ if [ "$1" = true ]; then {run_true}; else {run_other}; fi; }}
{checks_section()}
echo "failures=$failures not_applicable=$not_applicable"
"""
    return subprocess.run(
        ["sh", "-c", script],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "LC_ALL": "C.UTF-8"},
        capture_output=True,
        text=True,
        check=False,
    )


def counts(completed: subprocess.CompletedProcess) -> tuple[int, int]:
    assert completed.returncode == 0, completed.stderr
    match = re.search(r"failures=(\d+) not_applicable=(\d+)", completed.stdout)
    assert match, completed.stdout
    return int(match.group(1)), int(match.group(2))


def line_with(completed: subprocess.CompletedProcess, text: str) -> str:
    lines = [line for line in completed.stdout.splitlines() if text in line]
    assert len(lines) == 1, completed.stdout
    return lines[0]


def test_clean_agent_passes_with_nothing_skipped(tmp_path):
    completed = run_checks(tmp_path)
    assert counts(completed) == (0, 0)
    assert "uid=1001(agent)" in completed.stdout


@pytest.mark.parametrize("group", ["lxd", "docker", "sudo", "adm"])
def test_membership_in_a_privileged_group_fails(tmp_path, group):
    completed = run_checks(tmp_path, groups=f"agent {group}")
    assert f"[실패] agent가 {group} 그룹에 있음" in completed.stdout
    assert counts(completed)[0] >= 1


def test_group_name_is_matched_whole(tmp_path):
    """다른 그룹 이름의 일부가 같다고 그 그룹의 구성원으로 판정하지 않는다."""
    completed = run_checks(tmp_path, groups="agent docker-users")
    assert "[확인] agent가 docker 그룹에 없음" in completed.stdout


def test_group_missing_from_the_system_is_not_confirmed(tmp_path):
    completed = run_checks(tmp_path, known_groups=("docker", "sudo", "adm"))
    assert "[해당 없음] agent가 lxd 그룹에 없음" in completed.stdout
    assert "[확인] agent가 lxd" not in completed.stdout
    assert counts(completed) == (0, 1)


def test_missing_socket_is_not_confirmed(tmp_path):
    completed = run_checks(tmp_path, socket_exists=False)
    assert "[해당 없음]" in line_with(completed, "docker.sock")
    assert counts(completed) == (0, 1)


@pytest.mark.parametrize(
    ("groups", "socket_stat", "closed"),
    [
        ("agent", "root docker 660", True),
        ("agent", "root root 600", True),
        ("agent", "root docker 1660", True),
        ("agent", "root docker 661", True),
        ("agent docker", "root docker 660", False),
        ("agent docker", "root docker 640", False),
        ("agent docker", "root docker 600", True),
        ("agent", "root docker 666", False),
        ("agent", "root docker 664", False),
        ("agent", "agent docker 600", False),
        ("agent", "agent docker 060", True),
    ],
)
def test_socket_verdict_follows_owner_group_and_mode(tmp_path, groups, socket_stat, closed):
    completed = run_checks(tmp_path, groups=groups, socket_stat=socket_stat)
    line = line_with(completed, "docker.sock")
    assert ("[확인]" if closed else "[실패]") in line
    assert socket_stat.split()[2] in line


def test_socket_with_acl_is_not_confirmed(tmp_path):
    completed = run_checks(tmp_path, socket_mode_text="srw-rw----+")
    assert "[실패]" in line_with(completed, "ACL")
    assert counts(completed)[0] == 1


def test_missing_targets_are_not_confirmed(tmp_path):
    completed = run_checks(tmp_path, create_targets=False)
    for label in ("blackhood의 .env 읽기", "러너 수정", "CI 기록 수정", "역할 고정 명령 수정"):
        assert "[해당 없음]" in line_with(completed, label)
    assert counts(completed)[0] == 0


def test_targets_that_exist_fail_when_agent_can_reach_them(tmp_path):
    completed = run_checks(tmp_path, agent_commands_succeed=True)
    for label in ("blackhood의 .env 읽기", "러너 수정", "승인 파일 작성", "sudo -n true"):
        assert "[실패]" in line_with(completed, label)


def test_ci_files_that_do_not_exist_yet_are_still_checked(tmp_path):
    """history.jsonl이나 approvals.jsonl이 아직 없어도 agent가 만들 수 있으면 실패다."""
    first = run_checks(tmp_path, agent_commands_succeed=True)
    assert "[실패]" in line_with(first, "승인 파일 작성")
    assert not (tmp_path / "repo" / "ci" / "approvals.jsonl").exists()


def test_agent_that_cannot_run_anything_fails_the_premise(tmp_path):
    completed = run_checks(tmp_path, agent_runs=False)
    assert "[실패] agent로 명령 실행 가능" in completed.stdout
    assert counts(completed)[0] == 1


def test_unknown_agent_stops_instead_of_judging_empty_groups(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub(bin_dir, "id", "exit 1")
    script = f"set -eu\nagent=agent\nowner=o\n{checks_section()}\necho 끝까지 실행됨\n"
    completed = subprocess.run(
        ["sh", "-c", script],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "LC_ALL": "C.UTF-8"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode != 0
    assert "끝까지 실행됨" not in completed.stdout
    assert "[확인]" not in completed.stdout
