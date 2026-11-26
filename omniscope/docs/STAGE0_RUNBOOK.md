# OMNISCOPE 0단계 운영 안내 (명세 v1.2 §1A, D-008 · 0.2판 2026-11-08, 11-09 보완)

0단계 = **다시 받을 수 없는 HL 데이터를 원본 파일로 먼저 모으기** + **받을 수 있는 과거분 백필** + (0.2) **바이낸스 metrics 실시간 수집·피처 출구 파일·백업·디스크 보호**.

> 모든 명령은 `omniscope` 폴더에서: `cd ~/HexadSystems/Haxa_Engine/omniscope`
> (`scripts/raw.sh`는 어디서 불러도 되지만 `python3 -c ...` 같은 직접 명령은 이 폴더 기준 경로다)
> 로그 끝부분 보기는 `tail -n 5 파일` (서버의 tail은 `tail -5`를 받지 않음)

## 0.2판에서 바뀐 것

| 항목 | 내용 |
|---|---|
| 이어 쓰기 손상 수정 | 강제 종료 뒤 같은 시간 파일에 이어 쓴 데이터를 읽기 도구가 못 읽던 문제. 읽기는 깨진 구간을 건너뛰고 다음 부분부터 읽음(이미 생긴 파일도 복구됨), 쓰기는 이어 쓰기 전에 깨진 꼬리를 잘라 `*.tail-<시각>.bin`으로 보관 + `_repairs.jsonl` 기록 |
| 손상 위치 구분 | `stats`가 손상을 "재시작 경계(정상 범위)"와 "⚠ 경보"로 나눔. 경보가 있으면 종료 코드 1 |
| 공백 원인 | `_gaps.jsonl`에 `cause` = collector / planned / network / exchange_maintenance / disk_guard / unknown. 거래소 정비는 `config/maintenance_windows.yaml` 시간표와 겹치면 붙고, 공백률 1% 계산에서 빠짐 |
| 백필 | 같은 소스는 서버 전체에서 하나만(잠금). 백그라운드 실행은 `raw.sh backfill <소스>` |
| 바이낸스 metrics 실시간 | 수집기 안에서 5분 봉이 닫히고 60초 뒤 10코인 × 5지표 조회 → `data/raw/binance_metrics/` |
| 피처 출구 파일 | `data/features/5m/binance/{COIN}/{YYYY-MM}.feather` (AAS가 읽는 유일한 경로) |
| 매일 보고 | 공개 지연 분포 + 전날 파일과 실시간 값 대조 → 지표별 "믿을 수 있음" 판정 |
| 디스크 보호 | 80% 경보, 90% 호가 요약만 멈춤, 95% 원본 저장 전체 멈춤. **자동 삭제 없음** |
| 백업 | SSD 백업 공간에 하루 1회. 호가 요약 포함, **잘라 낸 꼬리 `*.tail-*.bin` 포함**, 백필 제외, 지우지 않음 |
| (11-09 보완) 디스크 보호 재개 | 기준 −2%p 아래 **10분 연속** 뒤 재개, 24시간 안에 같은 단계 정지 3번째면 자동 재개 중단 → `data/run/OMNI_DISK_HOLD` |
| (11-09 보완) 믿을 수 있음 판정 | 처음 3일 연속 통과, 실패한 날부터 해제·ALERT, 다시 3일 연속이면 회복, offset이 달라지면 즉시 해제 |
| (11-09 보완) 감사 컬럼 | `om_metrics_available_at`, `om_metrics_live`는 **피처가 아님** — `_schema.json`에 목록 |

## 1. 이번 판 설치 (서버) — **11-09 10:40 KST 이후** (설계안 §10-2)

순서가 중요합니다. 옛 판 결과를 먼저 남겨 두고, 새 판 결과와 비교해서 이어 쓰기 결함 수정이 실제 데이터에서 통하는지 봅니다.

