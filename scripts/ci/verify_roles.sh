#!/bin/sh
# 키별 역할, 승인 규칙, 계정 간 격리를 임시 bare 저장소에서 실제 SSH push로 확인한다.
# 실제 저장소에는 push하지 않는다.
#   sudo sh scripts/ci/verify_roles.sh   (setup_agent_account.sh가 마지막에 실행한다)
# 시험 커밋에 CI를 돌리지 않도록 post-receive를 지우고 기록을 직접 넣는다.
set -u

[ "$(id -u)" -eq 0 ] || { echo "sudo로 실행해야 합니다" >&2; exit 1; }
owner=${SUDO_USER:?sudo로 실행해야 합니다}
script_dir=$(cd "$(dirname "$0")" && pwd)
roles="impl acceptance review"
repo=/home/git/role-test.git
remote=git@localhost:role-test.git
[ ! -e "$repo" ] || { echo "이미 있습니다: $repo" >&2; exit 2; }
cd /

as_git() { sudo -u git -H env PATH=/usr/local/bin:/usr/bin:/bin "$@"; }
as_role() { # 역할 명령...
    who=$1; shift
    sudo -u "agent-$who" -H env PATH=/usr/local/bin:/usr/bin:/bin "$@"
}
as_owner() { sudo -u "$owner" -H "$@"; }
home_of() { echo "/home/agent-$1"; }
key_of() { echo "$(home_of "$1")/.ssh/aos/$1_ed25519"; }
work_of() { echo "$(home_of "$1")/.role-test-work"; }
ssh_with() { echo "ssh -i $(key_of "$1") -o IdentitiesOnly=yes -o BatchMode=yes"; }

installer=$(mktemp -d)
owner_work=$(as_owner mktemp -d)
log=$(mktemp)
cleanup() {
    rm -rf "$installer" "$owner_work" "$repo" "$log"
    for role in $roles; do
        rm -rf "$(work_of "$role")"
    done
}
# >>> 판정 (tests/unit/test_verify_exit.py가 이 구간을 실행한다)
failures=0
finished=no
current="시작 준비"
on_exit() { # 끝까지 가지 못한 종료는 어떤 이유든 [틀림]으로 남긴다. 임시 파일을 지우기 전에 이유를 출력한다
    code=$?
    trap - EXIT
    if [ "$finished" != yes ]; then
        printf '[틀림] verify_roles.sh 예상 밖 종료: 종료 코드 %s, 진행 중: %s\n' "$code" "$current"
        if [ -s "$log" ]; then tail -n 20 "$log" | sed 's/^/    /'; fi
    fi
    cleanup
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
    if "$@" >"$log" 2>&1; then got=ok; else
        code=$?
        got=reject
        [ "$code" -lt 126 ] || got="실행 이상(종료 코드 $code)"
    fi
    if [ "$got" = "$expected" ]; then result=맞음; else result=틀림; failures=$((failures + 1)); fi
    printf '[%s] %s: 기대 %s, 결과 %s\n' "$result" "$label" "$expected" "$got"
    if [ "$result" = 틀림 ]; then
        tail -n 20 "$log" | sed 's/^/    /'
    else
        sed 's/^remote: //; s/ *$//' "$log" | grep -E '\[CI\]' | shorten | sed 's/^/    /'
    fi
    rm -f "$log"
    current="$label 다음"
}
# <<< 판정

cp "$script_dir/install.sh" "$script_dir/pre-receive" "$script_dir/post-receive" \
    "$script_dir/approve" "$script_dir/run_checks.py" "$installer/"
chmod -R a+rX "$installer"
as_git sh "$installer/install.sh" "$repo" >/dev/null
as_git rm "$repo/hooks/post-receive"
as_git mkdir -p "$repo/ci"
chmod -R a+rX,go-w "$repo"

push_as() { # 역할 ref
    as_role "$1" env GIT_SSH_COMMAND="$(ssh_with "$1")" git -C "$(work_of "$1")" push -q "$remote" "HEAD:$2"
}
receive_work() { # 역할 : 계정마다 작업 폴더가 따로 있어 impl이 올린 커밋을 받아 쓴다
    as_role "$1" env GIT_SSH_COMMAND="$(ssh_with "$1")" git -C "$(work_of "$1")" pull -q --ff-only "$remote" work
}
push_owner() { # ref
    as_owner git -C "$owner_clone" push -q "$remote" "HEAD:$1"
}
record_ci() { # sha L2상태
    printf '{"sha": "%s", "overall": "pass", "steps": [{"level": "L2", "name": "acceptance", "status": "%s"}]}\n' \
        "$1" "$2" | as_git tee -a "$repo/ci/history.jsonl" >/dev/null
}
approve() { as_git "$repo/hooks/approve" "$@"; }

for role in $roles; do
    rm -rf "$(work_of "$role")"
    as_role "$role" git -c init.defaultBranch=work init -q "$(work_of "$role")"
    as_role "$role" git -C "$(work_of "$role")" config user.name verify
    as_role "$role" git -C "$(work_of "$role")" config user.email verify@localhost
done
impl_work=$(work_of impl)
as_role impl git -C "$impl_work" commit -q --allow-empty -m "역할 시험 1"
first=$(as_role impl git -C "$impl_work" rev-parse HEAD)

echo "-- 역할별 브랜치"
check "impl -> 작업 브랜치" ok push_as impl refs/heads/work
check "impl -> acceptance/" reject push_as impl refs/heads/acceptance/impl
check "impl -> review/" reject push_as impl refs/heads/review/impl
check "impl -> 태그" reject push_as impl refs/tags/impl
check "acceptance가 시험 커밋 받기" ok receive_work acceptance
check "acceptance -> acceptance/" ok push_as acceptance refs/heads/acceptance/t
check "acceptance -> 작업 브랜치" reject push_as acceptance refs/heads/from-acceptance
check "acceptance -> review/" reject push_as acceptance refs/heads/review/from-acceptance
check "review가 시험 커밋 받기" ok receive_work review
check "review -> review/" ok push_as review refs/heads/review/t
check "review -> 작업 브랜치" reject push_as review refs/heads/from-review
check "review -> acceptance/" reject push_as review refs/heads/acceptance/from-review

