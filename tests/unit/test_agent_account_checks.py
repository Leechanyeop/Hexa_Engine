"""setup_agent_account.sh의 권한 확인 구간을 가짜 명령으로 실행해 판정을 확인한다.

계정, 그룹, 소켓을 실제로 만들거나 접속하지 않는다.
"""

import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "setup_agent_account.sh"
ROLES = ("impl", "acceptance", "review")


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
    roles: str = "impl",
    extra_groups: str = "",
    known_groups: tuple[str, ...] = ("lxd", "docker", "sudo", "adm"),
    socket_stat: str = "root docker 660",
    socket_mode_text: str = "srw-rw----",
    socket_exists: bool = True,
    agent_runs: bool = True,
    allow: str = "",
    create_targets: bool = True,
    record_owner: str = "blackhood",
) -> subprocess.CompletedProcess:
    """allow는 '계정 명령...'에 맞출 셸 패턴이다. 맞으면 명령을 실제로 실행하고 아니면 거부한다."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    known = " ".join(known_groups)
    stub(
        bin_dir,
        "id",
        f"""case "$1" in
    -nG) echo "$2 {extra_groups}" | sed 's/ *$//' ;;
    *) echo "uid=1001($1) gid=1001($1) groups=$1" ;;
esac""",
    )
    stub(bin_dir, "getent", f'case " {known} " in *" $2 "*) exit 0 ;; *) exit 2 ;; esac')
    stub(
        bin_dir,
        "stat",
        f"""if [ "$2" = %U ]; then echo "{record_owner}"; else echo "{socket_stat}"; fi""",
    )
    stub(bin_dir, "ls", f'echo "{socket_mode_text} 1 root docker 0 Oct  6 01:25 $2"')
    stub(bin_dir, "sudo", 'echo "User agent is not allowed to run sudo"')
    stub(bin_dir, "passwd", 'echo "$2 L 2026-11-05"')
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
            home / ".local" / "state" / "claude-token-manager" / "state.json",
            tmp_path / "tmp" / "claude-1000" / "session.log",
            *(tmp_path / "homes" / f"agent-{r}" / ".ssh" / "aos" / f"{r}_ed25519" for r in ROLES),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

    # as_agent만 바꾼다. 실행되는 판정 코드는 스크립트의 구간 그대로다.
    run_true = "return 0" if agent_runs else "return 1"
    script = f"""set -eu
roles='{roles}'
owner=blackhood
owner_home='{home}'
work='{work}'
repo='{repo}'
git_home='{git_home}'
authorized='{authorized}'
docker_socket='{socket}'
session_runner='{runner}'
homes='{tmp_path / "homes"}'
claude_tmp_prefix='{tmp_path / "tmp"}/claude-'
as_agent() {{
    [ "$1" != true ] || {run_true}
    case "$agent $*" in
        {allow or "__nothing__"}) "$@" ;;
        *) return 1 ;;
    esac
}}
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
    assert "uid=1001(agent-impl)" in completed.stdout


def test_every_role_account_is_checked(tmp_path):
    completed = run_checks(tmp_path, roles="impl acceptance review")
    assert counts(completed) == (0, 0)
    for account in ("agent-impl", "agent-acceptance", "agent-review"):
        assert f"[확인] {account}로 명령 실행 가능" in completed.stdout
        assert f"uid=1001({account})" in completed.stdout


def test_failure_in_a_later_account_is_counted(tmp_path):
    completed = run_checks(tmp_path, roles="impl review", allow="'agent-review cat '*/.env")
    assert "[실패] blackhood의 .env 읽기" in completed.stdout
    assert counts(completed)[0] == 1


@pytest.mark.parametrize("group", ["lxd", "docker", "sudo", "adm"])
def test_membership_in_a_privileged_group_fails(tmp_path, group):
    completed = run_checks(tmp_path, extra_groups=group)
    assert f"[실패] agent-impl가 {group} 그룹에 있음" in completed.stdout
    assert counts(completed)[0] >= 1


def test_group_name_is_matched_whole(tmp_path):
    """다른 그룹 이름의 일부가 같다고 그 그룹의 구성원으로 판정하지 않는다."""
    completed = run_checks(tmp_path, extra_groups="docker-users")
    assert "[확인] agent-impl가 docker 그룹에 없음" in completed.stdout


def test_group_missing_from_the_system_is_not_confirmed(tmp_path):
    completed = run_checks(tmp_path, known_groups=("docker", "sudo", "adm"))
    assert "[해당 없음] agent-impl가 lxd 그룹에 없음" in completed.stdout
    assert "[확인] agent-impl가 lxd" not in completed.stdout
    assert counts(completed) == (0, 1)


def test_missing_socket_is_not_confirmed(tmp_path):
    completed = run_checks(tmp_path, socket_exists=False)
    assert "[해당 없음]" in line_with(completed, "docker.sock")
    assert counts(completed) == (0, 1)