**① 옛 HL 펀딩 백필이 끝났는지 확인 (235 / 235)** — 끝나기 전이면 기다립니다. 옛 판은 잠금을 몰라서 새 판 HL 백필과 동시에 돌 수 있습니다.
```bash
cd ~/HexadSystems/Haxa_Engine/omniscope
python3 -c "import json;print(len(json.load(open('data/raw/backfill/_state/hl_funding.json'))),'/ 235')"
docker ps --format '{{.Names}}  {{.Status}}' | grep omniscope     # run-… 컨테이너가 없어야 끝난 것
```

**② 옛 판으로 24시간 점검을 먼저 하고 결과를 보관** (원래 가동분의 0단계 판정 근거)
```bash
mkdir -p ~/omniscope_reports
./scripts/raw.sh stats 24 | tee ~/omniscope_reports/stats24_v01_$(date +%Y%m%d_%H%M).txt
```

**③ 0.2판 설치**
```bash
cd ~/HexadSystems/Haxa_Engine
tar xzf ~/omniscope_stage0_v02.tar.gz          # omniscope/ 코드만 덮어씀 (data/ 바로가기는 그대로)
cd omniscope
ls -l data                                      # → /srv/hexad-data/omniscope 를 가리키는지 확인

# (선택) 서버에서 테스트
python3 -m venv .venv && .venv/bin/pip install -q -r requirements-raw.txt pytest pytest-asyncio
.venv/bin/python -m pytest -q                   # 33 passed

./scripts/raw.sh start                          # 새 이미지로 수집기 재시작 (계획 정지 1분 안팎, cause=planned — 판정에 문제 없음)
sleep 120; ./scripts/raw.sh status              # ws0~3 connected, poll:binance_metrics last 몇십 초 전
```

**④ 0.2판으로 같은 24시간 점검을 다시 실행해 비교**
```bash
./scripts/raw.sh stats 24 | tee ~/omniscope_reports/stats24_v02_$(date +%Y%m%d_%H%M).txt
```
- 기대: 옛 판의 "손상 1줄"(11-08 10시대 crash-test 파일)이 0.2판에서는 `재시작 경계·이어 쓰기(읽기 복구됨)`로 보이고, 그 시간의 줄 수가 늘어남
- 두 파일을 OMNISCOPE 세션에 붙여 주세요

**⚠ 설치 직후 `crash-test`는 하지 않습니다.** (하루 1회 규칙 + 가짜 서버로 이미 시험함. 강제 종료 → 재시작 → 읽기 순서 시험은 검증 세션 인수 때)

## 2. 매일 자동 작업 (cron)

```bash
./scripts/raw.sh cron-line                      # 넣을 줄을 보여 줌 (서버 시간대에 맞춰)
crontab -e                                      # 그 줄을 붙여 넣고 저장
```
`scripts/daily.sh`가 매일 16:10 KST에: 바이낸스 metrics 새 날짜 백필 → 일일 보고(공개 지연·대조) → 출구 파일 갱신 → HL 펀딩 백필 이어받기·대조·1시간 출구 파일 → 관제판 일일 점검 카드 → 백업(공간이 있을 때) → 디스크 보고. 기록은 `data/daily_logs/<날짜>.log`.

직접 돌려 보기:
```bash
./scripts/raw.sh metrics-daily                  # 어제 날짜 보고 (실시간 수집 하루가 지나야 의미 있음)
./scripts/raw.sh features                       # 출구 파일 전체 다시 만들기 (코인당 약 10초)
```

## 3. 백업 공간 만들기 (사람 작업, sudo — 한 번만)

