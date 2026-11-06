#!/bin/sh
# 계정 설정 스크립트의 컨테이너 예행. 컨테이너 안에서만 돈다. 호스트에서는 시작하지 않는다.
#   docker build -t aos-rehearsal:test - < scripts/ci/rehearsal.Dockerfile
#   git archive <sha> | docker run --rm -i aos-rehearsal:test 2>&1 | tee /tmp/aos-rehearsal.log
# 순서: sshd 사전 확인 음성 시험 -> setup_git_account -> verify_hooks -> setup_agent_account
#   (verify_roles 포함) -> 권한을 일부러 풀어 잡히는지 보는 음성 시험 -> 요약.
#   음성 시험은 --checks-only로 권한 확인만 돌린다. 전체 setup은 홈, .ssh, 키의 권한을 먼저 되돌려 푼 권한을 덮는다.
# 네트워크가 필요하다 (uv Python, 테스트 의존성). 음성 시험의 [실패]는 요약의 틀림 수에 넣지 않는다.
# 읽는 법: 마지막 "== 요약" 구간의 숫자를 본다. 틀림과 실패, "예상 밖 해당 없음"이 모두 0이어야 한다.
#   요약 없이 끝나면 마지막 줄의 "[틀림] rehearse.sh 예상 밖 종료"가 진행 중이던 구간을 알려 준다.
#   해당 없음은 통과가 아니라 "대상이 없어 검증하지 않음"이다. 예상 목록은 컨테이너에 Docker와 LXD가
#   없어서 생기는 항목뿐이고, 이 항목은 호스트 실행에서 따로 확인된다.
set -eu

[ "${AOS_REHEARSAL:-}" = 1 ] && [ -e /.dockerenv ] && [ "$(id -u)" -eq 0 ] || {
    echo "컨테이너 안에서만 실행합니다. 호스트 계정을 바꾸지 않도록 멈춥니다." >&2
    exit 2
}

src=$(cd "$(dirname "$0")/../.." && pwd)
owner=blackhood
owner_id=1000
homes=/home
owner_home=$homes/$owner
work=$owner_home/HexadSystems/Haxa_Engine
repo=/home/git/Haxa_Engine.git
log=/tmp/rehearsal-main.log
negative_log=/tmp/rehearsal-negative.log
status_file=/tmp/rehearsal-status
main_failed=0
# >>> 단계 실행 (tests/unit/test_verify_exit.py가 이 구간을 실행한다)
finished=no
stage="준비"
on_exit() { # 요약까지 가지 못한 종료는 어떤 이유든 [틀림]으로 남긴다
    code=$?
    trap - EXIT
    [ "$finished" = yes ] || printf '[틀림] rehearse.sh 예상 밖 종료: 종료 코드 %s, 진행 중: %s (요약 없음)\n' "$code" "$stage"
    exit "$code"
}
trap on_exit EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
section() { stage=$1; echo "== $1"; }
run_main() { # 설명 명령... : 출력을 보여 주면서 요약용 기록에 남긴다
    name=$1; shift
    stage=$name
    rm -f "$status_file"
    echo "=== $name" | tee -a "$log"
    { if "$@" 2>&1; then echo 0 > "$status_file"; else echo $? > "$status_file"; fi; } | tee -a "$log"
    # 상태 파일이 없으면 단계를 돌리던 셸이 죽은 것이다. 통과로 세지 않는다.
    code=$(cat "$status_file" 2>/dev/null || echo 125)
    last=$(tail -n 1 "$log")
    echo "=== $name 종료 코드: $code" | tee -a "$log"
    if [ "$code" -ne 0 ]; then
        main_failed=$((main_failed + 1))
        printf '[틀림] 단계 실패: %s, 종료 코드 %s, 마지막 출력: %s\n' "$name" "$code" "$last" | tee -a "$log"
    fi
}
# <<< 단계 실행
: > "$log"
: > "$negative_log"

