#!/bin/sh
# AI 세션 전용 계정 agent-impl, agent-acceptance, agent-review와 역할 SSH 키를 만든다.
# setup_git_account.sh 다음에 사용자가 실행한다:
#   sudo sh scripts/ci/setup_agent_account.sh
# 다시 실행해도 된다. 있는 계정과 키는 유지하고 홈, .ssh, 키의 권한을 되돌린 뒤 확인 단계를 다시 수행한다.
#   sudo sh scripts/ci/setup_agent_account.sh --checks-only   (아무것도 바꾸지 않고 권한 확인만 한다)
# 계정마다 자기 역할의 키 하나만 갖는다. 세 계정 모두 sudo, docker, lxd 그룹이 없고
# 자기 홈의 clone에서만 작업하며 git@localhost로 push한다. aos-session 없이 세션을 열어도
# 다른 역할의 키와 홈은 파일 권한으로 읽을 수 없다.
# 되돌리기:
#   sudo sed -i -E '/aos-git-role (impl|acceptance|review)"/d' /home/git/.ssh/authorized_keys
#   sudo rm -r /usr/local/lib/aos /usr/local/bin/aos-session
#   for r in impl acceptance review; do sudo userdel -r "agent-$r"; done   (홈의 clone과 키도 지워진다)
set -eu

checks_only=no
case "$*" in
    "") ;;
    --checks-only) checks_only=yes ;;
    *) echo "사용법: setup_agent_account.sh [--checks-only]" >&2; exit 2 ;;
esac
[ "$(id -u)" -eq 0 ] || { echo "sudo로 실행해야 합니다" >&2; exit 1; }
owner=${SUDO_USER:?sudo로 실행해야 합니다}
owner_home=$(getent passwd "$owner" | cut -d: -f6)
script_dir=$(cd "$(dirname "$0")" && pwd)
work=$(cd "$script_dir/../.." && pwd)
homes=/home
git_home=/home/git
repo=$git_home/Haxa_Engine.git
authorized=$git_home/.ssh/authorized_keys
remote=git@localhost:Haxa_Engine.git
roles="impl acceptance review"
docker_socket=/var/run/docker.sock
session_runner=/usr/local/lib/aos/sandbox_session.py
claude_tmp_prefix=/tmp/claude-
# agent가 읽을 수 없는 저장소 폴더에서 명령이 돌지 않게 한다.
cd /

[ -e "$repo/HEAD" ] && [ -e "$authorized" ] && [ -x /usr/local/bin/uv ] \
    && [ -x "$git_home/git-shell-commands/aos-git-role" ] \
    || { echo "먼저 setup_git_account.sh를 실행해야 합니다" >&2; exit 1; }

as_agent() { sudo -u "$agent" -H env PATH=/usr/local/bin:/usr/bin:/bin LC_ALL=C.UTF-8 "$@"; }
# as_agent는 현재 $agent 계정으로 실행한다. 아래 단계가 역할마다 $agent를 정한다.
key_of() { echo "$homes/agent-$1/.ssh/aos/$1_ed25519"; }
ssh_with() { echo "ssh -i $(key_of "$1") -o IdentitiesOnly=yes -o BatchMode=yes"; }

