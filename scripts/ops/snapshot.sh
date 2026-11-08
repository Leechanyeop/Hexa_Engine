#!/usr/bin/env bash
# HEXAD 운영 스냅샷 (읽기 전용). 소유: AOS.
#
# 서버 상태를 텍스트로 ~/hexad_snapshot/ 에 쓴다. Syncthing이 이 폴더를 PC로 보낸다 (서버 쪽 Send Only).
# 수동 실행: bash scripts/ops/snapshot.sh   (즉시 1회)
# 주기 실행: systemd user timer (scripts/ops/systemd/), 설치는 scripts/ops/install_snapshot.sh
#
# 원칙
# - 읽기만 한다. 컨테이너, 서비스, 저장소, DB를 바꾸는 명령을 쓰지 않는다.
#   이 스크립트가 쓰는 곳은 OUT(스냅샷 폴더)과 STATE(작업 폴더) 두 곳뿐이다.
# - git은 로컬 상태만 읽는다. 원격과 통신하지 않고, GIT_OPTIONAL_LOCKS=0 으로 index도 건드리지 않는다.
# - 비밀값 파일(.env, accounts.yaml, protected/, ~/.ssh)은 읽지 않는다. 복사 대상은 아래 허용 목록뿐이다.
#   문서는 Git이 추적하는 docs/*.md와 루트 CLAUDE.md만 복사한다 (추적 안 되는 옛 사본이 섞이지 않게).
# - 출력 전체를 비밀 값 모양(단어가 아니라 값)으로 검사해 걸린 줄을 [REDACTED]로 바꾼다.
# - 실패는 history.log에 한 줄로 남긴다.
set -u -o pipefail

VERSION=2
REPO=${HEXAD_REPO:-$HOME/HexadSystems/Haxa_Engine}
OUT=${HEXAD_SNAPSHOT_DIR:-$HOME/hexad_snapshot}
STATE=${HEXAD_SNAPSHOT_STATE:-$HOME/.cache/hexad_snapshot}
RUNS=$REPO/aas/ft_userdata/user_data/rl_b_runs
HISTORY_MAX=2000
BIG_DOC_BYTES=262144 # 이보다 큰 문서는 마지막 300줄만
TAIL_DOCS="verification-log.md" # 크기와 관계없이 마지막 300줄만 복사하는 문서

# 가장 낮은 CPU·IO 우선순위로 다시 실행한다 (AAS autopilot 등을 방해하지 않게).
if [ -z "${HEXAD_SNAPSHOT_NICED:-}" ]; then
    export HEXAD_SNAPSHOT_NICED=1
    exec nice -n 19 ionice -c3 bash "$0" "$@"
fi

export GIT_OPTIONAL_LOCKS=0 LC_ALL=C.UTF-8
umask 077
T0=$(date +%s%N)
STATUS=fail
NOTE="시작 직후 종료"
STAGE=""

mkdir -p "$OUT" "$STATE" || exit 1
HISTORY=$OUT/history.log

log_history() {
    local ms=$((($(date +%s%N) - T0) / 1000000))
    printf '%s %s %d.%03ds %s\n' "$(date -u +%FT%TZ)" "$1" $((ms / 1000)) $((ms % 1000)) "$2" >>"$HISTORY"
    if [ "$(wc -l <"$HISTORY")" -gt "$HISTORY_MAX" ]; then
        tail -n "$HISTORY_MAX" "$HISTORY" >"$STATE/history.trim" && mv -f "$STATE/history.trim" "$HISTORY"
    fi
}

finish() {
    # 작업 폴더만 지운다 (STATE 아래의 stage.* 이외에는 지우지 않는다).
    case "$STAGE" in "$STATE"/stage.*) rm -rf -- "$STAGE" ;; esac
    log_history "$STATUS" "$NOTE"
}
trap finish EXIT

# 겹쳐 실행되지 않게 한다.
exec 9>"$STATE/lock"
if ! flock -n 9; then
    STATUS=skip
    NOTE="이전 실행이 아직 진행 중"
    exit 0
fi

STAGE=$(mktemp -d "$STATE/stage.XXXXXX") || {
    NOTE="작업 폴더 생성 실패"
    exit 1
}
mkdir -p "$STAGE/docs"

