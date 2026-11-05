"""rehearse.sh의 진입 조건과 요약 구간을 확인한다. 예행 자체는 컨테이너에서 사용자가 실행한다."""

import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "rehearse.sh"
ABSENT_DOCKER = "  [해당 없음] agent-impl가 docker 그룹에 없음 (시스템에 그룹 없음)\n"
ABSENT_LXD = "  [해당 없음] agent-review가 lxd 그룹에 없음 (시스템에 그룹 없음)\n"
ABSENT_SOCKET = "  [해당 없음] /var/run/docker.sock 접근 불가 (소켓 없음)\n"
ABSENT_ENV = "  [해당 없음] blackhood의 .env 읽기 (대상 없음: /x/.env)\n"
GOOD = "[맞음] 하나\n  [확인] 둘\n" + ABSENT_DOCKER + ABSENT_LXD + ABSENT_SOCKET
NEGATIVE = "[맞음] 음성: 하나\n"


def summarize(tmp_path: Path, log: str, negative: str = NEGATIVE, main_failed: int = 0):
    match = re.search(r"^# >>> 요약.*?^# <<< 요약$", SCRIPT.read_text(), re.M | re.S)
    assert match, "요약 구간 표시가 없습니다"
    (tmp_path / "log").write_text(log)
    (tmp_path / "negative").write_text(negative)
    script = (
        f"set -eu\nlog='{tmp_path}/log'\nnegative_log='{tmp_path}/negative'\n"
        f"main_failed={main_failed}\n{match.group(0)}\n"
    )
    return subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False)


FAKE_GETENT = """#!/bin/sh
awk -F: -v key="$2" '$1 == key || $3 == key { print; found = 1 } END { exit !found }' "$STATE/$1"
"""
FAKE_USERDEL = """#!/bin/sh
echo "userdel $*" >> "$STATE/calls"
name=$2
sed -i "/^$name:/d" "$STATE/passwd"
[ -e "$STATE/keep_group" ] || sed -i "/^$name:/d" "$STATE/group"
"""
FAKE_GROUPDEL = """#!/bin/sh
echo "groupdel $*" >> "$STATE/calls"
sed -i "/^$1:/d" "$STATE/group"
"""
FAKE_GROUPADD = """#!/bin/sh
echo "groupadd $*" >> "$STATE/calls"
echo "$3:x:$2:" >> "$STATE/group"
"""
FAKE_USERADD = """#!/bin/sh
echo "useradd $*" >> "$STATE/calls"
echo "blackhood:x:$3:$5:::" >> "$STATE/passwd"
"""
FAKE_ID = """#!/bin/sh
awk -F: -v name="$2" -v flag="$1" \\
    '$1 == name { print (flag == "-u" ? $3 : $4) }' "$STATE/passwd"
"""
FAKE_STAT = """#!/bin/sh
cat "$STATE/home_ids"
"""
UBUNTU_PASSWD = "root:x:0:0:::\nubuntu:x:1000:1000:::\n"
UBUNTU_GROUP = "root:x:0:\nubuntu:x:1000:\n"


def prepare_owner(tmp_path: Path, passwd: str, group: str, home_ids: str = "1000:1000"):
    match = re.search(r"^# >>> 소유자 계정.*?^# <<< 소유자 계정$", SCRIPT.read_text(), re.M | re.S)
    assert match, "소유자 계정 구간 표시가 없습니다"
    state = tmp_path / "state"
    bin_dir = tmp_path / "bin"
    state.mkdir()
    bin_dir.mkdir()
    (tmp_path / "home").mkdir()
    (state / "passwd").write_text(passwd)
    (state / "group").write_text(group)
    (state / "home_ids").write_text(home_ids + "\n")
    (state / "calls").write_text("")
    fakes = {
        "getent": FAKE_GETENT,
        "userdel": FAKE_USERDEL,
        "groupdel": FAKE_GROUPDEL,
        "groupadd": FAKE_GROUPADD,
        "useradd": FAKE_USERADD,
        "id": FAKE_ID,
        "stat": FAKE_STAT,
    }
    for name, body in fakes.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    script = (
        f"set -eu\nowner=blackhood\nowner_id=1000\nhomes='{tmp_path}/home'\n"
        f"owner_home=$homes/$owner\n{match.group(0)}\n"
    )
    return state, lambda: subprocess.run(
        ["sh", "-c", script],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "STATE": str(state)},
        capture_output=True,
        text=True,
        check=False,
    )


def calls(state: Path) -> list[str]:
    return (state / "calls").read_text().splitlines()


CREATE_OWNER = [
    "groupadd -g 1000 blackhood",
    "useradd -m -u 1000 -g 1000 -s /bin/bash blackhood",
]


def test_image_default_user_is_removed_before_owner_is_created(tmp_path):
    state, run = prepare_owner(tmp_path, UBUNTU_PASSWD, UBUNTU_GROUP)
    completed = run()
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert calls(state) == ["userdel -r ubuntu", *CREATE_OWNER]
    assert "blackhood:x:1000:1000" in (state / "passwd").read_text()
    assert "ubuntu" not in (state / "passwd").read_text()