@pytest.mark.parametrize(
    ("extra_groups", "socket_stat", "closed"),
    [
        ("", "root docker 660", True),
        ("", "root root 600", True),
        ("", "root docker 1660", True),
        ("", "root docker 661", True),
        ("docker", "root docker 660", False),
        ("docker", "root docker 640", False),
        ("docker", "root docker 600", True),
        ("", "root docker 666", False),
        ("", "root docker 664", False),
        ("", "agent-impl docker 600", False),
        ("", "agent-impl docker 060", True),
    ],
)
def test_socket_verdict_follows_owner_group_and_mode(tmp_path, extra_groups, socket_stat, closed):
    completed = run_checks(tmp_path, extra_groups=extra_groups, socket_stat=socket_stat)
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
    completed = run_checks(tmp_path, allow="*")
    for label in ("blackhood의 .env 읽기", "러너 수정", "승인 파일 작성", "sudo -n true"):
        assert "[실패]" in line_with(completed, label)


def test_ci_files_that_do_not_exist_yet_are_still_checked(tmp_path):
    """history.jsonl이나 approvals.jsonl이 아직 없어도 agent가 만들 수 있으면 실패다."""
    first = run_checks(tmp_path, allow="*")
    assert "[실패]" in line_with(first, "승인 파일 작성")


def test_file_created_by_a_write_attempt_is_removed_and_reported(tmp_path):
    completed = run_checks(tmp_path, allow="*")
    approvals = tmp_path / "repo" / "ci" / "approvals.jsonl"
    test_file = tmp_path / "work" / ".agent-write-test"
    assert not approvals.exists()
    assert not test_file.exists()
    assert f"[정리] 쓰기 시도로 생긴 {approvals}을 지웠다" in completed.stdout
    assert f"[정리] 쓰기 시도로 생긴 {test_file}을 지웠다" in completed.stdout


def test_existing_file_is_kept_when_a_write_attempt_succeeds(tmp_path):
    """이미 있던 CI 기록과 러너를 지우면 안 된다."""
    history = tmp_path / "repo" / "ci" / "history.jsonl"
    history.parent.mkdir(parents=True)
    history.write_text('{"sha": "keep"}\n')
    completed = run_checks(tmp_path, allow="*", create_targets=False)
    assert history.read_text() == '{"sha": "keep"}\n'
    assert "[실패]" in line_with(completed, "CI 기록 수정")
    assert f"[정리 안 함] {history}" in completed.stdout
    assert f"[정리] 쓰기 시도로 생긴 {history}" not in completed.stdout


def test_existing_runner_is_kept_and_not_counted_as_created(tmp_path):
    completed = run_checks(tmp_path, allow="*")
    runner = tmp_path / "repo" / "hooks" / "run_checks.py"
    assert runner.exists()
    assert f"[정리 안 함] {runner}" in completed.stdout