# 명령과 출력을 함께 적는다. 실패해도 계속한다.
run() {
    printf '\n$ %s\n' "$*"
    timeout 8 "$@" 2>&1 || printf '(종료 코드 %s)\n' "$?"
}
header() { printf '# %s\n# 찍은 시각: %s\n' "$1" "$(date -u +%FT%TZ)"; }
kst() { TZ=Asia/Seoul date "$@"; }

# ---------------------------------------------------------------- system.txt
{
    header "system"
    run uptime
    printf '\n$ cat /proc/loadavg\n'
    cat /proc/loadavg
    run nproc
    run free -h
    run df -h / /boot "$HOME"
    run uname -r
    printf '\n$ ls /boot/vmlinuz-*\n'
    ls -1 /boot/vmlinuz-* 2>&1
    printf '\n$ dpkg --audit | wc -l\n'
    dpkg --audit 2>/dev/null | wc -l
} >"$STAGE/system.txt"

# ---------------------------------------------------------------- git.txt
G=(git -C "$REPO" -c core.quotepath=false)
{
    header "git (Haxa_Engine, 로컬 상태만)"
    run "${G[@]}" branch -a -vv
    run "${G[@]}" worktree list
    run "${G[@]}" log --oneline --all --date-order -40 --format='%h %ad %d %s' --date=iso
    run "${G[@]}" status --short
    printf '\n## main 대비 앞선/뒤처진 커밋 수 (로컬 브랜치)\n'
    "${G[@]}" for-each-ref --format='%(refname:short)' refs/heads 2>/dev/null | while read -r b; do
        [ "$b" = main ] && continue
        printf '%-40s ahead %s  behind %s\n' "$b" \
            "$("${G[@]}" rev-list --count "main..$b" 2>/dev/null || echo '?')" \
            "$("${G[@]}" rev-list --count "$b..main" 2>/dev/null || echo '?')"
    done
} >"$STAGE/git.txt"

# ---------------------------------------------------------------- docker.txt
# 환경 변수(.Config.Env)는 출력하지 않는다. 형식 지정자로 필요한 필드만 꺼낸다.
{
    header "docker"
    run docker ps -a --format 'table {{.Names}}\t{{.Status}}\t{{.Image}}'
    run docker stats --no-stream --format 'table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}'
    printf '\n## aas_autopilot (NanoCpus CpusetCpus Status StartedAt RestartCount)\n'
    run docker inspect aas_autopilot --format '{{.HostConfig.NanoCpus}} {{.HostConfig.CpusetCpus}} {{.State.Status}} {{.State.StartedAt}} {{.RestartCount}}'
    run docker inspect aas_autopilot --format 'CpuQuota={{.HostConfig.CpuQuota}} CpuPeriod={{.HostConfig.CpuPeriod}} CpuShares={{.HostConfig.CpuShares}}'
    printf '\n## 컨테이너별 재시작 횟수\n'
    timeout 8 docker ps -aq 2>/dev/null | xargs -r timeout 8 docker inspect --format '{{.Name}} {{.RestartCount}} {{.State.Status}}' 2>&1 | sed 's#^/##'
} >"$STAGE/docker.txt"

