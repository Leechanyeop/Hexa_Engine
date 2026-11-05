#!/bin/sh
# bare 저장소, hook, CI 기록을 git 계정으로 옮기고 push를 SSH로 바꾼다. 사용자가 직접 실행한다:
#   sudo sh scripts/ci/setup_git_account.sh
# 그다음 AI 세션 계정을 만든다: sudo sh scripts/ci/setup_agent_account.sh
# 실행 전: 진행 중인 push가 없어야 한다. 원래 저장소는 지우지 않고 <이름>.migrated로 남긴다.
# 사전 확인: 아무것도 바꾸기 전에 sshd -T로 git 계정의 설정을 읽어 AllowUsers, AllowGroups,
#   DenyUsers, DenyGroups, PubkeyAuthentication과 22번 포트를 확인한다. 맞지 않으면 설정을 바꾸지
#   않고 멈춘다. sshd 설정은 사용자가 고친다.
# 다 끝난 뒤 되돌리기:
#   chmod -R u+w ~/git/Haxa_Engine.git.migrated && mv ~/git/Haxa_Engine.git.migrated ~/git/Haxa_Engine.git
#   git -C <저장소> remote set-url origin ~/git/Haxa_Engine.git
#   sudo userdel -r git   (이전 뒤 쌓인 기록과 push도 함께 지워진다)
#
# 실패 시 복구. 스크립트는 실패한 단계에서 멈추고, 마지막으로 출력된 "== N."이 그 단계다.
#   [A] 새 저장소 지우기. 3-5단계 실패 뒤 다시 실행하기 전에 필요하다 ("이미 있습니다"로 멈춘다).
#       sudo rm -rf /home/git/Haxa_Engine.git /home/git/hook-test.git
#       6단계가 끝난 뒤에는 쓰지 않는다. 이전 뒤의 push와 CI 기록은 새 저장소에만 있다.
#   사전 확인: 바뀐 것이 없다. 출력된 설정을 고치고 다시 실행한다.
#   1단계 (계정): 원인을 고치고 다시 실행한다. 있는 계정은 유지한다.
#   2단계 (uv, Python): 네트워크와 ~/.local/bin/uv를 확인하고 다시 실행한다.
#       git 계정과 /usr/local/bin/uv는 남아 있어도 된다. 원래 저장소는 그대로다.
#   3단계 (복사, hook): [A] 후 다시 실행한다. 원래 저장소는 그대로다. /tmp의 설치 임시 폴더가 남을 수 있다.
#   4단계 (역할 명령, 키): [A] 후 다시 실행한다. 만든 ~/.ssh/aos_git_ed25519와 ~/.ssh/config의
#       Match 블록은 그대로 다시 쓰고, authorized_keys는 새로 쓴다.
#   5단계 (SSH 접속): remote는 접속에 성공한 뒤에만 바뀌므로 그대로다. 아래로 원인을 찾아 고치고
#       [A] 후 다시 실행한다.
#       ssh -v -i ~/.ssh/aos_git_ed25519 -o IdentitiesOnly=yes git@localhost
#       sudo journalctl -u ssh -n 30
#   6단계 (이름 변경): remote는 이미 새 저장소를 가리킨다. 다시 실행하지 말고 남은 작업만 한다.
#       이름이 그대로면: mv ~/git/Haxa_Engine.git ~/git/Haxa_Engine.git.migrated
#       그다음 (이름이 바뀐 경우 포함): chmod -R a-w ~/git/Haxa_Engine.git.migrated
#       처음부터 다시 하려면 remote를 되돌린 뒤 (위 set-url) [A] 후 다시 실행한다. 이름이 이미 바뀌었으면
#       "다 끝난 뒤 되돌리기"의 첫 줄도 먼저 실행한다.
#   7단계 (쓰기 확인): 이전은 끝났지만 사용자가 새 저장소를 쓸 수 있어 hook을 우회할 수 있다. 다시 실행하지
#       말고 세션을 열기 전에 권한을 고친 뒤 test -w로 다시 확인한다.
#       sudo chown -R git:git /home/git/Haxa_Engine.git
#       sudo chmod -R a+rX,go-w /home/git/Haxa_Engine.git
set -eu