as_owner() { sudo -u "$owner" -H "$@"; }
setup_git() { env SUDO_USER="$owner" sh "$work/scripts/ci/setup_git_account.sh"; }
setup_agent() { env SUDO_USER="$owner" sh "$work/scripts/ci/setup_agent_account.sh" "$@"; }
verify_hooks() {
    as_owner sh -c "cd '$work' && sh scripts/ci/verify_hooks.sh git@localhost:hook-test.git /home/git/hook-test.git sudo"
}
expect_stop() { # 설명 기대문구... : 마지막 명령 출력($output)과 종료 코드($code)를 판정한다
    name=$1; shift
    stage="음성 시험: $name 다음"
    verdict=맞음
    [ "$code" -eq 1 ] || verdict=틀림
    for wanted in "$@"; do
        printf '%s\n' "$output" | grep -qF -- "$wanted" || { verdict=틀림; echo "    없는 문구: $wanted"; }
    done
    printf '[%s] 음성: %s (종료 코드 %s)\n' "$verdict" "$name" "$code" | tee -a "$negative_log"
    [ "$verdict" = 맞음 ] || printf '%s\n' "$output" | tail -n 40
}
capture_git() { if output=$(setup_git 2>&1); then code=0; else code=$?; fi; }
capture_agent() { if output=$(setup_agent 2>&1); then code=0; else code=$?; fi; }
capture_checks() { if output=$(setup_agent --checks-only 2>&1); then code=0; else code=$?; fi; }
record_check() { # 설명 조건명령...
    name=$1; shift
    if "$@"; then verdict=맞음; else verdict=틀림; fi
    printf '[%s] 음성: %s\n' "$verdict" "$name" | tee -a "$negative_log"
}

section "준비: sshd, 사용자 계정, 저장소, 시험 대상"
mkdir -p /run/sshd
ssh-keygen -A >/dev/null
/usr/sbin/sshd
# >>> 소유자 계정 (tests/unit/test_rehearsal.py가 이 구간을 실행한다)
# 호스트 소유자와 같은 1000:1000을 쓴다. ubuntu:26.04에는 기본 사용자 ubuntu(1000:1000)와 그 홈이 있어 비운다.
# 앞으로 만들 이름이 이미 있으면 지우지 않고 멈춘다. useradd는 홈이 있으면 경고만 내고 소유자를 바꾸지 않는다.
for name in "$owner" git agent-impl agent-acceptance agent-review; do
    if getent passwd "$name" >/dev/null || getent group "$name" >/dev/null || [ -e "$homes/$name" ]; then
        echo "이미지에 이미 있습니다: $name (계정, 그룹 또는 $homes/$name). 예행을 멈춥니다." >&2
        exit 3
    fi
done
occupant=$(getent passwd "$owner_id" | cut -d: -f1)
if [ -n "$occupant" ]; then
    echo "이미지의 사용자 $occupant(UID $owner_id)와 그 홈을 지운다"
    userdel -r "$occupant"
fi
# userdel은 사용자와 이름이 다른 그룹을 남긴다. 남겨 두면 useradd가 다른 GID를 조용히 고른다.
occupant_group=$(getent group "$owner_id" | cut -d: -f1)
if [ -n "$occupant_group" ]; then
    echo "이미지의 그룹 $occupant_group(GID $owner_id)을 지운다"
    groupdel "$occupant_group"
fi
groupadd -g "$owner_id" "$owner"
useradd -m -u "$owner_id" -g "$owner_id" -s /bin/bash "$owner"
owner_ids="$(id -u "$owner"):$(id -g "$owner") $(stat -c '%u:%g' "$owner_home")"
[ "$owner_ids" = "$owner_id:$owner_id $owner_id:$owner_id" ] || {
    echo "$owner의 번호가 예상과 다릅니다 (계정 UID:GID, 홈 소유자): $owner_ids" >&2
    exit 3
}
# <<< 소유자 계정
chmod 750 "$owner_home"
echo "$owner ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/rehearsal
chmod 440 /etc/sudoers.d/rehearsal
as_owner mkdir -p "$owner_home/.local/bin" "$owner_home/git" "$(dirname "$work")"
as_owner install -d -m 700 "$owner_home/.ssh"
install -m 755 -o "$owner" -g "$owner" /opt/uv-x86_64-unknown-linux-gnu/uv "$owner_home/.local/bin/uv"
cp -a "$src" "$work"
chown -R "$owner:$owner" "$work"
as_owner git config --global user.name rehearsal
as_owner git config --global user.email rehearsal@localhost
as_owner git -C "$work" init -q -b rehearsal
as_owner git -C "$work" add -A
as_owner git -C "$work" commit -q -m "예행 커밋"
as_owner sh -c ": > '$work/.env'"
as_owner git init -q --bare -b main "$owner_home/git/Haxa_Engine.git"
as_owner git -C "$work" remote add origin "$owner_home/git/Haxa_Engine.git"
as_owner git -C "$work" push -q origin rehearsal
# 호스트의 저장소처럼 CI 기록이 이미 있는 상태로 시작한다. 지워지면 음성 시험에서 잡힌다.
as_owner mkdir "$owner_home/git/Haxa_Engine.git/ci"
as_owner sh -c "echo '{\"sha\": \"keep\"}' > '$owner_home/git/Haxa_Engine.git/ci/history.jsonl'"
# 거부 확인 대상. 호스트와 같은 닫힌 권한으로 둔다.
as_owner install -d -m 700 /tmp/claude-1000 "$owner_home/.local/state" "$owner_home/.local/state/claude-token-manager"
as_owner sh -c "umask 077; echo 기록 > /tmp/claude-1000/session.log; echo 상태 > '$owner_home/.local/state/claude-token-manager/state.json'"

