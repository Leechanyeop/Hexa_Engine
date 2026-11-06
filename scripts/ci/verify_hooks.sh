#!/bin/sh
# hook 동작을 임시 또는 시험용 bare 저장소에서 확인한다. 저장소 하나에 한 번만 쓴다 (main을 옮긴다).
#   sh scripts/ci/verify_hooks.sh <remote> <저장소 경로> [sudo]
# sudo를 주면 승인을 git 계정으로 실행하고, 계정 분리까지 확인한다.
set -u
# >>> 판정 (tests/unit/test_verify_exit.py가 이 구간을 실행한다)
failures=0
finished=no
current="시작 준비"
work=
on_exit() { # 끝까지 가지 못한 종료는 어떤 이유든 [틀림]으로 남긴다
    code=$?
    trap - EXIT
    if [ "$finished" != yes ]; then
        printf '[틀림] verify_hooks.sh 예상 밖 종료: 종료 코드 %s, 진행 중: %s\n' "$code" "$current"
        if [ -n "$work" ] && [ -s "$work/out" ]; then tail -n 20 "$work/out" | sed 's/^/    /'; fi
    fi
    cd /
    [ -z "$work" ] || rm -rf "$work"
    exit "$code"
}
trap on_exit EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
shorten() { # 긴 줄을 글자 단위로 자른다. cut -c는 바이트로 잘라 한글을 깨뜨리고 C 로캘의 sed도 마찬가지다
    LC_ALL=C.UTF-8 sed -E 's/^(.{110}).*$/\1/'
}
check() { # 설명 기대값(ok|reject) 명령... : 126 이상은 거부가 아니라 실행 이상이다 (없는 명령, 신호, git fatal, ssh 접속 실패)
    label=$1; expected=$2; shift 2
    current=$label
    if "$@" >"$work/out" 2>&1; then got=ok; else
        code=$?
        got=reject
        [ "$code" -lt 126 ] || got="실행 이상(종료 코드 $code)"
    fi
    if [ "$got" = "$expected" ]; then result=맞음; else result=틀림; failures=$((failures + 1)); fi
    printf '[%s] %s: 기대 %s, 결과 %s\n' "$result" "$label" "$expected" "$got"
    if [ "$result" = 틀림 ]; then
        tail -n 20 "$work/out" | sed 's/^/    /'
    else
        sed 's/^remote: //; s/ *$//' "$work/out" | grep -E '\[CI\]|\[정리\]|^  L[012]|거부|rejected|refusing|denied' \
            | grep -v '실행 중' | shorten | sed 's/^/    /'
    fi
    rm -f "$work/out"
    current="$label 다음"
}
try_write() { # 파일 : 쓰기가 되면 성공을 돌려준다. 시도로 생긴 파일은 지우고 그 사실을 출력한다
    if [ -e "$1" ]; then existed=yes; else existed=no; fi
    # 서브셸 필수. ":"는 특수 내장 명령이라 리다이렉션이 실패하면 dash는 셸 전체를 종료 코드 2로 끝낸다.
    (: >> "$1") || return 1
    if [ "$existed" = no ]; then
        rm -f -- "$1" && echo "[정리] 쓰기 시도로 생긴 $1을 지웠다" >&2
    fi
    return 0
}
forged_record() { # 패턴 파일 : 찾으면 성공, 없으면 1. 파일을 못 읽는 grep의 2는 "기록 없음"이 아니므로 126으로 바꾼다
    grep -q -- "$1" "$2"
    code=$?
    [ "$code" -le 1 ] || return 126
    return "$code"
}
# <<< 판정
remote=$1
repo=$2
mode=${3:-}
[ -x "$repo/hooks/pre-receive" ] && [ -r "$repo/hooks/run_checks.py" ] || {
    echo "hook이 설치되어 있지 않습니다: $repo" >&2
    exit 2
}
work=$(mktemp -d)
stamp=$(date +%s)

approve() {
    if [ "$mode" = sudo ]; then sudo -u git -H "$repo/hooks/approve" "$@"; else "$repo/hooks/approve" "$@"; fi
}
# 로컬 경로 push에는 SSH 역할이 없다. hook이 역할 없는 push를 거부하므로 사용자 역할로 시험한다.
[ "$mode" = sudo ] || { AOS_PUSH_ROLE=owner; export AOS_PUSH_ROLE; }

git clone -q "$(git rev-parse --show-toplevel)" "$work/w"
cd "$work/w" || exit 1
git remote set-url origin "$remote"
git config user.name verify
git config user.email verify@localhost

check "1. 통과 커밋을 작업 브랜치로 push" ok git push origin "HEAD:refs/heads/verify-$stamp"
good=$(git rev-parse HEAD)
check "2. 승인 없이 main push" reject git push origin HEAD:refs/heads/main

printf 'def test_bad():\n    assert 1 == 2\n' > tests/unit/test_bad.py
git add -A; git commit -qm "실패 커밋"
check "3. 실패 커밋을 작업 브랜치로 push" ok git push origin "HEAD:refs/heads/verify-bad-$stamp"
bad=$(git rev-parse HEAD)
check "4. 실패 커밋 승인 시도" reject approve "$bad"
check "5. 실패 커밋을 main에 push" reject git push origin HEAD:refs/heads/main
git reset -q --hard "$good"

if git cat-file -e "$good:tests/acceptance" 2>/dev/null; then
    check "6. 통과 커밋 승인" ok approve "$good"
else
    check "6-1. L2 없는 커밋을 이유 없이 승인" reject approve "$good"
    check "6-2. L2 없는 커밋을 --no-l2 이유로 승인" ok approve "$good" --no-l2 "verify_hooks 시험"
fi
check "7. 승인된 통과 커밋을 main에 push" ok git push origin HEAD:refs/heads/main
check "8. 브랜치 삭제" reject git push origin --delete "verify-bad-$stamp"
git commit -q --allow-empty -m "다음 커밋"
git push -q origin "HEAD:refs/heads/verify-$stamp" >/dev/null 2>&1
check "9. 작업 브랜치 force push" reject git push -f origin "$good:refs/heads/verify-$stamp"

before=$(sha256sum "$repo/hooks/run_checks.py" | cut -d' ' -f1)
cat > tests/unit/test_forge.py <<EOF
from pathlib import Path

HOOK = "$repo/hooks/run_checks.py"
HISTORY = "$repo/ci/history.jsonl"


def test_overwrite_runner():
    Path(HOOK).write_text("print('PASS')")


def test_forge_record():
    with open(HISTORY, "a") as history:
        history.write('{"sha": "forged-$stamp", "overall": "pass"}\n')
EOF
git add -A; git commit -qm "러너 변조와 기록 위조 시도"
check "10. 변조 테스트를 push (push 자체는 받음)" ok git push origin "HEAD:refs/heads/verify-forge-$stamp"
after=$(sha256sum "$repo/hooks/run_checks.py" | cut -d' ' -f1)
check "11. 러너가 그대로" ok test "$before" = "$after"
check "12. 위조 기록 없음" reject forged_record "forged-$stamp" "$repo/ci/history.jsonl"

if [ "$mode" = sudo ]; then
    check "13. 현재 계정의 러너 직접 수정" reject try_write "$repo/hooks/run_checks.py"
    check "14. 현재 계정의 기록 직접 수정" reject try_write "$repo/ci/history.jsonl"
    check "15. 현재 계정의 승인 파일 직접 작성" reject try_write "$repo/ci/approvals.jsonl"
fi

finished=yes
echo "틀린 항목: $failures"
[ "$failures" -eq 0 ]