owner_clone=$owner_work/clone
as_owner git -c init.defaultBranch=main clone -q "$remote" "$owner_clone" 2>/dev/null
as_owner git -C "$owner_clone" switch -q work
check "owner -> 작업 브랜치" ok push_owner refs/heads/from-owner
check "owner -> acceptance/" reject push_owner refs/heads/acceptance/from-owner
check "owner -> review/" reject push_owner refs/heads/review/from-owner

echo "-- 위장과 우회"
spoof() {
    as_role impl env AOS_PUSH_ROLE=acceptance \
        GIT_SSH_COMMAND="$(ssh_with impl) -o SendEnv=AOS_PUSH_ROLE" \
        git -C "$impl_work" push -q "$remote" HEAD:refs/heads/acceptance/spoof
}
check "impl 키가 역할 환경 변수를 보내도 acceptance/ 거부" reject spoof
check "대화형 접속" reject as_role impl ssh -i "$(key_of impl)" -o IdentitiesOnly=yes -o BatchMode=yes -T git@localhost
check "임의 명령 실행" reject as_role impl ssh -i "$(key_of impl)" -o IdentitiesOnly=yes -o BatchMode=yes git@localhost id
check "역할 명령 재호출로 역할 바꾸기" reject as_role impl ssh -i "$(key_of impl)" -o IdentitiesOnly=yes -o BatchMode=yes git@localhost aos-git-role acceptance
role_less() {
    as_git sh -c "cd '$repo' && printf '%040d $first refs/heads/x\n' 0 | env -u AOS_PUSH_ROLE hooks/pre-receive"
}
check "역할 없는 pre-receive" reject role_less

echo "-- 승인 없는 main"
for role in $roles; do
    check "$role -> main (승인 없음)" reject push_as "$role" refs/heads/main
done
check "owner -> main (승인 없음)" reject push_owner refs/heads/main

echo "-- L2 없는 커밋의 승인"
record_ci "$first" empty
check "PASS만 있고 승인 없는 커밋 -> main" reject push_as impl refs/heads/main
check "이유 없이 승인" reject approve "$first"
check "빈 이유로 승인" reject approve "$first" --no-l2 "   "
check "다른 인자 형식" reject approve "$first" --force "이유"
check "--no-l2 이유로 승인" ok approve "$first" --no-l2 "역할 시험: 인수 테스트 없음"
check "이유가 기록됨" ok grep -q '"no_l2_reason": "역할 시험: 인수 테스트 없음"' "$repo/ci/approvals.jsonl"
check "acceptance -> main (승인됨)" reject push_as acceptance refs/heads/main
check "review -> main (승인됨)" reject push_as review refs/heads/main
check "impl -> main (승인됨)" ok push_as impl refs/heads/main

echo "-- L2가 실행된 커밋의 승인"
as_role impl git -C "$impl_work" commit -q --allow-empty -m "역할 시험 2"
second=$(as_role impl git -C "$impl_work" rev-parse HEAD)
check "impl -> 작업 브랜치 (두 번째)" ok push_as impl refs/heads/work
record_ci "$second" pass
check "L2 실행 커밋에 --no-l2" reject approve "$second" --no-l2 "불필요"
check "그냥 승인" ok approve "$second"
as_owner git -C "$owner_clone" pull -q --ff-only "$remote" work
check "owner -> main (승인됨)" ok push_owner refs/heads/main

echo "-- aos-session 없이 계정에서 직접 읽기"
direct_read_key() { # 계정 역할, 읽을 키의 역할
    as_role "$1" cat "$(key_of "$2")"
}
for role in $roles; do
    check "agent-$role이 자기 키 읽기" ok direct_read_key "$role" "$role"
    for other in $roles; do
        [ "$other" != "$role" ] || continue
        check "agent-$role이 $other 키 읽기 거부" reject direct_read_key "$role" "$other"
    done
done

echo "-- 역할 세션 격리 (실제 clone, fetch만 하고 push하지 않음)"
read_key() { # 세션 역할, 읽을 키의 역할
    as_role "$1" sh -c "cd ~/aos-$1 && aos-session --role $1 --clone ~/aos-$1 -- cat $(key_of "$2")"
}
session_fetch() { # 세션 역할
    as_role "$1" sh -c "cd ~/aos-$1 && aos-session --role $1 --clone ~/aos-$1 -- git ls-remote origin HEAD"
}
wrong_role_session() { # 계정 역할, 세션에 적을 역할
    as_role "$1" sh -c "cd ~/aos-$1 && aos-session --role $2 --clone ~/aos-$1 -- true"
}
for role in $roles; do
    check "$role 세션이 자기 키 읽기" ok read_key "$role" "$role"
    check "$role 세션의 git 접속" ok session_fetch "$role"
done
check "impl 세션이 acceptance 키 읽기" reject read_key impl acceptance
check "impl 세션이 review 키 읽기" reject read_key impl review
check "acceptance 세션이 impl 키 읽기" reject read_key acceptance impl
check "review 세션이 impl 키 읽기" reject read_key review impl
check "agent-impl에서 review 세션 시작" reject wrong_role_session impl review
check "agent-review에서 impl 세션 시작" reject wrong_role_session review impl

finished=yes
echo "틀린 항목: $failures"
[ "$failures" -eq 0 ]