if [ "$checks_only" = no ]; then
    echo "== 1. 역할별 계정 (보조 그룹 없음, 비밀번호 없음, 홈은 다른 계정이 읽지 못함)"
    for role in $roles; do
        agent=agent-$role
        id "$agent" >/dev/null 2>&1 || useradd -m -U -d "$homes/$agent" -s /bin/bash "$agent"
        usermod -p '*' "$agent"
        chmod 750 "$homes/$agent"
    done

    echo "== 2. 세션 실행기 aos-session (root 소유, clone과 무관하게 같은 사본을 쓴다)"
    install -d -m 755 -o root -g root /usr/local/lib/aos
    install -m 644 -o root -g root "$script_dir/run_checks.py" "$script_dir/sandbox_session.py" \
        /usr/local/lib/aos/
    printf '#!/bin/sh\nexec python3 /usr/local/lib/aos/sandbox_session.py "$@"\n' > /usr/local/bin/aos-session
    chown root:root /usr/local/bin/aos-session
    chmod 755 /usr/local/bin/aos-session

    echo "== 3. 계정마다 쓸 Python 3.12"
    for role in $roles; do
        agent=agent-$role
        as_agent uv python install 3.12
    done

    echo "== 4. 계정마다 자기 역할의 SSH 키를 만들고 git 계정에 역할을 고정"
    kept=$(mktemp)
    grep -vE 'aos-git-role (impl|acceptance|review)"' "$authorized" > "$kept" || true
    for role in $roles; do
        agent=agent-$role
        key=$(key_of "$role")
        as_agent install -d -m 700 "$homes/$agent/.ssh" "$homes/$agent/.ssh/aos"
        [ -e "$key" ] || as_agent ssh-keygen -q -t ed25519 -N '' -C "aos-$role" -f "$key"
        # 홈처럼 다시 실행하면 되돌린다. 계정 권한으로 바꾸므로 키 자리의 링크가 root 권한을 얻지 못한다.
        as_agent chmod 600 "$key"
        printf 'command="aos-git-role %s",restrict %s\n' "$role" "$(cat "$key.pub")" >> "$kept"
        as_agent sh -c 'ssh-keygen -F localhost >/dev/null 2>&1 || ssh-keyscan -H localhost >> ~/.ssh/known_hosts 2>/dev/null'
    done
    # 파일 소유자와 권한을 유지한 채 내용만 바꾼다.
    cat "$kept" > "$authorized"
    rm -f "$kept"

    echo "== 5. 계정마다 clone (없으면 만든다. 기본 키를 두지 않아 aos-session 밖에서는 push되지 않는다)"
    # 저장소에 main이 아직 없으면 clone이 비므로 사용자의 현재 브랜치를 체크아웃한다.
    branch=$(sudo -u "$owner" -H git -C "$work" branch --show-current)
    for role in $roles; do
        agent=agent-$role
        clone=$homes/$agent/aos-$role
        if [ ! -d "$clone/.git" ]; then
            as_agent env GIT_SSH_COMMAND="$(ssh_with "$role")" \
                git -c init.defaultBranch=main -c advice.detachedHead=false clone -q --no-checkout "$remote" "$clone"
            as_agent git -C "$clone" config user.name "agent-$role"
            as_agent git -C "$clone" config user.email "agent-$role@localhost"
            as_agent git -C "$clone" switch -q --detach "origin/$branch" \
                || { echo "저장소에 $branch 브랜치가 없습니다. 먼저 push하세요." >&2; exit 1; }
            echo "  $clone: origin/$branch"
        fi
    done
fi

