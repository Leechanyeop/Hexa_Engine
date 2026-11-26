#!/usr/bin/env bash
# OMNISCOPE 0단계 운영 스크립트. 어느 폴더에서 불러도 omniscope/ 폴더 기준으로 동작한다.
#
#   ./scripts/raw.sh start | stop | restart | status | logs [줄수]
#   ./scripts/raw.sh stats [시간]                 원본 점검 (공백·손상·디스크). crash-test는 포함하지 않음
#   ./scripts/raw.sh crash-test                   강제 종료 시험 — 하루 1회 이하 (재시작마다 HL 새 연결 4개, 한도 30/분)
#
#   ./scripts/raw.sh backfill hl|binance_metrics|binance_funding [옵션]   백그라운드로 시작 (같은 소스는 하나만)
#   ./scripts/raw.sh backfill-fg <소스> [옵션]   앞에서 실행 (daily.sh용)
#   ./scripts/raw.sh backfill-status              돌고 있는 백필·진행 상황
#   ./scripts/raw.sh backfill-logs <소스>         백필 로그 따라 보기 (Ctrl+C로 빠져나와도 백필은 계속)
#
#   ./scripts/raw.sh metrics-daily [--date YYYY-MM-DD]   바이낸스 공개 지연·대조 보고
#   ./scripts/raw.sh features [--months 2026-11]         바이낸스 metrics 피처 출구 파일 만들기
#   ./scripts/raw.sh cron-line                    daily.sh를 cron에 넣는 줄 출력
set -euo pipefail
cd "$(dirname "$0")/.."
export OMNI_UID="$(id -u)" OMNI_GID="$(id -g)"
DC=(docker compose -f docker-compose.raw.yml)
mkdir -p data/raw

run_tool() { "${DC[@]}" run --rm -T --no-deps omniscope_raw python -u -m "$@"; }   # -T: 결과를 파일로 보내도 안 사라지게 (11-10 수정)
mod_of() {
  case "$1" in
    hl|hl_funding) echo "omniscope.backfill.hl_funding hl_funding" ;;
    binance_metrics|bm) echo "omniscope.backfill.binance_metrics binance_metrics" ;;
    binance_funding|bf) echo "omniscope.backfill.binance_funding binance_funding" ;;
    *) echo "알 수 없는 소스: $1 (hl | binance_metrics | binance_funding)" >&2; exit 1 ;;
  esac
}

case "${1:-}" in
  start)
    if command -v chronyc >/dev/null; then chronyc -n tracking | grep -E "System time|Leap status" || true
    else echo "[경고] 호스트에 chrony 없음: sudo apt install chrony (명세 P8)"; fi
    "${DC[@]}" up -d --build ;;
  stop)     "${DC[@]}" stop omniscope_raw ;;
  restart)  "${DC[@]}" restart omniscope_raw ;;
  status)   docker ps --filter name=omniscope --format '{{.Names}}  {{.Status}}'
            python3 - <<'EOF' 2>/dev/null || cat data/raw/_heartbeat.json
import json, datetime as d
h = json.load(open("data/raw/_heartbeat.json")); now = d.datetime.now(d.timezone.utc)
age = lambda s: round((now - d.datetime.fromisoformat(s)).total_seconds(), 1) if s else None
print("heartbeat", age(h["updated_at"]), "초 전 | clean_stop", h["clean_stop"])
for k, v in h["streams"].items(): print(f"  {k:26s} last {age(v.get('last_msg'))}s connected={v.get('connected')}")
print("  counters", h.get("counters")); print("  clock", h.get("clock")); print("  lag", h.get("trade_lag_ms"))
print("  disk", h.get("disk")); print("  disk_guard", h.get("disk_guard"))
EOF
            if [ -f data/run/OMNI_DISK_HOLD ]; then
              echo "⚠ 디스크 보호 자동 재개 중단 상태 — 사람이 확인 후 rm data/run/OMNI_DISK_HOLD"; cat data/run/OMNI_DISK_HOLD
            fi
            ;;
  logs)     docker logs --tail "${2:-100}" -f omniscope_raw ;;
  stats)    if [ -n "${2:-}" ]; then run_tool omniscope.tools.raw_stats --hours "$2"; else run_tool omniscope.tools.raw_stats; fi ;;
  crash-test)
    echo "[주의] 수집기를 강제로 죽입니다. 하루 1회 이하로만 (HL 새 연결 한도 30/분)."
    read -r -p "계속하려면 yes 입력: " ok; [ "$ok" = "yes" ] || exit 1
    pid=$(docker inspect -f '{{.State.Pid}}' omniscope_raw)
    echo "kill -9 $pid"; sudo kill -9 "$pid"; sleep 20
    docker ps --filter name=omniscope_raw --format '{{.Names}}  {{.Status}}'
    tail -n 3 data/raw/_gaps.jsonl ;;
  backfill)
    shift; read -r mod src <<<"$(mod_of "${1:-}")"; shift
    if docker ps -a --format '{{.Names}}' | grep -qx "omniscope_bf_${src}"; then
      echo "[중단] ${src} 백필 컨테이너가 이미 있습니다 (omniscope_bf_${src}). 상태: ./scripts/raw.sh backfill-status"; exit 3
    fi
    "${DC[@]}" run -d --rm --no-deps --name "omniscope_bf_${src}" omniscope_raw python -m "$mod" "$@"
    echo "백그라운드로 시작: omniscope_bf_${src}  (로그: ./scripts/raw.sh backfill-logs ${src})" ;;
  backfill-fg)
    shift; read -r mod src <<<"$(mod_of "${1:-}")"; shift
    "${DC[@]}" run --rm -T --no-deps omniscope_raw python -u -m "$mod" "$@" ;;
  backfill-logs)
    shift; read -r mod src <<<"$(mod_of "${1:-}")"; docker logs --tail 50 -f "omniscope_bf_${src}" ;;
  backfill-status)
    docker ps --filter name=omniscope_bf_ --format '{{.Names}}  {{.Status}}'
    docker ps --filter name=omniscope_raw-omniscope_raw-run --format '{{.Names}}  {{.Status}}  (옛 방식으로 띄운 백필일 수 있음)'
    python3 - <<'EOF'
import json, pathlib
st = pathlib.Path("data/raw/backfill/_state")
for f in sorted(st.glob("*.json")):
    d = json.loads(f.read_text()); print(f"  {f.stem:16s} 진행 항목 {len(d)}")
for f in sorted(st.glob("*.lock")):
    t = f.read_text().strip(); print(f"  잠금 {f.stem}: {t or '(비어 있음 = 잡은 쪽 없음)'}")
EOF
            ;;
  metrics-daily) shift; run_tool omniscope.tools.metrics_daily "$@" ;;
  features)      shift; run_tool omniscope.features.binance_metrics "$@" ;;
  features-hl)   shift; run_tool omniscope.features.hl_funding "$@" ;;          # HL 펀딩 1시간 출구 파일
  hub-status)    shift; run_tool omniscope.tools.hub_status "$@" ;;             # 관제판 일일 점검 카드 파일
  hl-funding-daily) shift; run_tool omniscope.tools.hl_funding_daily "$@" ;;    # HL 펀딩 실시간↔정산 대조
  cron-line)
    echo "# OMNISCOPE 일일 작업 — crontab -e 에 아래 한 줄 추가 (서버 시간대: $(date +%Z))"
    if [ "$(date +%Z)" = "UTC" ]; then t="10 7"; else t="10 16"; fi
    echo "$t * * * $(pwd)/scripts/daily.sh" ;;
  *) sed -n '2,17p' "$0"; exit 1 ;;
esac