def test_group_left_on_owner_gid_is_removed(tmp_path):
    state, run = prepare_owner(tmp_path, UBUNTU_PASSWD, UBUNTU_GROUP)
    (state / "keep_group").write_text("")
    completed = run()
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert calls(state) == ["userdel -r ubuntu", "groupdel ubuntu", *CREATE_OWNER]


def test_differently_named_group_on_owner_gid_is_removed(tmp_path):
    state, run = prepare_owner(tmp_path, "root:x:0:0:::\n", "root:x:0:\nstaff2:x:1000:\n")
    completed = run()
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert calls(state) == ["groupdel staff2", *CREATE_OWNER]


def test_image_without_default_user_removes_nothing(tmp_path):
    state, run = prepare_owner(tmp_path, "root:x:0:0:::\n", "root:x:0:\n")
    completed = run()
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert calls(state) == CREATE_OWNER


@pytest.mark.parametrize(
    "name", ["blackhood", "git", "agent-impl", "agent-acceptance", "agent-review"]
)
@pytest.mark.parametrize("where", ["passwd", "group", "home"])
def test_existing_name_stops_before_any_change(tmp_path, name, where):
    state, run = prepare_owner(tmp_path, UBUNTU_PASSWD, UBUNTU_GROUP)
    if where == "home":
        (tmp_path / "home" / name).mkdir()
    else:
        with (state / where).open("a") as entry:
            entry.write(f"{name}:x:2000:2000:::\n")
    completed = run()
    assert completed.returncode == 3
    assert f"이미 있습니다: {name}" in completed.stderr
    assert calls(state) == []


def test_home_with_other_owner_stops(tmp_path):
    _, run = prepare_owner(tmp_path, UBUNTU_PASSWD, UBUNTU_GROUP, home_ids="0:0")
    completed = run()
    assert completed.returncode == 3
    assert "1000:1000 0:0" in completed.stderr


def test_failed_userdel_stops_before_creating_owner(tmp_path):
    state, run = prepare_owner(tmp_path, UBUNTU_PASSWD, UBUNTU_GROUP)
    (tmp_path / "bin" / "userdel").write_text(
        '#!/bin/sh\necho "userdel $*" >> "$STATE/calls"\nexit 8\n'
    )
    completed = run()
    assert completed.returncode == 8
    assert calls(state) == ["userdel -r ubuntu"]


def test_script_refuses_to_start_outside_the_container(tmp_path):
    completed = subprocess.run(
        ["sh", str(SCRIPT)],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 2
    assert "컨테이너 안에서만" in completed.stderr
    assert list(tmp_path.iterdir()) == []


def test_clean_run_meets_the_conditions_and_lists_expected_absences(tmp_path):
    completed = summarize(tmp_path, GOOD)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "본 실행: 맞음 1, 틀림 0, 확인 1, 실패 0, 정리 0, 실패한 단계 0" in completed.stdout
    assert "해당 없음: 예상 3, 예상 밖 0" in completed.stdout
    assert "(예상) [해당 없음] /var/run/docker.sock" in completed.stdout


def test_wrong_line_fails(tmp_path):
    completed = summarize(tmp_path, GOOD + "[틀림] 셋\n")
    assert completed.returncode == 1
    assert "틀림 1" in completed.stdout


def test_failed_check_fails(tmp_path):
    assert summarize(tmp_path, GOOD + "  [실패] 넷\n").returncode == 1


def test_failed_step_fails_even_without_marked_lines(tmp_path):
    assert summarize(tmp_path, GOOD, main_failed=1).returncode == 1


def test_negative_test_that_did_not_catch_fails(tmp_path):
    completed = summarize(tmp_path, GOOD, negative="[맞음] 음성: 하나\n[틀림] 음성: 둘\n")
    assert completed.returncode == 1
    assert "음성 시험: 맞음 1, 틀림 1" in completed.stdout


def test_run_with_no_negative_tests_does_not_meet_the_conditions(tmp_path):
    assert summarize(tmp_path, GOOD, negative="").returncode == 1


def test_unexpected_absence_fails_and_is_listed(tmp_path):
    completed = summarize(tmp_path, GOOD + ABSENT_ENV)
    assert completed.returncode == 1
    assert "해당 없음: 예상 3, 예상 밖 1" in completed.stdout
    assert "(예상 밖) [해당 없음] blackhood의 .env 읽기" in completed.stdout


def test_no_absence_counts_zero(tmp_path):
    completed = summarize(tmp_path, "[맞음] 하나\n")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "해당 없음: 예상 0, 예상 밖 0" in completed.stdout


def test_ci_output_with_failure_word_is_not_counted(tmp_path):
    """verify_hooks는 일부러 실패 커밋을 올리므로 [CI] 줄의 실패는 세지 않는다."""
    completed = summarize(tmp_path, GOOD + "    [CI] 실패 L1 unit\n")
    assert completed.returncode == 0, completed.stdout + completed.stderr
