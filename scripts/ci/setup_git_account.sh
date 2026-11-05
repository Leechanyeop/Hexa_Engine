#!/bin/sh
# bare 저장소, hook, CI 기록을 git 계정으로 옮기고 push를 SSH로 바꾼다. 사용자가 직접 실행한다:
#   sudo sh scripts/ci/setup_git_account.sh
# 그다음 AI 세션 계정을 만든다: sudo sh scripts/ci/setup_agent_account.sh
# 실행 전: 진행 중인 push가 없어야 한다. 원래 저장소는 지우지 않고 <이름>.migrated로 남긴다.
# 되돌리기:
#   chmod -R u+w ~/git/Haxa_Engine.git.migrated && mv ~/git/Haxa_Engine.git.migrated ~/git/Haxa_Engine.git
#   git -C <저장소> remote set-url origin ~/git/Haxa_Engine.git
#   sudo userdel -r git   (이전 뒤 쌓인 기록과 push도 함께 지워진다)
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
sshd -T 2>/dev/null | grep -iE '^(allowusers|allowgroups|denyusers) ' || true

echo
echo "== 남은 우회 경로 (이 스크립트가 바꾸지 않음)"
id -nG "$owner" | tr ' ' '\n' | grep -E '^(docker|lxd)$' \
    | sed "s/^/  $owner가 그룹에 있음: /; s/$/ (AI 세션은 $owner에서 열지 않는다)/" || true
sudo -l -U "$owner" | grep NOPASSWD | sed 's/^/  비밀번호 없는 sudo: /' || true
echo
echo "완료. 다음으로 hook 시험과 agent 계정 설정:"
echo "  sh scripts/ci/verify_hooks.sh git@localhost:hook-test.git $test_repo sudo"
echo "  sudo sh scripts/ci/setup_agent_account.sh"
