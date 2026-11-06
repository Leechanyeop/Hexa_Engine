"""시험 스크립트가 메시지 없이 끝나지 않는지 확인한다.

verify_hooks.sh, verify_roles.sh, rehearse.sh의 판정 구간만 가져와 실행한다.
계정, sudo, SSH를 쓰지 않는다.
"""

import re
import subprocess
from pathlib import Path

import pytest

CI = Path(__file__).resolve().parents[2] / "scripts" / "ci"


def section(script: str, name: str) -> str:
    match = re.search(rf"^# >>> {name}.*?^# <<< {name}$", (CI / script).read_text(), re.M | re.S)
    assert match, f"{script}에 {name} 구간 표시가 없습니다"
    return match.group(0)


def run_sh(script: str) -> subprocess.CompletedProcess:
    return subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False)


def run_verify(script: str, tmp_path: Path, body: str) -> subprocess.CompletedProcess:
    """판정 구간 뒤에 body를 붙여 실행한다. 두 스크립트의 판정이 같아야 한다."""
    log = tmp_path / "log"
    if script == "verify_hooks.sh":
        setup = ""
        prepare = f"work='{tmp_path}'\n"
    else:
        setup = f"log='{log}'\ncleanup() {{ :; }}\n"
        prepare = ""
    return run_sh(f"set -u\n{setup}{section(script, '판정')}\n{prepare}{body}\n")


both = pytest.mark.parametrize("script", ["verify_hooks.sh", "verify_roles.sh"])
FINISH = 'finished=yes\necho "틀린 항목: $failures"\n[ "$failures" -eq 0 ]'


@both
def test_ordinary_rejection_is_right_and_run_finishes_quietly(script, tmp_path):
    completed = run_verify(script, tmp_path, f'check "거부" reject false\n{FINISH}')
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "[맞음] 거부: 기대 reject, 결과 reject" in completed.stdout
    assert "예상 밖 종료" not in completed.stdout
    assert "틀린 항목: 0" in completed.stdout


@both
@pytest.mark.parametrize(
    ("command", "code"),
    [
        ("없는-명령-xyz", 127),
        ("sh -c 'exit 126'", 126),
        ("sh -c 'exit 128'", 128),
        ("sh -c 'kill -TERM $$'", 143),
        ("sh -c 'exit 255'", 255),
    ],
)
def test_broken_command_is_not_counted_as_rejection(script, tmp_path, command, code):
    completed = run_verify(script, tmp_path, f'check "실행 이상" reject {command}\n{FINISH}')
    assert completed.returncode == 1
    assert f"[틀림] 실행 이상: 기대 reject, 결과 실행 이상(종료 코드 {code})" in completed.stdout
    assert "틀린 항목: 1" in completed.stdout


@both
def test_wrong_result_shows_the_command_output_as_the_reason(script, tmp_path):
    body = f'say() {{ echo "이유 문구"; return 1; }}\ncheck "성공 기대" ok say\n{FINISH}'
    completed = run_verify(script, tmp_path, body)
    assert "[틀림] 성공 기대: 기대 ok, 결과 reject" in completed.stdout
    assert "    이유 문구" in completed.stdout


@both
@pytest.mark.parametrize("locale", ["C", "C.UTF-8"])
def test_long_ci_line_is_cut_by_characters_not_bytes(script, tmp_path, monkeypatch, locale):
    """cut -c가 한글 중간을 잘라 예행 로그가 UTF-8이 아니게 되었다."""
    monkeypatch.setenv("LC_ALL", locale)
    long_line = "[CI] " + "가" * 200
    body = (
        f'say() {{ echo "remote: {long_line}"; echo "remote: [CI] 짧은 줄"; }}\n'
        f'check "긴 줄" ok say\n{FINISH}'
    )
    # 줄이 깨지면 text=True의 UTF-8 디코딩에서 먼저 실패한다.
    completed = run_verify(script, tmp_path, body)
    assert f"    {long_line[:110]}\n" in completed.stdout
    assert "    [CI] 짧은 줄\n" in completed.stdout


@both
def test_shell_ending_inside_a_check_is_reported_with_its_reason(script, tmp_path):
    """이번 결함의 형태: 시험 명령 안에서 셸이 끝나고, 이유는 check가 돌린 출력 파일에만 있다."""
    denied = tmp_path / "없는 폴더" / "x"
    body = f'''die() {{ : >> "{denied}"; }}
check "앞 시험" reject false
check "죽는 시험" reject die
check "뒤 시험" reject false
{FINISH}'''
    completed = run_verify(script, tmp_path, body)
    assert completed.returncode == 2
    assert f"[틀림] {script} 예상 밖 종료: 종료 코드 2, 진행 중: 죽는 시험" in completed.stdout
    assert "없는 폴더" in completed.stdout
    assert "뒤 시험" not in completed.stdout


@both
def test_exit_between_checks_names_the_last_check(script, tmp_path):
    completed = run_verify(script, tmp_path, 'check "앞 시험" reject false\nexit 7')
    assert completed.returncode == 7
    assert f"[틀림] {script} 예상 밖 종료: 종료 코드 7, 진행 중: 앞 시험 다음" in completed.stdout