[ "$(id -u)" -eq 0 ] || { echo "sudo로 실행해야 합니다" >&2; exit 1; }
owner=${SUDO_USER:?sudo로 실행해야 합니다}
owner_home=$(getent passwd "$owner" | cut -d: -f6)
script_dir=$(cd "$(dirname "$0")" && pwd)
work=$(cd "$script_dir/../.." && pwd)
old_repo=$owner_home/git/Haxa_Engine.git
git_home=/home/git
repo=$git_home/Haxa_Engine.git
test_repo=$git_home/hook-test.git
key=$owner_home/.ssh/aos_git_ed25519
# git 계정이 읽을 수 없는 저장소 폴더에서 명령이 돌지 않게 한다.
cd /

[ -e "$old_repo/HEAD" ] || { echo "기존 저장소가 없습니다: $old_repo" >&2; exit 1; }
[ ! -e "$repo" ] || { echo "이미 있습니다: $repo" >&2; exit 1; }

as_owner() { sudo -u "$owner" -H "$@"; }
as_git() { sudo -u git -H env PATH=/usr/local/bin:/usr/bin:/bin "$@"; }

echo "== 사전 확인 (sshd -T, 아무것도 바꾸지 않음)"
# >>> 사전 확인 (tests/unit/test_git_account_preflight.py가 이 구간을 실행한다)
preflight_problems=0
problem() { echo "  [실패] $1"; preflight_problems=$((preflight_problems + 1)); }
sshd_values() { # 키워드 : sshd -T는 항목마다 한 줄씩 낼 수 있으므로 값을 한 줄로 모은다
    printf '%s\n' "$sshd_config" | awk -v key="$1" '$1 == key { for (i = 2; i <= NF; i++) printf "%s ", $i }'
}
user_matches() { # 패턴 목록에 git이 맞는지. user@host 형식이면 host가 localhost 접속에 맞아야 한다
    for pattern in $1; do
        case "$pattern" in
            *@*)
                host=${pattern#*@}
                case "git" in ${pattern%%@*}) ;; *) continue ;; esac
                case "127.0.0.1" in $host) return 0 ;; esac
                case "localhost" in $host) return 0 ;; esac
                ;;
            *)
                case "git" in $pattern) return 0 ;; esac
                ;;
        esac
    done
    return 1
}
group_matches() { # 패턴 목록에 git 계정의 그룹이 맞는지
    for pattern in $1; do
        for group in $git_groups; do
            case "$group" in $pattern) return 0 ;; esac
        done
    done
    return 1
}
# 패턴의 *가 현재 폴더의 파일 이름으로 펼쳐지지 않게 한다.
set -f
# 계정이 아직 없으면 useradd가 만들 자기 그룹 git으로 판정한다.
git_groups=$(id -nG git 2>/dev/null || echo git)
if sshd_config=$(sshd -T -C user=git,host=localhost,addr=127.0.0.1 2>&1); then
    allow_users=$(sshd_values allowusers)
    allow_groups=$(sshd_values allowgroups)
    deny_users=$(sshd_values denyusers)
    deny_groups=$(sshd_values denygroups)
    pubkey=$(sshd_values pubkeyauthentication)
    echo "  AllowUsers: ${allow_users:-(없음)}"
    echo "  AllowGroups: ${allow_groups:-(없음)}"
    echo "  DenyUsers: ${deny_users:-(없음)}"
    echo "  DenyGroups: ${deny_groups:-(없음)}"
    echo "  PubkeyAuthentication: ${pubkey:-(없음)}"
    if [ -n "$allow_users" ] && ! user_matches "$allow_users"; then
        problem "AllowUsers가 git@localhost 접속을 허용하지 않습니다"
    fi
    if [ -n "$allow_groups" ] && ! group_matches "$allow_groups"; then
        problem "AllowGroups에 git 계정의 그룹($git_groups)이 없습니다"
    fi
    if [ -n "$deny_users" ] && user_matches "$deny_users"; then
        problem "DenyUsers가 git@localhost 접속을 막습니다"
    fi
    if [ -n "$deny_groups" ] && group_matches "$deny_groups"; then
        problem "DenyGroups가 git 계정의 그룹($git_groups)을 막습니다"
    fi
    [ "$pubkey" = "yes " ] || problem "PubkeyAuthentication이 yes가 아닙니다"
    case " $(sshd_values port)" in
        *" 22 "*) ;;
        *) problem "sshd가 22번 포트를 쓰지 않습니다. 이 스크립트의 git@localhost는 22번으로 접속합니다" ;;
    esac
    ss -ltn | grep -qE '[:.]22[[:space:]]' || problem "22번 포트에서 수신하는 프로세스가 없습니다"
