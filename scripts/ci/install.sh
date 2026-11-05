#!/bin/sh
# bare 저장소를 만들고(없으면) CI hook을 설치한다. 러너를 바꾼 뒤에는 다시 실행해야 적용된다.
set -eu
repo="${1:-/home/git/Haxa_Engine.git}"
source_dir=$(dirname "$0")
[ -e "$repo/HEAD" ] || git init --bare -b main "$repo"
install -m 755 "$source_dir/pre-receive" "$source_dir/post-receive" "$source_dir/approve" \
    "$source_dir/run_checks.py" "$repo/hooks/"
git --git-dir="$repo" config receive.denyDeletes true
git --git-dir="$repo" config receive.denyNonFastForwards true
echo "CI hook 설치: $repo/hooks"