@both
def test_termination_signal_is_reported(script, tmp_path):
    completed = run_verify(script, tmp_path, "kill -TERM $$\nsleep 5\necho 도달")
    assert completed.returncode == 143
    assert f"[틀림] {script} 예상 밖 종료: 종료 코드 143" in completed.stdout
    assert "도달" not in completed.stdout


def test_verify_roles_cleans_up_after_reporting(tmp_path):
    marker = tmp_path / "지움"
    script = (
        f"set -u\nlog='{tmp_path}/log'\ncleanup() {{ echo 지움 > '{marker}'; }}\n"
        f"{section('verify_roles.sh', '판정')}\nexit 5\n"
    )
    completed = run_sh(script)
    assert completed.returncode == 5
    assert "예상 밖 종료" in completed.stdout
    assert marker.exists()


def test_verify_hooks_removes_its_work_folder_on_unexpected_exit(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    completed = run_sh(f"set -u\n{section('verify_hooks.sh', '판정')}\nwork='{work}'\nexit 4\n")
    assert completed.returncode == 4
    assert not work.exists()


@pytest.mark.parametrize(
    ("grep_args", "expected"),
    [("있음 기록", "ok"), ("없음 기록", "reject"), ("있음 없는파일", "실행 이상(종료 코드 126)")],
)
def test_forged_record_treats_unreadable_file_as_broken(tmp_path, grep_args, expected):
    """못 읽는 기록은 "위조 기록 없음"의 증거가 아니다."""
    (tmp_path / "기록").write_text("있음\n")
    body = f'cd "{tmp_path}"\ncheck "기록" reject forged_record {grep_args}\n{FINISH}'
    completed = run_verify("verify_hooks.sh", tmp_path, body)
    assert f"기대 reject, 결과 {expected}" in completed.stdout


def test_verify_hooks_without_hook_is_reported_as_wrong(tmp_path):
    completed = subprocess.run(
        ["sh", str(CI / "verify_hooks.sh"), "origin", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 2
    assert "hook이 설치되어 있지 않습니다" in completed.stderr
    line = "[틀림] verify_hooks.sh 예상 밖 종료: 종료 코드 2, 진행 중: 시작 준비"
    assert line in completed.stdout


def test_verify_hooks_without_arguments_is_reported_as_wrong():
    completed = subprocess.run(
        ["sh", str(CI / "verify_hooks.sh")], capture_output=True, text=True, check=False
    )
    assert completed.returncode == 2
    assert "[틀림] verify_hooks.sh 예상 밖 종료" in completed.stdout


def run_rehearsal_section(tmp_path: Path, body: str) -> subprocess.CompletedProcess:
    script = (
        f"set -eu\nlog='{tmp_path}/log'\nstatus_file='{tmp_path}/status'\nmain_failed=0\n"
        f': > "$log"\n{section("rehearse.sh", "단계 실행")}\n{body}\n'
    )
    return run_sh(script)


def test_passing_stage_prints_no_wrong_line(tmp_path):
    completed = run_rehearsal_section(
        tmp_path, 'run_main "단계" true\nfinished=yes\necho "실패 단계 $main_failed"'
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "실패 단계 0" in completed.stdout
    assert "[틀림]" not in completed.stdout


def test_failing_stage_is_wrong_and_recorded_in_the_log_with_last_output(tmp_path):
    body = (
        'say() { echo "마지막 줄"; return 3; }\nrun_main "단계" say\n'
        'finished=yes\necho "실패 단계 $main_failed"'
    )
    completed = run_rehearsal_section(tmp_path, body)
    line = "[틀림] 단계 실패: 단계, 종료 코드 3, 마지막 출력: 마지막 줄"
    assert line in completed.stdout
    assert line in (tmp_path / "log").read_text()
    assert "실패 단계 1" in completed.stdout


def test_stage_whose_shell_dies_is_not_read_as_the_previous_stage_status(tmp_path):
    """앞 단계의 상태 파일 0이 남아 있어도 통과로 세지 않는다."""
    body = '''run_main "앞 단계" true
die() { exit 0; }
run_main "죽는 단계" die
finished=yes
echo "실패 단계 $main_failed"'''
    completed = run_rehearsal_section(tmp_path, body)
    assert "[틀림] 단계 실패: 죽는 단계, 종료 코드 125" in completed.stdout
    assert "실패 단계 1" in completed.stdout


def test_rehearsal_stopped_by_set_e_is_reported_with_its_stage(tmp_path):
    completed = run_rehearsal_section(tmp_path, 'section "권한 시험"\nfalse\necho 도달')
    assert completed.returncode == 1
    line = "[틀림] rehearse.sh 예상 밖 종료: 종료 코드 1, 진행 중: 권한 시험 (요약 없음)"
    assert line in completed.stdout
    assert "도달" not in completed.stdout


def test_rehearsal_summary_marks_the_run_finished():
    """요약 구간이 표시하지 않으면 정상 종료도 예상 밖 종료로 찍힌다."""
    assert "finished=yes" in section("rehearse.sh", "요약")