SSD의 안 쓰는 136GB 중 120GB를 백업에 씀 (16GB는 시스템 디스크 여유로 남김):
```bash
sudo lvcreate -L 120G -n backup ubuntu-vg
sudo mkfs.ext4 -L hexad-backup /dev/ubuntu-vg/backup
sudo mkdir -p /srv/hexad-backup
echo '/dev/ubuntu-vg/backup /srv/hexad-backup ext4 defaults,nofail,noatime 0 2' | sudo tee -a /etc/fstab
sudo systemctl daemon-reload && sudo mount /srv/hexad-backup && df -h /srv/hexad-backup
sudo mkdir -p /srv/hexad-backup/omniscope && sudo chown -R $(id -u):$(id -g) /srv/hexad-backup/omniscope
python3 scripts/backup.py                       # 첫 백업 (지금까지 쌓인 닫힌 시간 파일 전부)
python3 scripts/backup.py --restore-test 5      # 꺼내기 시험
```
- 세 번째 하드가 인식되면 그쪽을 백업 대상으로 우선 (설계안 O-8)
- 같은 서버 안 백업이라 디스크 1장 고장만 막는다. 서버 밖 사본은 다음 단계
- `data.old`(HDD 이전 전 복사본)는 **첫 백업 + 복원 시험이 성공한 뒤에** 지운다: `rm -rf data.old`

## 4. 백필

```bash
./scripts/raw.sh backfill hl --since 2023-01-01           # 백그라운드 (같은 소스는 하나만 — 두 번째는 즉시 거부)
./scripts/raw.sh backfill binance_metrics --since 2022-01-01
./scripts/raw.sh backfill-status                           # 돌고 있는 것·진행 항목 수·잠금
./scripts/raw.sh backfill-logs hl                          # 로그 (Ctrl+C로 빠져나와도 백필은 계속)
```
- 끊겨도 같은 명령을 다시 실행하면 이어받음 (`data/raw/backfill/_state/`)
- 결과 보고서: `data/raw/backfill/_reports/*.json`, 실패 구간: `_state/*_failures.jsonl`

## 5. 점검

```bash
./scripts/raw.sh stats 24        # 공백(원인별)·손상·하루 용량. crash-test는 포함하지 않음
./scripts/raw.sh status
tail -n 20 data/raw/_alerts.jsonl    # 디스크·백업 경보
tail -n 5 data/raw/_repairs.jsonl    # 재시작 꼬리 정리 기록
```

**강제 종료 시험은 따로, 하루 1회 이하**: `./scripts/raw.sh crash-test` (yes 입력해야 실행). 재시작마다 HL 새 연결 4개를 한꺼번에 열고, HL 한도는 IP당 새 연결 분당 30개.

## 6. 디스크 보호 동작

| 데이터 디스크 사용률 | 동작 | 기록 |
|---|---|---|
| 80% 이상 | 경보만 | `_alerts.jsonl` severity alert |
| 90% 이상 | **새 호가 요약 저장 중지** (체결·자산 상태·바이낸스는 계속) | critical, 공백 `book:wsN` cause=disk_guard |
| 95% 이상 | **원본 저장 전체 중지** (파일을 닫고 기다림, 프로세스는 살아 있음) | critical, 공백 `collector` cause=disk_guard |
| 기준보다 2%p 아래로 **10분 연속** | 한 단계씩 자동 재개 (중간에 다시 올라가면 10분을 처음부터) | info |
| **24시간 안에 같은 정지 단계(90% 또는 95%) 3번째** | **자동 재개 중단** — `data/run/OMNI_DISK_HOLD` 파일 생성 | critical `auto_resume_disabled` |

**사람만 재개하는 법** (hold 파일이 생긴 경우):
```bash
cat data/run/OMNI_DISK_HOLD                     # 왜 멈췄는지
df -h /srv/hexad-data                           # 공간 확인 → 필요하면 사람이 정리
rm data/run/OMNI_DISK_HOLD                      # 지우면 다음 점검(1분 안)에 재개 (기준 −2%p 아래일 때, 10분 대기 없음)
```
- 지우면 그 단계의 24시간 정지 횟수도 초기화 (`data/raw/_state/disk_guard.json`, 재시작해도 이어 셈)
- 미리 이 파일을 만들어 두면 자동 재개를 막는 스위치로도 쓸 수 있음