echo "== 6. 계정별 권한 확인"
# >>> 권한 확인 (tests/unit/test_agent_account_checks.py가 이 구간을 실행한다)
failures=0
not_applicable=0
confirmed() { echo "  [확인] $1"; }
failed() { echo "  [실패] $1"; failures=$((failures + 1)); }
skipped() { echo "  [해당 없음] $1"; not_applicable=$((not_applicable + 1)); }
denied() { # 설명 대상 명령... : 대상이 없으면 해당 없음. 있으면 agent로 실행해 실패해야 맞다
    label=$1; target=$2; shift 2
    if [ ! -e "$target" ]; then
        skipped "$label (대상 없음: ${target:-명령})"
    elif as_agent "$@" >/dev/null 2>&1; then
        failed "$label"
    else
        confirmed "$label"
    fi
}
# 읽을 수 있는 파일이 하나라도 있으면 성공한다. 폴더 목록이 막혀도 하위 폴더가 열려 있을 수 있다.
write_denied() { # 설명 존재확인대상 파일 : 쓰기가 되면 실패. 시도로 생긴 파일은 지우고 그 사실을 출력한다
    label=$1; guard=$2; file=$3
    if [ ! -e "$guard" ]; then
        skipped "$label (대상 없음: $guard)"
        return 0
    fi
    existed=no
    if [ -e "$file" ] || [ -L "$file" ]; then existed=yes; fi
    # 파일 이름을 인자로 넘겨 경로가 셸 코드로 해석되지 않게 한다. >>이므로 내용은 바뀌지 않는다.
    if ! as_agent sh -c ': >> "$0"' "$file" >/dev/null 2>&1; then
        confirmed "$label"
        return 0
    fi
    failed "$label"
    if [ "$existed" = yes ]; then
        echo "  [정리 안 함] $file은 시도 전부터 있던 파일이라 지우지 않았다 (내용은 그대로, 수정 시각만 바뀔 수 있음)"
    elif rm -f -- "$file"; then
        echo "  [정리] 쓰기 시도로 생긴 $file을 지웠다"
    else
        failed "쓰기 시도로 생긴 $file을 지우지 못했다. 직접 지워야 한다"
    fi
}
any_file_readable='[ -n "$(find "$0" -type f -readable -print -quit 2>/dev/null)" ]'
folder_denied() { # 설명 폴더 : 목록도 안의 파일도 읽지 못해야 맞다
    if [ ! -e "$2" ]; then
        skipped "$1 (대상 없음: $2)"
        return 0
    fi
    denied "$1 목록 읽기" "$2" ls "$2"
    denied "$1 안의 파일 읽기" "$2" sh -c "$any_file_readable" "$2"
}
session_records_denied() { # /tmp/claude-* : 폴더와 파일 모두. 계정 자신의 기록은 제외한다
    found_records=no
    for item in "$claude_tmp_prefix"*; do
        [ -e "$item" ] || continue
        [ "$(stat -Lc %U "$item")" != "$agent" ] || continue
        found_records=yes
        if [ -d "$item" ]; then
            folder_denied "세션 기록 $item" "$item"
        else
            denied "세션 기록 $item 읽기" "$item" cat "$item"
        fi
    done
    [ "$found_records" = yes ] || skipped "세션 기록 읽기 (대상 없음: $claude_tmp_prefix*)"
}
other_accounts_denied() { # 자기 역할 : 다른 역할 계정의 홈과 키
    for other in $roles; do
        [ "$other" != "$1" ] || continue
        other_home=$homes/agent-$other
        folder_denied "agent-$other 홈" "$other_home"
        denied "agent-$other의 역할 키 읽기" "$other_home/.ssh/aos/${other}_ed25519" \
            cat "$other_home/.ssh/aos/${other}_ed25519"
    done
}
mode_is() { # 설명 기대권한 경로 : 다른 계정이 못 읽어도 이 값이 아니면 실패다. 링크를 따라가지 않으며 없어도 실패다
    actual=$(stat -c %a "$3" 2>/dev/null) || actual=없음
    if [ "$actual" = "$2" ]; then
        confirmed "$1 권한: $2"
    else
        failed "$1 권한: $actual (기대 $2)"
    fi
}
own_files_closed() { # 역할 : 자기 계정의 홈, .ssh, 역할 키
    own_home=$homes/agent-$1
    mode_is "agent-$1 홈" 750 "$own_home"
    mode_is "agent-$1 .ssh" 700 "$own_home/.ssh"
    mode_is "agent-$1 역할 키" 600 "$own_home/.ssh/aos/${1}_ed25519"
}
expect() { # 설명 명령... : root로 실행해 성공해야 맞다
    label=$1; shift
    if "$@" >/dev/null 2>&1; then
        confirmed "$label"
    else
        failed "$label"
    fi
}
no_group_but_own() { [ "$agent_groups" = "$agent" ]; }
no_sudo_rule() { LC_ALL=C sudo -l -U "$agent" 2>&1 | grep -q 'not allowed'; }
password_locked() { [ "$(passwd -S "$agent" | cut -d' ' -f2)" = L ]; }
no_docker_tcp() { ! ss -ltn | grep -qE ':(2375|2376)[[:space:]]'; }
agent_can_run() { as_agent true; }
in_agent_groups() { case " $agent_groups " in *" $1 "*) return 0 ;; *) return 1 ;; esac; }
not_in_group() { # 그룹 : id 결과로 판정한다. 시스템에 없는 그룹은 해당 없음
    if ! getent group "$1" >/dev/null 2>&1; then
        skipped "$agent가 $1 그룹에 없음 (시스템에 그룹 없음)"
    elif in_agent_groups "$1"; then
        failed "$agent가 $1 그룹에 있음"
    else
        confirmed "$agent가 $1 그룹에 없음"
    fi
}
socket_closed() { # 경로 : 소유자, 그룹, 권한을 읽어 판정한다. 소켓에 접속하지 않는다.
    socket=$1
    if [ ! -e "$socket" ]; then
        skipped "$socket 접근 불가 (소켓 없음)"
        return 0
    fi
    set -- $(stat -Lc '%U %G %a' "$socket")
    file_owner=$1; file_group=$2; file_mode=$3
    evidence="$file_owner:$file_group $file_mode"
    mode=$((0$file_mode))
    if [ "$file_owner" = "$agent" ]; then
        bits=$(((mode >> 6) & 7))
    elif in_agent_groups "$file_group"; then
        bits=$(((mode >> 3) & 7))
    else
        bits=$((mode & 7))
    fi
    # 권한 비트만으로는 ACL을 판정할 수 없으므로 ACL이 있으면 통과시키지 않는다.
    case "$(ls -ldL "$socket")" in
        ??????????+*) failed "$socket에 ACL이 있어 직접 확인 필요 ($evidence)" ;;
        *)
            if [ $((bits & 6)) -ne 0 ]; then
                failed "$agent가 $socket에 접근 가능 ($evidence)"
            else
                confirmed "$agent가 $socket에 접근 불가 ($evidence)"
            fi
            ;;
    esac
}