else
    problem "sshd -T 실패: $sshd_config"
fi
set +f
[ "$preflight_problems" -eq 0 ] || {
    echo "사전 확인 실패 $preflight_problems건. 아무것도 바꾸지 않았습니다." >&2
    echo "설정을 고친 뒤 sudo sshd -t로 문법을 확인하고 sshd를 다시 읽게 한 다음 다시 실행하세요." >&2
    exit 1
}
# <<< 사전 확인

echo "== 1. git 계정 (로그인 셸 git-shell, 비밀번호 없음)"
id git >/dev/null 2>&1 || useradd -m -d "$git_home" -s /usr/bin/git-shell git
usermod -p '*' git
chmod 755 "$git_home"

echo "== 2. git 계정이 쓸 uv와 Python 3.12"
[ -x /usr/local/bin/uv ] || install -m 755 "$(readlink -f "$owner_home/.local/bin/uv")" /usr/local/bin/uv
as_git uv python install 3.12

echo "== 3. 저장소 복사와 hook 설치"
cp -a "$old_repo" "$repo"
chown -R git:git "$repo"
installer=$(mktemp -d)
cp "$script_dir/install.sh" "$script_dir/pre-receive" "$script_dir/post-receive" \
    "$script_dir/approve" "$script_dir/run_checks.py" "$installer/"
chmod -R a+rX "$installer"
as_git sh "$installer/install.sh" "$repo"
as_git sh "$installer/install.sh" "$test_repo"
rm -rf "$installer"
# 기록을 읽을 수는 있어야 한다. 쓰기는 git 계정만 가능하다.
chmod -R a+rX,go-w "$repo" "$test_repo"

echo "== 4. 역할 고정 명령과 사용자 전용 SSH 키 (역할: owner)"
install -d -m 755 -o root -g root "$git_home/git-shell-commands"
install -m 755 -o root -g root "$script_dir/git-role" "$git_home/git-shell-commands/aos-git-role"
[ -e "$key" ] || as_owner ssh-keygen -q -t ed25519 -N '' -C aos-git-owner -f "$key"
install -d -m 700 -o git -g git "$git_home/.ssh"
printf 'command="aos-git-role owner",restrict %s\n' "$(cat "$key.pub")" \
    > "$git_home/.ssh/authorized_keys"
chown git:git "$git_home/.ssh/authorized_keys"
chmod 600 "$git_home/.ssh/authorized_keys"
config=$owner_home/.ssh/config
if ! as_owner grep -qs 'user git' "$config"; then
    printf '\nMatch host localhost user git\n    IdentityFile %s\n    IdentitiesOnly yes\n' "$key" \
        | as_owner tee -a "$config" >/dev/null
    chmod 600 "$config"
fi
as_owner sh -c 'ssh-keygen -F localhost >/dev/null 2>&1 || ssh-keyscan -H localhost >> ~/.ssh/known_hosts 2>/dev/null'

echo "== 5. SSH 접속 확인 후 remote 변경"
as_owner git ls-remote git@localhost:Haxa_Engine.git >/dev/null
as_owner git -C "$work" remote set-url origin git@localhost:Haxa_Engine.git

echo "== 6. 기존 저장소를 쓰지 못하게 이름 변경 (지우지 않음)"
mv "$old_repo" "$old_repo.migrated"
chmod -R a-w "$old_repo.migrated"

echo "== 7. 확인"
if as_owner test -w "$repo/hooks/run_checks.py" || as_owner test -w "$repo/ci"; then
    echo "실패: $owner가 $repo를 쓸 수 있습니다" >&2
    exit 1
fi
echo "$owner는 $repo에 쓸 수 없습니다"
as_owner git -C "$work" remote -v | head -1

echo
echo "== 남은 우회 경로 (이 스크립트가 바꾸지 않음)"
id -nG "$owner" | tr ' ' '\n' | grep -E '^(docker|lxd)$' \
    | sed "s/^/  $owner가 그룹에 있음: /; s/$/ (AI 세션은 $owner에서 열지 않는다)/" || true
sudo -l -U "$owner" | grep NOPASSWD | sed 's/^/  비밀번호 없는 sudo: /' || true
echo
echo "완료. 다음으로 hook 시험과 agent 계정 설정:"
echo "  sh scripts/ci/verify_hooks.sh git@localhost:hook-test.git $test_repo sudo"
echo "  sudo sh scripts/ci/setup_agent_account.sh"