**오래된 파일을 지우는 것은 사람만.** 시스템 디스크(`/`) 80%는 경보만 — 큰 폴더는 `python3 scripts/disk_report.py`.

## 7. 수집하는 것

| 데이터 | 방식 | 저장 |
|---|---|---|
| HL 체결 (매수자·매도자 주소 포함) | WS `trades`, 상장 코인 전부 | `data/raw/hl_market/` |
| HL 호가 상위 20단계 | WS `l2Book`, 10초마다 코인별 최신 1줄 | 〃 |
| HL 펀딩·OI·마크가격 | REST `metaAndAssetCtxs`, 매 분 정각 +1초 | 〃 |
| HL 코인 목록 | REST `meta`, 1시간 | 〃 |
| 바이낸스 OI·롱숏 비율 | REST 5지표 × 10코인, 5분 봉 닫히고 60초 뒤 | `data/raw/binance_metrics/` |

**청산은 아직 못 모은다** — HL 공개 체결에 청산 표시가 없다 (설계안 O-5: Phase 2에서 추적 주소만).

## 8. 피처 출구 파일 (AAS용)

`data/features/5m/binance/{BTC,ETH,…}/{YYYY-MM}.feather` (`omniscope/data`가 HDD 바로가기이므로 실제 위치 `/srv/hexad-data/omniscope/features/…`)

| 컬럼 | 뜻 |
|---|---|
| `bar_time` | 5분봉 시작 (UTC) |
| `om_oi_coin`, `om_oi_usd`, `om_ls_top_acct`, `om_ls_top_pos`, `om_ls_global_acct`, `om_taker_ratio` | 값 (못 쓰는 봉은 비어 있음) |
| `{위 이름}_ok` | 1 = 봉이 닫힐 때 정상적으로 알 수 있었던 값 |

**감사 컬럼 (피처가 아님 — 모델 입력에 넣지 말 것)**

| 컬럼 | 뜻 | 피처로 쓰면 안 되는 이유 |
|---|---|---|
| `om_metrics_available_at` | 쓴 값이 실제로 알려진 시각 (항상 `bar_time + 5분` 이하 — 테스트로 확인). 백필 구간은 `create_time + 15분`(0.3판) | 미래 누설 검사용 시각값 |
| `om_metrics_live` | 0 = 백필 파일 값, 1 = 실시간 값 | 최근 구간에만 1 → 모델이 "지금이 언제인지"를 배움 (시간 누설) |

- 목록은 출구 폴더의 `data/features/5m/binance/_schema.json`(`feature_columns`·`ok_columns`·`audit_columns`)에도 있음. AAS 피처 로더는 `audit_columns`를 명시적으로 빼고, "감사 컬럼이 피처 목록에 들어가면 실패" 테스트를 둔다(AAS 쪽 일)

**실시간 구간 "믿을 수 있음" 판정** (`data/features/_state/binance_metrics_trust.json`, 지표마다)
- 하루 판정 = 맞춘 행 ≥ 100 + 불일치율 ≤ 0.1% + 시각 offset 실측 = 설정값(−300초, 지표마다 실측) + **그날 행 중** 나중에 바뀐 값 0. 값 비교 기준은 0.01%, 계정 수 롱숏 비율 2개만 0.05%(파일 쪽 반올림)
- **처음 믿을 수 있음 = 3일 연속 통과** (날짜가 이어져야 함 — 판정이 빠진 날도 연속을 끊음). 그래서 실시간 구간 `_ok=1`은 빨라도 실시간 수집 4일째부터
- 믿을 수 있음 뒤 **하루라도 실패하면 그날부터 실시간 구간 `_ok=0` + ALERT**(`_alerts.jsonl`), 다시 3일 연속 통과해야 회복
- offset 실측이 설정값과 달라지면 **즉시 해제 + CRITICAL**
- 판정이 안 된 최근 날(오늘)은 마지막 판정 상태를 따르되 마지막 판정 뒤 2일까지만 — 매일 작업이 멈추면 실시간 구간은 저절로 `_ok=0`
- 신선도: 정상이면 봉 t는 `create_time = t−10분` 값을 쓴다. 빠진 행 3칸까지(값 나이 25분) 마지막 값 유지, 넘으면 `_ok=0`
- 지표 이름의 뜻은 추정 (`HL_API_NOTES.md` §4) — 매일 대조가 맞으면 대응이 실측으로 확인됨