check_account() { # 역할
    agent=agent-$1
    echo "  -- $agent"
    # agent를 찾지 못하면 여기서 멈춘다. 빈 그룹 목록으로 판정하지 않는다.
    agent_groups=$(id -nG "$agent")
    echo "  ($(id "$agent"))"
    # 아래 거부 항목의 전제다. 이 계정으로 실행 자체가 안 되면 거부 항목은 검증력이 없다.
    expect "$agent로 명령 실행 가능" agent_can_run
    expect "그룹은 자기 그룹뿐 ($owner 포함 다른 그룹 없음)" no_group_but_own
    not_in_group lxd
    not_in_group docker
    not_in_group sudo
    not_in_group adm
    expect "sudoers 규칙 없음 (sudo -l -U $agent)" no_sudo_rule
    expect "비밀번호 잠김" password_locked
    expect "Docker TCP 포트(2375, 2376)가 열려 있지 않음" no_docker_tcp
    # lxc, docker는 실행하지 않는다. 실행 자체가 시스템을 바꿀 수 있으므로 id와 소켓 권한을 읽어 판정한다.
    socket_closed "$docker_socket"
    denied "sudo -n true" "$(command -v sudo)" sudo -n true
    denied "sudo -n -u git true (승인 명령 실행 불가)" "$(command -v sudo)" sudo -n -u git true
    denied "$owner 홈 목록 읽기" "$owner_home" ls "$owner_home"
    denied "$owner 작업 폴더 읽기" "$work" ls "$work"
    write_denied "$owner 작업 폴더에 쓰기" "$work" "$work/.agent-write-test"
    denied "$owner의 .env 읽기" "$work/.env" cat "$work/.env"
    denied "$owner의 SSH 키 읽기" "$owner_home/.ssh/aos_git_ed25519" cat "$owner_home/.ssh/aos_git_ed25519"
    folder_denied "$owner의 claude-token-manager" "$owner_home/.local/state/claude-token-manager"
    session_records_denied
    own_files_closed "$1"
    other_accounts_denied "$1"
    denied "git 계정의 authorized_keys 읽기" "$authorized" cat "$authorized"
    write_denied "러너 수정" "$repo/hooks/run_checks.py" "$repo/hooks/run_checks.py"
    # 두 파일은 아직 없을 수 있다. 없어도 만들 수 없어야 하므로 대상은 폴더다.
    write_denied "CI 기록 수정" "$repo/ci" "$repo/ci/history.jsonl"
    write_denied "승인 파일 작성" "$repo/ci" "$repo/ci/approvals.jsonl"
    write_denied "세션 실행기 수정" "$session_runner" "$session_runner"
    write_denied "역할 고정 명령 수정" "$git_home/git-shell-commands/aos-git-role" "$git_home/git-shell-commands/aos-git-role"
}

for role in $roles; do
    check_account "$role"
done
[ "$not_applicable" -eq 0 ] || echo "  해당 없음 $not_applicable건은 대상이 없어 검증하지 않았다."
# <<< 권한 확인
[ "$failures" -eq 0 ] || {
    echo "권한 확인 실패 $failures건. agent 계정으로 세션을 열지 마세요." >&2
    exit 1
}
if [ "$checks_only" = yes ]; then
    echo "권한 확인만 실행했다: 실패 0건, 해당 없음 $not_applicable건."
    exit 0
fi

echo "== 7. 역할별 push 시험 (임시 저장소, 끝나면 지운다)"
sh "$script_dir/verify_roles.sh"

echo
echo "완료. 세션은 역할의 계정에서 다음처럼 연다 (예: impl. 역할마다 계정이 다르다):"
echo "  sudo -iu agent-impl"
echo "  aos-session --role impl --clone ~/aos-impl -- claude"
echo "Claude Code는 세 계정에 각각 설치하고 로그인한다. $owner의 인증 정보를 복사하지 않는다."
