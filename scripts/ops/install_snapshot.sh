#!/usr/bin/env bash
# 운영 스냅샷 timer 설치 (사용자 단위, sudo 불필요). 소유: AOS.
#   bash scripts/ops/install_snapshot.sh
# 하는 일: snapshot.sh 사본을 ~/.local/share/hexad-ops/에, unit 두 개를 ~/.config/systemd/user/에 복사하고
# snapshot.timer를 켠다. linger는 바꾸지 않고 상태만 알려 준다.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
install -D -m 0755 "$here/snapshot.sh" "$HOME/.local/share/hexad-ops/snapshot.sh"
install -D -m 0644 "$here/systemd/snapshot.service" "$HOME/.config/systemd/user/snapshot.service"
install -D -m 0644 "$here/systemd/snapshot.timer" "$HOME/.config/systemd/user/snapshot.timer"
systemctl --user daemon-reload
systemctl --user enable --now snapshot.timer
systemctl --user list-timers snapshot.timer --no-pager
linger=$(loginctl show-user "$USER" -p Linger --value 2>/dev/null || echo unknown)
echo "linger: $linger"
if [ "$linger" != yes ]; then
    echo "로그아웃 뒤에도 돌게 하려면 직접 실행: sudo loginctl enable-linger $USER"
fi