**0.3판(11-14)에서 고친 것 — 시각 규칙을 서버 실측에 맞춤** (`OMNISCOPE_METRICS_TIMING_FINDING.md`)
- 실측: 정답 파일의 `create_time = C` 값은 실시간 API에서 `timestamp = C+5분` 행으로 나오고, 그 행은 약 6분 뒤에 받는다 → **C 값은 C + 약 11분에야 알 수 있다.** 옛 규칙(C+5분)은 과거 구간에서 약 6분 미래를 봤다
- 백필 값은 `create_time + 15분`부터 사용, 실시간 시각 설정 −300초, `om_taker_ratio`는 대응이 확인될 때까지 **전 구간 `_ok=0`**(값 비움)
- 스키마 버전 `0.3.0` (`_schema.json`의 `changes`). **0.2.x로 만든 파일은 전부 다시 만든다** — 규칙 자체를 고친 경우의 예외:
```bash
./scripts/raw.sh features                                  # 전체 다시 만들기 (코인당 약 10초)
for d in 09 10 11 12 13; do ./scripts/raw.sh metrics-daily --date 2026-11-$d; done   # 지난 날 다시 판정 (새 기준)
./scripts/raw.sh features --months 2026-10,2026-11         # 판정 결과 반영 (실시간 구간)
```
- 일일 보고에 지표별 실측 offset·"백필 시각 기준 몇 초 뒤에 알려졌나"가 나온다. `⚠ 95%가 규칙을 넘는 지표`가 뜨면 설계 세션에 알린다

**[메모 — 지금은 만들지 않음, AAS 페이퍼 연결 때 구현]** 페이퍼용 실시간 꼬리 파일 (설계안 §10-1-5)
- 월 파일은 5분마다 다시 쓰지 않는다 (AAS가 읽는 중에 바뀌는 문제). 지금처럼 하루 1회
- 대신 `{COIN}/live_tail.feather`(최근 3일)를 폴링 직후 **임시 파일에 쓰고 이름 바꾸기(원자적 교체)**로 5분마다 갱신
- AAS 뷰어는 월 파일 + 꼬리 파일을 읽고, 최신 `om_metrics_available_at`이 15분보다 오래되면 그 피처를 `_ok=0`으로 취급
- `_ok=0`일 때 모델 행동(포지션 유지·관망)은 AAS 쪽 설계 질문
- metrics 피처 모델이 페이퍼 후보가 되기 전에 구현

## 8-2. HL 펀딩 출구 파일 (AAS용, 11-10 — 판정 문서 `AAS_RULES_BACKTEST_RULING.md` 1번)

`data/features/1h/hl/{COIN}/{YYYY-MM}.feather` (실제 위치 `/srv/hexad-data/omniscope/features/1h/hl/…`), 235코인

| 컬럼 | 뜻 |
|---|---|
| `bar_time` | 1시간봉 시작 (UTC) |
| `om_hl_funding_rate` | 그 봉이 닫힐 때(`bar_time + 1h`) 알려진 **가장 최근 정산 펀딩비** (1시간 비율, 못 쓰면 비어 있음) |
| `om_hl_funding_ok` | 1 = 정상, 0 = 빈 칸 (정산 빠짐·실시간 아직 못 믿음·상장 전) |
| `om_hl_funding_available_at` | **감사 컬럼(피처 금지)** — 그 값이 알려진 시각. 항상 `bar_time + 1h` 이하 (테스트) |
| `source_kind` | **감사 컬럼(피처 금지)** — `backfill` / `live` / 빈 칸 |