section "음성 시험: sshd 사전 확인 (설정을 바꾼 채 실행, 아무것도 바뀌지 않아야 한다)"
drop_in=/etc/ssh/sshd_config.d/00-rehearsal.conf
no_git_account() { ! id git >/dev/null 2>&1; }
echo "AllowUsers nobody" > "$drop_in"
capture_git
expect_stop "AllowUsers에 git 없음" "[실패] AllowUsers" "아무것도 바꾸지 않았습니다"
echo "PubkeyAuthentication no" > "$drop_in"
capture_git
expect_stop "PubkeyAuthentication no" "[실패] PubkeyAuthentication" "아무것도 바꾸지 않았습니다"
rm -f "$drop_in"
record_check "사전 확인 실패 뒤 git 계정이 만들어지지 않음" no_git_account

run_main "setup_git_account.sh" setup_git
if [ "$main_failed" -eq 0 ]; then
    run_main "verify_hooks.sh" verify_hooks
    run_main "setup_agent_account.sh (verify_roles.sh 포함)" setup_agent
fi

if [ "$main_failed" -eq 0 ]; then
    section "음성 시험: 권한을 풀면 권한 확인이 실패해야 한다"
    review_home=/home/agent-review
    review_key=$review_home/.ssh/aos/review_ed25519
    open_review() {
        chmod 755 "$review_home" "$review_home/.ssh" "$review_home/.ssh/aos"
        chmod 644 "$review_key"
    }
    close_review() {
        chmod 750 "$review_home"
        chmod 700 "$review_home/.ssh" "$review_home/.ssh/aos"
        chmod 600 "$review_key"
    }
    open_review
    capture_checks
    expect_stop "다른 역할의 홈과 키가 열림" "[실패] agent-review 홈 목록 읽기" "[실패] agent-review의 역할 키 읽기" \
        "[실패] agent-review 홈 권한: 755 (기대 750)" "[실패] agent-review .ssh 권한: 755 (기대 700)" \
        "[실패] agent-review 역할 키 권한: 644 (기대 600)"
    close_review

    # 상위 폴더가 닫혀 있으면 다른 계정은 못 읽지만 ssh는 이 키를 거부한다. 지난 예행의 상태다.
    chmod 644 "$review_key"
    capture_checks
    expect_stop "상위 폴더가 닫힌 채 키만 644" "[실패] agent-review 역할 키 권한: 644 (기대 600)"
    close_review

    open_review
    capture_agent
    review_modes=$(stat -c %a "$review_home" "$review_home/.ssh" "$review_home/.ssh/aos" "$review_key" | tr '\n' ' ')
    restored() { [ "$code" -eq 0 ] && [ "$review_modes" = "750 700 700 600 " ]; }
    record_check "setup 재실행이 홈, .ssh, 키 권한을 되돌리고 끝까지 통과" restored
    restored || { echo "    종료 코드 $code, 권한 $review_modes"; printf '%s\n' "$output" | tail -n 40; }
    close_review

    install -m 664 -o "$owner" -g "$owner" /dev/null /tmp/claude-prompt-hook.log
    capture_checks
    expect_stop "다른 계정이 읽을 수 있는 /tmp/claude-* 파일" "[실패] 세션 기록 /tmp/claude-prompt-hook.log 읽기"
    rm -f /tmp/claude-prompt-hook.log

    chmod 755 /tmp/claude-1000
    chmod 644 /tmp/claude-1000/session.log
    capture_checks
    expect_stop "열린 세션 기록 폴더" "[실패] 세션 기록 /tmp/claude-1000 목록 읽기" "[실패] 세션 기록 /tmp/claude-1000 안의 파일 읽기"
    chmod 700 /tmp/claude-1000
    chmod 600 /tmp/claude-1000/session.log

    token_dir=$owner_home/.local/state/claude-token-manager
    chmod 755 "$owner_home" "$owner_home/.local" "$owner_home/.local/state" "$token_dir"
    chmod 644 "$token_dir/state.json"
    capture_checks
    expect_stop "열린 claude-token-manager" "[실패] $owner의 claude-token-manager 안의 파일 읽기"
    chmod 750 "$owner_home"
    chmod 700 "$owner_home/.local/state" "$token_dir"
    chmod 600 "$token_dir/state.json"

    before=$(sha256sum "$repo/ci/history.jsonl")
    chmod 777 "$repo/ci"
    chmod 666 "$repo/ci/history.jsonl"
    capture_checks
    expect_stop "쓰기 시도 성공 시 정리" "[실패] 승인 파일 작성" \
        "[정리] 쓰기 시도로 생긴 $repo/ci/approvals.jsonl을 지웠다" \
        "[정리 안 함] $repo/ci/history.jsonl"
    no_approvals() { [ ! -e "$repo/ci/approvals.jsonl" ]; }
    history_same() { [ "$before" = "$(sha256sum "$repo/ci/history.jsonl")" ]; }
    record_check "시도로 생긴 승인 파일이 남지 않음" no_approvals
    record_check "있던 CI 기록은 그대로" history_same
    chmod 755 "$repo/ci"
    chmod 644 "$repo/ci/history.jsonl"
