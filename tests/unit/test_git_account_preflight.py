"""setup_git_account.sh의 사전 확인 구간을 가짜 sshd로 실행해 판정을 확인한다."""

import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "setup_git_account.sh"
GOOD = "port 22\npubkeyauthentication yes\n"


def section() -> str:
    match = re.search(r"^# >>> 사전 확인.*?^# <<< 사전 확인$", SCRIPT.read_text(), re.M | re.S)
    assert match, "사전 확인 구간 표시가 없습니다"
    return match.group(0)


def stub(folder: Path, name: str, body: str) -> None:
    path = folder / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def run_preflight(
    tmp_path: Path,
    config: str = GOOD,
    *,
    sshd_fails: bool = False,
    listening: bool = True,
    git_groups: str | None = None,
) -> subprocess.CompletedProcess:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "config").write_text(config)
    if sshd_fails:
        stub(
            bin_dir,
            "sshd",
            'echo "Missing privilege separation directory: /run/sshd" >&2\nexit 255',
        )
    else:
        stub(bin_dir, "sshd", f'[ "$1 $2" = "-T -C" ] || exit 9\ncat "{tmp_path}/config"')
    socket_line = (
        "LISTEN 0 128 0.0.0.0:22 0.0.0.0:*" if listening else "LISTEN 0 128 0.0.0.0:80 0.0.0.0:*"
    )
    stub(bin_dir, "ss", f'echo "{socket_line}"')
    stub(bin_dir, "id", f'echo "{git_groups}"' if git_groups else "exit 1")
    # 패턴이 파일 이름으로 펼쳐지면 잡히도록 다른 이름의 파일을 둔다.
    (tmp_path / "other-file").touch()
    return subprocess.run(
        ["sh", "-c", f"set -eu\n{section()}\necho 통과"],
        cwd=tmp_path,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "LC_ALL": "C.UTF-8"},
        capture_output=True,
        text=True,
        check=False,
    )


def assert_passes(completed: subprocess.CompletedProcess) -> None:
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "통과" in completed.stdout
    assert "[실패]" not in completed.stdout


def assert_stops(completed: subprocess.CompletedProcess, reason: str) -> None:
    assert completed.returncode == 1, completed.stdout + completed.stderr
    assert "통과" not in completed.stdout
    assert f"[실패] {reason}" in completed.stdout
    assert "아무것도 바꾸지 않았습니다" in completed.stderr


def test_default_config_passes_and_shows_values(tmp_path):
    completed = run_preflight(tmp_path)
    assert_passes(completed)
    assert "AllowUsers: (없음)" in completed.stdout
    assert "PubkeyAuthentication: yes" in completed.stdout


@pytest.mark.parametrize(
    "config",
    [
        "allowusers git\n",
        "allowusers blackhood git\n",
        "allowusers blackhood\nallowusers git\n",
        "allowusers gi?\n",
        "allowusers *\n",
        "allowusers git@localhost\n",
        "allowusers git@127.0.0.1\n",
        "allowusers git@127.0.0.*\n",
        "allowgroups git\n",
        "allowgroups sudo git\n",
        "allowgroups g*\n",
        "denyusers other\n",
        "denygroups other\n",
    ],
)
def test_config_that_lets_git_in_passes(tmp_path, config):
    assert_passes(run_preflight(tmp_path, GOOD + config))


@pytest.mark.parametrize(
    ("config", "reason"),
    [
        ("allowusers blackhood\n", "AllowUsers"),
        ("allowusers gitlab\n", "AllowUsers"),
        ("allowusers git@10.0.0.*\n", "AllowUsers"),
        ("allowusers other@localhost\n", "AllowUsers"),
        ("allowgroups sudo\n", "AllowGroups"),
        ("denyusers git\n", "DenyUsers"),
        ("denyusers *\n", "DenyUsers"),
        ("denygroups git\n", "DenyGroups"),
    ],
)
def test_config_that_keeps_git_out_stops(tmp_path, config, reason):
    assert_stops(run_preflight(tmp_path, GOOD + config), reason)


def test_existing_git_account_groups_are_used(tmp_path):
    completed = run_preflight(tmp_path, GOOD + "allowgroups aosgit\n", git_groups="git aosgit")
    assert_passes(completed)


def test_pubkey_authentication_off_stops(tmp_path):
    completed = run_preflight(tmp_path, "port 22\npubkeyauthentication no\n")
    assert_stops(completed, "PubkeyAuthentication")


def test_missing_pubkey_line_stops(tmp_path):
    assert_stops(run_preflight(tmp_path, "port 22\n"), "PubkeyAuthentication")


def test_other_port_stops(tmp_path):
    completed = run_preflight(tmp_path, "port 2222\npubkeyauthentication yes\n")
    assert_stops(completed, "sshd가 22번 포트")


def test_second_port_22_passes(tmp_path):
    assert_passes(run_preflight(tmp_path, "port 2222\nport 22\npubkeyauthentication yes\n"))


def test_port_is_not_matched_by_substring(tmp_path):
    completed = run_preflight(tmp_path, "port 220\npubkeyauthentication yes\n")
    assert_stops(completed, "sshd가 22번 포트")


def test_nothing_listening_stops(tmp_path):
    assert_stops(run_preflight(tmp_path, listening=False), "22번 포트에서 수신")


def test_sshd_error_is_shown_instead_of_judging_an_empty_config(tmp_path):
    completed = run_preflight(tmp_path, sshd_fails=True)
    assert_stops(completed, "sshd -T 실패: Missing privilege separation directory")


def test_all_problems_are_listed_at_once(tmp_path):
    completed = run_preflight(tmp_path, "port 22\npubkeyauthentication no\nallowusers other\n")
    assert completed.stdout.count("[실패]") == 2


def test_preflight_runs_before_anything_changes():
    text = SCRIPT.read_text()
    assert text.index("# <<< 사전 확인") < text.index('echo "== 1.')
    before = text[: text.index("# >>> 사전 확인")]
    assert not re.search(r"^\s*(useradd|usermod|install|cp|mv|chmod|chown) ", before, re.M)


@pytest.mark.parametrize("step", range(1, 8))
def test_header_has_a_recovery_procedure_for_every_step(step):
    header = SCRIPT.read_text().split("set -eu")[0]
    assert f"#   {step}단계 (" in header
    assert f'echo "== {step}.' in SCRIPT.read_text()