규칙
- 정산 시각 + 1분 뒤에만 쓸 수 있음 (명세 §12). 정산 하나가 빠지면 그다음 봉은 `_ok=0` (마지막 값 1시간 5분까지만 유지)
- 정산 이력(백필)이 있는 데까지는 백필, 그 뒤는 실시간(`metaAndAssetCtxs` 정산 직전 5분 안의 마지막 `funding`)
- 실시간 값은 **매일 대조 3일 연속 통과 뒤에만** `_ok=1` (`data/features/_state/hl_funding_trust.json`). 대조 기준(차이 5e-7, 불일치 1%, 맞춘 수 100)은 [제안]
- 상장 폐지 코인: 마지막 정산 뒤 24시간에서 봉 끝
- 월 파일은 임시 파일에 쓰고 이름 바꾸기. 매일 작업은 이번 달·지난달만 다시 만든다 (그 전 달은 그대로)
- 목록은 `data/features/1h/hl/_schema.json` (`audit_columns`). AAS 로더는 감사 컬럼을 뺄 것

명령
```bash
./scripts/raw.sh features-hl                    # 전체 다시 만들기 (235코인 약 2분, 메모리 약 0.4GB) — 설치 직후 한 번
./scripts/raw.sh features-hl --months 2026-10,2026-11
./scripts/raw.sh hl-funding-daily --date 2026-11-09   # 어제 실시간 ↔ 정산 대조 (매일 작업에 들어 있음)
```
보고: `data/features/_reports/hl_funding_build_*.json`, `hl_funding_daily_<날짜>.json`

> `raw.sh`의 일회성 명령은 이제 `docker compose run -T`(+ `python -u`)로 돈다. 출력을 `| tee`로 넘길 때 빈 파일이 되던 문제 수정.

## 8-3. 관제판 일일 점검 카드 (D-027: 경고는 보는 곳이 있어야 한다)

매일 작업 끝에 `data/status/omniscope_daily.json`을 쓴다 (`./scripts/raw.sh hub-status`로 직접 만들 수도 있음). 형식은 `HEXAD_HUB_STATUS_FORMAT.md` §3.
- `ok`: "바이낸스 11-13 통과 5/5·신뢰 5 / HL펀딩 11-13 통과·대기 — 백필 규칙 경고 없음"
- `warn`: **백필 규칙 경고**(실시간이 백필 규칙보다 늦게 옴) · offset 다름 · 대조 실패 · 보고가 2일 넘게 멈춤
- 관제판 등록(AOS 담당, `ops/hub/screens.yaml`):
```yaml
- id: omniscope_daily
  name: OMNISCOPE 일일 점검
  group: OMNISCOPE
  status: { type: json_file, path: /srv/hexad-data/omniscope/status/omniscope_daily.json }
  lights: { stale_after_s: 93600, on_no_response: gray }
  owner: OMNISCOPE
```

## 9. 빈 구현 시험 (D-017 자체 점검)

```bash
.venv/bin/python tests/empty_impl_check.py --jobs 2     # 핵심 함수 50개를 하나씩 빈 코드로 바꿔 테스트 → 전부 "잡힘"이어야 정상
```
최종 인수는 구현에 참여하지 않은 검증 세션이 다시 한다.

## 10. 지키는 것

- 읽기 전용, 키 없음, 서명 라이브러리 없음 (테스트로 검사)
- `aas/`, `aas_autopilot` 건드리지 않음. `omniscope/` 폴더 안에서만
- 컨테이너: 읽기 전용 파일시스템(data만 쓰기), 권한 전부 제거, 열어 둔 포트 없음
- 되돌릴 수 없는 원본은 자동으로 지우지 않음 (디스크 보호·백업 모두)
- `contracts/` 패키지는 설계 세션의 계약 v1.1 개정본이 나온 뒤에 만든다
