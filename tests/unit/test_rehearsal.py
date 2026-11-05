"""rehearse.sh의 진입 조건과 요약 구간을 확인한다. 예행 자체는 컨테이너에서 사용자가 실행한다."""

import re
import subprocess
from pathlib import Path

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