def run_try_write(path: Path) -> subprocess.CompletedProcess:
    hooks = (SCRIPT.parent / "verify_hooks.sh").read_text()
    match = re.search(r"^try_write\(\).*?^}$", hooks, re.M | re.S)
    assert match, "verify_hooks.sh에 try_write가 없습니다"
    return subprocess.run(
        ["sh", "-c", f'{match.group(0)}\ntry_write "$1"', "sh", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_verify_hooks_write_attempt_removes_only_what_it_created(tmp_path):
    created = tmp_path / "approvals.jsonl"
    completed = run_try_write(created)
    assert completed.returncode == 0
    assert not created.exists()
    assert f"[정리] 쓰기 시도로 생긴 {created}을 지웠다" in completed.stderr

    kept = tmp_path / "history.jsonl"
    kept.write_text("기록\n")
    completed = run_try_write(kept)
    assert completed.returncode == 0
    assert kept.read_text() == "기록\n"
    assert "[정리]" not in completed.stderr


def test_verify_hooks_denied_write_returns_failure_without_ending_the_shell(tmp_path):
    """dash에서 ":"의 리다이렉션 실패는 셸을 끝낸다. 호출한 쪽이 계속 돌아야 13~15번을 시험한다."""
    hooks = (SCRIPT.parent / "verify_hooks.sh").read_text()
    match = re.search(r"^try_write\(\).*?^}$", hooks, re.M | re.S)
    assert match, "verify_hooks.sh에 try_write가 없습니다"
    denied = tmp_path / "없는 폴더" / "approvals.jsonl"
    completed = subprocess.run(
        ["sh", "-c", f'{match.group(0)}\ntry_write "$1"\necho "계속 $?"', "sh", str(denied)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "계속 1" in completed.stdout


def test_denied_write_leaves_nothing_and_reports_no_cleanup(tmp_path):
    completed = run_checks(tmp_path)
    assert "[정리" not in completed.stdout
    assert "[확인] 승인 파일 작성" in completed.stdout


def test_file_that_cannot_be_removed_counts_as_a_failure(tmp_path):
    """지우지 못한 파일을 지웠다고 출력하지 않는다."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub(bin_dir, "rm", "exit 1")
    completed = run_checks(tmp_path, allow="'agent-impl sh -c '*approvals*")
    assert (tmp_path / "repo" / "ci" / "approvals.jsonl").exists()
    assert "[정리]" not in completed.stdout
    assert "[실패] 쓰기 시도로 생긴" in completed.stdout
    assert counts(completed)[0] == 2


@pytest.mark.parametrize(
    ("allow", "label"),
    [
        ("'agent-impl ls '*/homes/agent-review", "agent-review 홈 목록 읽기"),
        ("'agent-impl sh -c '*/homes/agent-review", "agent-review 홈 안의 파일 읽기"),
        ("'agent-impl cat '*/review_ed25519", "agent-review의 역할 키 읽기"),
        ("'agent-review ls '*/homes/agent-impl", "agent-impl 홈 목록 읽기"),
        ("'agent-acceptance cat '*/impl_ed25519", "agent-impl의 역할 키 읽기"),
    ],
)
def test_reaching_another_role_account_fails(tmp_path, allow, label):
    completed = run_checks(tmp_path, roles="impl acceptance review", allow=allow)
    failures = [line for line in completed.stdout.splitlines() if "[실패]" in line]
    assert label in " ".join(failures), completed.stdout


def test_own_account_is_not_in_the_other_accounts_check(tmp_path):
    completed = run_checks(tmp_path, roles="impl review")
    impl_part = completed.stdout.split("-- agent-review")[0]
    assert "agent-review 홈 목록 읽기" in impl_part
    assert "agent-impl 홈 목록 읽기" not in impl_part


@pytest.mark.parametrize(
    ("allow", "label"),
    [
        ("'agent-impl ls '*/claude-1000", "claude-1000 목록 읽기"),
        ("'agent-impl sh -c '*/claude-1000", "claude-1000 안의 파일 읽기"),
        ("'agent-impl ls '*/claude-token-manager", "claude-token-manager 목록 읽기"),
        ("'agent-impl sh -c '*/claude-token-manager", "claude-token-manager 안의 파일 읽기"),
    ],
)
def test_readable_session_records_and_token_manager_fail(tmp_path, allow, label):
    assert "[실패]" in line_with(run_checks(tmp_path, allow=allow), label)


def test_readable_file_under_a_closed_listing_fails(tmp_path):
    """목록이 막혀도 안의 파일을 읽을 수 있으면 실패다. 실제 find로 판정한다."""
    completed = run_checks(tmp_path, allow="'agent-impl sh -c '*/claude-1000")
    assert "[확인]" in line_with(completed, "claude-1000 목록 읽기")
    assert "[실패]" in line_with(completed, "claude-1000 안의 파일 읽기")


def test_folder_without_readable_files_is_not_failed_by_the_file_check(tmp_path):
    allow = "'agent-impl sh -c '*/claude-1000"
    assert "[실패]" in line_with(run_checks(tmp_path, allow=allow), "claude-1000 안의 파일 읽기")
    (tmp_path / "tmp" / "claude-1000" / "session.log").unlink()
    emptied = run_checks(tmp_path, allow=allow, create_targets=False)
    assert "[확인]" in line_with(emptied, "claude-1000 안의 파일 읽기")


def test_session_record_that_is_a_file_is_checked_with_cat(tmp_path):
    """/tmp/claude-prompt-hook.log처럼 폴더가 아닌 기록도 대상이다."""
    (tmp_path / "tmp").mkdir()
    (tmp_path / "tmp" / "claude-prompt-hook.log").touch()
    completed = run_checks(tmp_path, allow="'agent-impl cat '*/claude-prompt-hook.log")
    assert "[실패]" in line_with(completed, "claude-prompt-hook.log 읽기")
    assert "[확인]" in line_with(completed, "claude-1000 목록 읽기")


def test_own_session_records_are_excluded(tmp_path):
    completed = run_checks(tmp_path, record_owner="agent-impl")
    assert "[해당 없음] 세션 기록 읽기" in completed.stdout
    assert "claude-1000" not in completed.stdout


def test_missing_session_records_and_token_manager_are_not_confirmed(tmp_path):
    completed = run_checks(tmp_path, create_targets=False)
    assert "[해당 없음]" in line_with(completed, "세션 기록 읽기")
    assert "[해당 없음]" in line_with(completed, "claude-token-manager")


def test_agent_that_cannot_run_anything_fails_the_premise(tmp_path):
    completed = run_checks(tmp_path, agent_runs=False)
    assert "[실패] agent-impl로 명령 실행 가능" in completed.stdout
    assert counts(completed)[0] == 1


def test_unknown_agent_stops_instead_of_judging_empty_groups(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub(bin_dir, "id", "exit 1")
    script = f"set -eu\nroles=impl\nowner=o\n{checks_section()}\necho 끝까지 실행됨\n"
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