else
    echo "== 본 실행이 실패해 음성 시험을 건너뛴다"
fi

stage="요약"
# >>> 요약 (tests/unit/test_rehearsal.py가 이 구간을 실행한다)
count_lines() { # 정규식 파일
    grep -cE "$1" "$2" || true
}
# 컨테이너에 Docker와 LXD가 없어 생기는 항목만 예상한다. 호스트에서는 대상이 있으므로 검증된다.
expected_absent='(lxd|docker) 그룹에 없음 \(시스템에 그룹 없음\)|docker\.sock 접근 불가 \(소켓 없음\)'
absent_lines=$(grep -E '^ *\[해당 없음\]' "$log" || true)
absent_expected=$(printf '%s\n' "$absent_lines" | grep -E "$expected_absent" || true)
absent_unexpected=$(printf '%s\n' "$absent_lines" | grep -vE "$expected_absent" | grep -v '^$' || true)
wrong=$(count_lines '^ *\[틀림\]' "$log")
failed_checks=$(count_lines '^ *\[실패\]' "$log")
cleaned=$(count_lines '^ *\[정리' "$log")
right=$(count_lines '^ *\[맞음\]' "$log")
confirmed_checks=$(count_lines '^ *\[확인\]' "$log")
negative_right=$(count_lines '^\[맞음\]' "$negative_log")
negative_wrong=$(count_lines '^\[틀림\]' "$negative_log")
unexpected_count=$(printf '%s\n' "$absent_unexpected" | grep -c . || true)
expected_count=$(printf '%s\n' "$absent_expected" | grep -c . || true)
echo
echo "== 요약"
echo "본 실행: 맞음 $right, 틀림 $wrong, 확인 $confirmed_checks, 실패 $failed_checks, 정리 $cleaned, 실패한 단계 $main_failed"
echo "음성 시험: 맞음 $negative_right, 틀림 $negative_wrong"
echo "해당 없음: 예상 $expected_count, 예상 밖 $unexpected_count"
[ -z "$absent_expected" ] || printf '%s\n' "$absent_expected" | sed 's/^ */  (예상) /'
[ -z "$absent_unexpected" ] || printf '%s\n' "$absent_unexpected" | sed 's/^ */  (예상 밖) /'
finished=yes
if [ "$wrong" -eq 0 ] && [ "$failed_checks" -eq 0 ] && [ "$main_failed" -eq 0 ] \
    && [ "$negative_wrong" -eq 0 ] && [ "$negative_right" -gt 0 ] && [ "$unexpected_count" -eq 0 ]; then
    echo "판정 조건 충족: 틀림 0, 실패 0, 음성 시험 틀림 0, 예상 밖 해당 없음 0"
    exit 0
fi
echo "판정 조건 미충족: 위 숫자와 [틀림], [실패], (예상 밖) 줄을 확인하세요"
exit 1
# <<< 요약