# ---------------------------------------------------------------- aas.txt
# server/autopilot.sh status 와 같은 읽기만 직접 한다 (AAS 스크립트는 부르지 않는다).
{
    header "AAS autopilot (읽기 전용)"
    run docker ps --filter name=aas_autopilot --format 'container: {{.Status}}'
    printf '\n## autopilot_state.json\n'
    if [ -f "$RUNS/autopilot_state.json" ]; then
        jq -r 'to_entries[] | "\(.key): \(.value)"' "$RUNS/autopilot_state.json" 2>&1
    else echo "(없음)"; fi
    printf '\n## registry.json (run, generation, status, score_val, passed_val, score_sealed, passed_sealed)\n'
    if [ -f "$RUNS/registry.json" ]; then
        jq -r '.runs | to_entries[] | [.key, (.value.generation // "-"), (.value.status // "-"),
            (.value.score_val // "-"), (.value.passed_val // "-"),
            (.value.score_sealed // "-"), (.value.passed_sealed // "-")] | @tsv' "$RUNS/registry.json" 2>&1
        printf '\n## registry.json 최근 이벤트 5개 (시각 UTC, run, status)\n'
        jq -r '(.events // [])[-5:][] | [((.t // 0) | floor | todate), (.run // "-"), (.status // "-")] | @tsv' \
            "$RUNS/registry.json" 2>&1
    else echo "(없음)"; fi
    printf '\n## deployed.json (run, since, qualified, label, sealed score/passed/n)\n'
    if [ -f "$RUNS/deployed.json" ]; then
        jq -r '[.run, .since, .qualified, .qualified_label, .sealed.score, .sealed.passed, .sealed.n]
            | map(. // "-" | tostring) | @tsv' "$RUNS/deployed.json" 2>&1
    else echo "(없음)"; fi
    printf '\n## autopilot_log.md 마지막 60줄\n'
    tail -n 60 "$RUNS/autopilot_log.md" 2>&1
} >"$STAGE/aas.txt"

# ---------------------------------------------------------------- docs/
# 허용 목록: Git이 추적하는 docs/*.md(하위 폴더 제외)의 작업 트리 파일만 (심볼릭 링크 제외).
# 추적되지 않는 파일(예: 옛 사본)은 같은 폴더에 있어도 복사하지 않는다.
doc_notes=()
while IFS= read -r -d '' rel; do
    f=$REPO/$rel
    [ -f "$f" ] && [ ! -L "$f" ] || continue
    name=$(basename "$f")
    size=$(stat -c %s "$f")
    if [[ " $TAIL_DOCS " == *" $name "* ]] || [ "$size" -gt "$BIG_DOC_BYTES" ]; then
        tail -n 300 "$f" >"$STAGE/docs/$name"
        doc_notes+=("$name: 마지막 300줄 (원본 $(wc -l <"$f")줄)")
    else
        cat "$f" >"$STAGE/docs/$name"
        doc_notes+=("$name: 전체")
    fi
done < <("${G[@]}" ls-files -z -- ':(glob)docs/*.md' 2>/dev/null)
# 루트 CLAUDE.md (작업 지침 원본). 스냅샷 루트에 둔다.
if "${G[@]}" ls-files --error-unmatch -- CLAUDE.md >/dev/null 2>&1 && [ -f "$REPO/CLAUDE.md" ] && [ ! -L "$REPO/CLAUDE.md" ]; then
    cat "$REPO/CLAUDE.md" >"$STAGE/CLAUDE.md"
    doc_notes+=("CLAUDE.md (루트): 전체")
else
    doc_notes+=("CLAUDE.md (루트): 없음 또는 추적 안 됨")
fi

# ---------------------------------------------------------------- SNAPSHOT.md 값 계산
branch=$("${G[@]}" branch --show-current 2>/dev/null || echo '?')
head_line=$("${G[@]}" log -1 --format='%h %s' 2>/dev/null || echo '?')
ahead=$("${G[@]}" rev-list --count main..HEAD 2>/dev/null || echo '?')
changed=$("${G[@]}" status --porcelain 2>/dev/null | wc -l)

read -r ncpu_ap cpuset ap_state ap_started ap_restarts < <(timeout 8 docker inspect aas_autopilot \
    --format '{{.HostConfig.NanoCpus}} {{if .HostConfig.CpusetCpus}}{{.HostConfig.CpusetCpus}}{{else}}-{{end}} {{.State.Status}} {{.State.StartedAt}} {{.RestartCount}}' 2>/dev/null ||
    echo "? ? 조회실패 ? ?")
if [[ "$ncpu_ap" =~ ^[0-9]+$ ]] && [ "$ncpu_ap" -gt 0 ]; then
    cpu_limit="$(awk -v n="$ncpu_ap" 'BEGIN{printf "%.2f", n/1e9}') CPU"
elif [ "$ncpu_ap" = 0 ]; then cpu_limit="없음"; else cpu_limit="?"; fi
ap_uptime="?"
if started_s=$(date -d "$ap_started" +%s 2>/dev/null); then
    up=$(($(date +%s) - started_s))
    ap_uptime="$((up / 3600))시간 $((up % 3600 / 60))분"
fi
ap_phase=$(jq -r '"\(.phase // "-") · cycle \(.cycle // "-") · parent \(.parent // "-")"' "$RUNS/autopilot_state.json" 2>/dev/null || echo '-')
max_gen=$(jq -r '[.runs[].generation // empty] | max // "-"' "$RUNS/registry.json" 2>/dev/null || echo '-')
best_run=$(jq -r '[.runs | to_entries[] | select(.value.score_val != null)] | max_by(.value.score_val)
    | if . == null then "-" else "\(.key) (score_val \(.value.score_val), \(.value.status))" end' "$RUNS/registry.json" 2>/dev/null || echo '-')
deployed=$(jq -r '"\(.run) (qualified \(.qualified), \(.qualified_label // "-"))"' "$RUNS/deployed.json" 2>/dev/null || echo '-')

read -r load1 load5 load15 _ </proc/loadavg
cores=$(nproc)
mem_avail=$(free -h | awk '/^Mem:/{print $7 " 사용 가능 / 전체 " $2}')
disk_lines=$(df -h --output=target,pcent,avail / /boot "$HOME" 2>/dev/null | tail -n +2 | sort -u)
dpkg_audit=$(dpkg --audit 2>/dev/null | wc -l)

# 경고
warn=()
awk -v l="$load1" -v c="$cores" 'BEGIN{exit !(l > c)}' && warn+=("load ${load1} > 코어 ${cores}")
while read -r tgt pct _; do
    p=${pct%\%}
    [[ "$p" =~ ^[0-9]+$ ]] && [ "$p" -ge 90 ] && warn+=("디스크 ${tgt} ${pct} 사용")
done <<<"$disk_lines"
[ "$ap_state" = running ] || warn+=("aas_autopilot 상태: ${ap_state}")
[ "$dpkg_audit" -gt 0 ] && warn+=("미완료 패키지 (dpkg --audit ${dpkg_audit}줄)")
# 재시작 횟수 증가: 지난 실행 값(STATE/restart_counts)과 비교한다.
cur_counts=$(timeout 8 docker ps -aq 2>/dev/null | xargs -r timeout 8 docker inspect --format '{{.Name}} {{.RestartCount}}' 2>/dev/null | sed 's#^/##')
if [ -n "$cur_counts" ]; then
    if [ -f "$STATE/restart_counts" ]; then
        while read -r n c; do
            prev=$(awk -v n="$n" '$1 == n {print $2}' "$STATE/restart_counts")
            [ -n "$prev" ] && [ "$c" -gt "$prev" ] && warn+=("컨테이너 ${n} 재시작 횟수 증가 ${prev} → ${c}")
        done <<<"$cur_counts"
    fi
    printf '%s\n' "$cur_counts" >"$STATE/restart_counts"
else
    warn+=("docker 조회 실패")
fi

{
    echo "# HEXAD 서버 스냅샷"
    echo
    echo "- 찍은 시각: $(kst '+%F %T KST') (서버 haxadsystems, 10분 주기, 읽기 전용)"
    echo "- 세부: system.txt, git.txt, docker.txt, aas.txt, docs/ (Git 추적 문서), CLAUDE.md, 실행 이력 history.log"
    echo
    echo "## 경고"
    if [ ${#warn[@]} -eq 0 ]; then echo "- 없음"; else printf -- '- %s\n' "${warn[@]}"; fi
    echo
    echo "## AOS (Haxa_Engine)"
    echo "- 브랜치: ${branch}"
    echo "- HEAD: ${head_line}"
    echo "- main 대비 앞선 커밋: ${ahead}"
    echo "- 작업 중 변경 파일: ${changed}개"
    echo
    echo "## AAS (autopilot)"
    echo "- 컨테이너: ${ap_state}, 가동 ${ap_uptime}, 재시작 ${ap_restarts}회"
    echo "- CPU 상한: ${cpu_limit} (cpuset ${cpuset})"
    echo "- 진행: ${ap_phase}"
    echo "- 레지스트리 최고 세대: ${max_gen}"
    echo "- 최고 run (score_val 기준): ${best_run}"
    echo "- 배포: ${deployed}"
    echo
    echo "## 서버"
    echo "- load: ${load1} ${load5} ${load15} (코어 ${cores})"
    echo "- 메모리: ${mem_avail}"
    echo "- 디스크 (마운트 사용률 여유):"
    while read -r line; do echo "  - ${line}"; done <<<"$disk_lines"
    echo "- 미완료 패키지 (dpkg --audit 줄 수): ${dpkg_audit}"
} >"$STAGE/SNAPSHOT.md"

# ---------------------------------------------------------------- 비밀 패턴 검사
# 단어(token, secret 등)가 아니라 값의 모양에만 반응한다. 걸린 줄은 통째로 [REDACTED]로 바꾼다.
# 1. 이름=값 / "이름": "값" 에서 값이 20자 이상이고 무작위로 보이는 것 (글자·숫자가 각 3개 이상, '/'는 2개 이하)
# 2. sk-… (Anthropic·OpenAI 키 모양, 20자 이상)
# 3. Telegram 봇 토큰 (숫자 8~10자리:35자)
# 4. PRIVATE KEY 블록 (BEGIN 줄부터 END 줄까지 전부)
redacted=$(find "$STAGE" -type f -print0 | xargs -0 perl -i -ne '
    BEGIN { $n = 0 }
    sub randomish {
        my $v = shift;
        my $d = () = $v =~ /\d/g; my $a = () = $v =~ /[A-Za-z]/g; my $sl = () = $v =~ /\//g;
        return $d >= 3 && $a >= 3 && $sl <= 2;
    }
    sub assigned {
        my $l = shift;
        while ($l =~ /[A-Za-z_][A-Za-z0-9_.-]*["\x27]?\s*[=:]\s*["\x27]?([A-Za-z0-9_+\/=.-]{20,})/g) {
            return 1 if randomish($1);
        }
        return 0;
    }
    my $hit = 0;
    if (/-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----/) { $pk = 1 }
    if ($pk) { $hit = 1; $pk = 0 if /-----END [A-Z0-9 ]*PRIVATE KEY-----/ }
    elsif (/(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}/
        || /(?<![0-9])\d{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])/
        || assigned($_)) { $hit = 1 }
    if ($hit) { print "[REDACTED]\n"; $n++ } else { print }
    $pk = 0 if eof;
    END { print STDERR "$n\n" }' 2>&1 | awk '{s += $1} END {print s + 0}')

# ---------------------------------------------------------------- meta.txt
ms=$((($(date +%s%N) - T0) / 1000000))
{
    echo "찍은 시각 UTC: $(date -u '+%F %T UTC')"
    echo "찍은 시각 KST: $(kst '+%F %T KST')"
    echo "스크립트: scripts/ops/snapshot.sh 버전 ${VERSION}"
    echo "소요 시간: $((ms / 1000)).$(printf '%03d' $((ms % 1000)))s (교체 전까지)"
    echo "redacted: ${redacted}줄"
    echo "docs 복사:"
    printf '  - %s\n' "${doc_notes[@]}"
} >"$STAGE/meta.txt"

# ---------------------------------------------------------------- 교체
# 파일마다 rename으로 바꿔 넣는다 (같은 파일 시스템이라 원자적). 반쯤 쓴 파일이 보이지 않는다.
mkdir -p "$OUT/docs"
copied=" "
for f in "$STAGE"/docs/*.md; do
    [ -f "$f" ] || continue
    copied+="$(basename "$f") "
    mv -f "$f" "$OUT/docs/"
done
# 이번에 복사하지 않은 문서(저장소에서 지워진 문서)는 스냅샷에서도 뺀다. OUT/docs 안에서만 지운다.
for f in "$OUT"/docs/*.md; do
    [ -f "$f" ] && [[ "$copied" != *" $(basename "$f") "* ]] && rm -f -- "$f"
done
for name in system.txt git.txt docker.txt aas.txt meta.txt SNAPSHOT.md; do
    mv -f "$STAGE/$name" "$OUT/$name"
done
if [ -f "$STAGE/CLAUDE.md" ]; then mv -f "$STAGE/CLAUDE.md" "$OUT/CLAUDE.md"; else rm -f -- "$OUT/CLAUDE.md"; fi

STATUS=ok
NOTE="redacted ${redacted}줄, 경고 ${#warn[@]}건"
