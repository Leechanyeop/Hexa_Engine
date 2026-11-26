#!/usr/bin/env bash
# OMNISCOPE 일일 작업 (서버 cron, 매일 07:10 UTC = 16:10 KST 권장 — 바이낸스 전날 파일이 올라온 뒤)
#   1) 바이낸스 metrics 새 날짜 백필 (잠금 — 이미 돌고 있으면 건너뜀)
#   2) 일일 보고: 공개 지연 분포 + 전날 파일과 실시간 값 대조 → 지표별 신뢰 판정
#   3) 피처 출구 파일 갱신 (이번 달·지난달)
#   3b) HL 펀딩: 정산 이력 백필 이어받기 → 어제 실시간↔정산 대조(신뢰 판정) → 1시간 출구 파일 (이번 달·지난달)
#   4) 원본 백업 (백업 공간이 있을 때) · 매월 1일 복원 시험
#   5) 디스크 보고
set -uo pipefail
cd "$(dirname "$0")/.."
LOGDIR=data/daily_logs; mkdir -p "$LOGDIR"
LOG="$LOGDIR/$(date -u +%F).log"
exec >>"$LOG" 2>&1
echo "=== $(date -u -Is) 시작"
step() { echo "--- $1"; shift; "$@"; echo "    → 종료 코드 $?"; }

YDAY=$(date -u -d yesterday +%F)
THIS=$(date -u +%Y-%m); PREV=$(date -u -d "$(date -u +%Y-%m-01) -1 day" +%Y-%m)
step "바이낸스 metrics 백필" ./scripts/raw.sh backfill-fg binance_metrics
step "일일 보고 $YDAY" ./scripts/raw.sh metrics-daily --date "$YDAY"
step "피처 출구 파일" ./scripts/raw.sh features --months "$PREV,$THIS"
step "HL 펀딩 백필 이어받기" ./scripts/raw.sh backfill-fg hl --since 2023-01-01
step "HL 펀딩 대조 $YDAY" ./scripts/raw.sh hl-funding-daily --date "$YDAY"
step "HL 펀딩 출구 파일" ./scripts/raw.sh features-hl --months "$PREV,$THIS"
if [ -d /srv/hexad-backup/omniscope ]; then
  step "원본 백업" python3 scripts/backup.py
  [ "$(date -u +%d)" = "01" ] && step "복원 시험" python3 scripts/backup.py --restore-test 5
else
  echo "--- 원본 백업 건너뜀 (/srv/hexad-backup/omniscope 없음)"
fi
step "관제판 일일 점검 카드" ./scripts/raw.sh hub-status
step "디스크 보고" python3 scripts/disk_report.py
echo "=== $(date -u -Is) 끝"
