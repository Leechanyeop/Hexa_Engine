# HL·바이낸스 API 확인 기록 (OMNISCOPE 명세 v1.2 `[확인 필요]` 답)

- 작성: 2026-11-08 (OMNISCOPE 세션, 0단계) · 갱신: 2026-11-08 12:35 KST (서버 실측 반영)
- 확인 방법: 공식 문서(Hyperliquid GitBook) 우선, 공식 페이지를 직접 못 연 항목은 출처를 따로 적음
- **서버 실측** 표시 항목은 0단계 가동·백필 보고서(`data/raw/backfill/_reports/`)로 최종 확정
- 설계 세션은 이 문서를 보고 명세에 반영 (나중에 RTIA `hl_docs_*` 감시 소스와 연결)

## 1. Hyperliquid WebSocket

| 항목 | 답 | 근거 | 확인일 |
|---|---|---|---|
| 체결(`trades`) 필드 | `coin, side, px, sz, hash, time, tid, users` — `users = [매수자, 매도자]` | 공식 문서 WebSocket › Subscriptions (WsTrade) | 2026-11-08 |
| `tid` 의미 | 매수·매도 주문 ID 쌍의 50비트 해시 | 공식 문서 | 2026-11-08 |
| 체결 메시지의 청산 구분 | **없음** (WsTrade에 청산 필드 없음) | 공식 문서 | 2026-11-08 |
| 시장 전체 청산 구독 | **없음.** 청산은 사용자 단위 구독에만 나옴: `userEvents`(WsLiquidation: lid, liquidator, liquidated_user, liquidated_ntl_pos, liquidated_account_value), `userFills`(WsFill.liquidation: liquidatedUser, markPx, method=market/backstop), `userNonFundingLedgerUpdates` | 공식 문서 | 2026-11-08 |
| `l2Book` 형식 | `{coin, levels: [매수[], 매도[]], time}`, 단계마다 `{px, sz, n}`. 옵션 `nSigFigs`, `mantissa`, `fast` | 공식 문서 | 2026-11-08 |
| `l2Book` 단계 수 | 기본 20단계 (fast 옵션이면 5단계) → 0단계는 기본값(20) 그대로 저장 | 공식 문서 | 2026-11-08 |
| 연결 유지 | 클라이언트가 `{"method":"ping"}` 전송 → `{"channel":"pong"}`. 0단계는 30초마다 ping, 데이터 60초 없으면 재연결 | 공식 문서(heartbeat) + 구현 | 2026-11-08 |
| **서버 실측** 상장 코인 수 | 실시간 수집 대상(상장폐지 제외) 약 179개 → 구독 358개, 연결 4개. 펀딩 백필 대상(상장폐지 포함) 235개 | 서버 `status`·백필 로그 | 2026-11-08 |
| **서버 실측** 체결 지연 | 받은 시각 − 체결 시각: 중간값 233~266ms, 95% 294~502ms (서버 시계 오차 0.05~0.5ms) | 서버 하트비트 | 2026-11-08 |

### 1.1 청산 데이터 — 설계 세션 판단 필요
공개 체결 스트림만으로는 청산 체결을 구분할 수 없다. 사용자 단위 구독은 IP당 **고유 사용자 10명** 한도라 시장 전체 청산 수집에 쓸 수 없다. 선택지(설계 세션 결정 대상):
1. Phase 2 주소 추적 대상(상위 주소)만 `userFills` REST 주기 조회 → 그 주소들의 청산만 수집
2. HL 비검증 노드(non-validator node)를 서버에서 돌려 노드가 쓰는 전체 체결 기록에서 청산 추출 `[확인 필요: 노드 출력 형식·요구 사양]`
3. 외부 데이터 제공자 사용
4. 체결 패턴(같은 hash에 다수 체결 등)으로 추정 — 정확도 낮음, 비권장

→ 0단계는 체결 원본(주소 포함)만 확실히 모은다. 청산 원본 수집은 위 결정 후.

## 2. Hyperliquid 속도 제한 (IP 단위)

| 항목 | 한도 | 0단계 사용량 |
|---|---|---|
| REST 가중치 | **1200/분** | 수집기 약 20/분 (metaAndAssetCtxs 20 × 1회/분 + meta 20 × 1회/시간) |
| info 요청 가중치 | l2Book·allMids·clearinghouseState 등 2, userRole 60, **그 외 20** (meta·metaAndAssetCtxs·fundingHistory 포함) | — |
| 페이지 응답 추가 가중치 | fundingHistory·recentTrades·userFills 등 **응답 20건당 +1** | 펀딩 백필 요청당 약 45 |
| WS 연결 수 | **최대 10** | 기본 설정 최대 8, 실제 4개 |
| **새 WS 연결 속도** | **분당 30개** (설계 세션이 공식 문서로 확인, 2026-11-08) | 연결마다 1→2→4…최대 60초 지수 백오프 + 0~1초 무작위 지연. 4개가 동시에 끊겨도 첫 1분 최대 약 24회. 수집기 재시작은 4개를 한꺼번에 새로 열고 백오프가 초기화되므로 짧은 간격 반복 재시작 금지. 여러 연결을 묶는 공용 속도 제한기는 정식 수집기에서 |
| WS 구독 수 | **최대 1000** | 코인당 2개(trades, l2Book) → 358. 950 넘으면 오류 로그 |
| 사용자 단위 구독 고유 사용자 | 최대 10 | 0단계 사용 안 함 (Asset Guard에서 사용) |
| 보낸 메시지 | 2000/분 (전체 연결 합) | 구독 시 0.05초 간격, ping 연결당 2/분 |
| 동시 post 메시지 | 100 | 사용 안 함 |

근거: 공식 문서 *Rate limits and user limits* (2026-11-08 확인).
※ 백필 기본 한도는 600/분(공식의 절반) — 수집기와 같은 IP를 쓰므로. **백필은 소스마다 하나만 실행할 것** (2개면 1,200/분 초과).
※ **서버 실측 백필 속도**: HL 펀딩 2023-01-01부터 코인당 약 4.6분 → 235개 전체 약 18시간.

## 3. Hyperliquid info (REST)

| 항목 | 답 | 근거 |
|---|---|---|
| 시간 범위 응답 상한 | **최대 500건**. 더 받으려면 마지막 시각을 다음 `startTime`으로 | QuickNode HL info 문서(공식 문서 문구 인용) |
| `fundingHistory` 요청 | `{"type":"fundingHistory","coin":C,"startTime":ms,"endTime":ms(선택)}` | @nktkas/hyperliquid SDK 스키마 |
| `fundingHistory` 응답 | `[{coin, fundingRate, premium, time}]` (숫자는 문자열) | 같은 곳 |
| → 명세 변경 | "7일 단위 분할" 대신 **500건 페이지 이어받기** (요청 수 약 1/3) | 구현 |
| 펀딩 주기 | 1시간 `[서버 실측 대기: 백필 완료 후 보고서 interval_ms_mode = 3600000인지]` | 미확정 |
| `metaAndAssetCtxs` 응답 | `[meta, [ctx…]]`, ctx 필드 `funding, openInterest, oraclePx, markPx, midPx, premium, dayNtlVlm, impactPxs[매수, 매도], prevDayPx, dayBaseVlm` | Chainstack 문서 + 공식 예시 |
| `openInterest` 단위 | `[서버 실측 대기]` 코인 수량으로 보임 → `openInterest × markPx`가 HL 화면 OI(USD)와 맞는지 확인 | 미확정 |
| `funding` 값 의미 | 현재 1시간 예상 펀딩률 `[서버 실측 대기]` | 미확정 |
| meta 상장폐지 표시 | universe 항목 `isDelisted: true` → 실시간 수집에서 제외, 펀딩 백필은 포함 | 구현 |
| 빌더 상장 무기한(HIP-3, `dex` 인자) | 0단계 범위 밖 — 기본 dex만 수집 `[설계 세션: 수집 여부 결정]` | — |
| `recentTrades` (재연결 시 보충) | 0단계 미사용. 정식 Observer에서 확인 | — |

## 4. 바이낸스 (data.binance.vision)

| 항목 | 답 | 근거 |
|---|---|---|
| metrics 파일 경로 | `data/futures/um/daily/metrics/{SYM}/{SYM}-metrics-{YYYY-MM-DD}.zip` (+ `.CHECKSUM` sha256) | 이슈 #211 + **서버 실측 (파일 17,710개 받음)** |
| metrics 컬럼 | `create_time, symbol, sum_open_interest, sum_open_interest_value, count_toptrader_long_short_ratio, sum_toptrader_long_short_ratio, count_long_short_ratio, sum_taker_long_short_vol_ratio` — **17,710개 파일 모두 같은 머리글** | **서버 실측 2026-11-08** |
| metrics 해상도 | **5분 확정.** 10개 코인 × 2022-01-01~2026-11-06(1,771일, 빠진 날 0, 체크섬 불일치 0). 행 간격 300초가 약 99.2%, 600초(5분 한 칸 빠짐)가 약 0.8%(코인당 약 3,500곳) | **서버 실측 2026-11-08** (백필 보고서 `binance_metrics_20261108T015535Z.json`) |
| metrics 공개 시점 | 일별 파일 → 하루가 끝난 뒤 공개. 백테스트 시점 규칙은 명세 §12(다음 날 00:00 UTC + 1시간). 실시간 사용은 따로 받아야 함 (설계 세션 §4-20) | 명세 |
| 명세 `binance_metrics` 테이블 컬럼 대응 `[추정 — RTIA 확인]` | 바이낸스 API 이름과 짝: `sum_open_interest`=OI(코인 수), `sum_open_interest_value`=OI(USDT), `count_toptrader_long_short_ratio`=상위 트레이더 **계정 수** 롱/숏 비율(topLongShortAccountRatio), `sum_toptrader_long_short_ratio`=상위 트레이더 **포지션** 롱/숏 비율(topLongShortPositionRatio), `count_long_short_ratio`=전체 계정 롱/숏 비율(globalLongShortAccountRatio), `sum_taker_long_short_vol_ratio`=시장가 매수/매도 거래량 비율(takerlongshortRatio) | 이름 대응 추정 |
| 청산 이력 파일 (liquidationSnapshot) | USDⓈ-M은 **2024-03-31 이후 새 파일 없음** → 청산은 Phase 3 실시간 수집(바이낸스 청산 주문 스트림)으로 | binance-public-data 이슈 #337 |
| 펀딩 이력 | REST `GET /fapi/v1/fundingRate` (키 불필요, limit 1000, 이 엔드포인트 IP당 5분 500회) — AAS 보유분 먼저 확인 | 바이낸스 공식 API 문서(기억 기반, `[서버 실측 대기]`) |

### 4.1 바이낸스 metrics 실시간 (폴러, 설계안 O-6)

| 지표 | 엔드포인트 (GET, fapi.binance.com, 키 없음) | 응답 필드 → 피처 | 백필 파일 컬럼 |
|---|---|---|---|
| OI | `/futures/data/openInterestHist` | `sumOpenInterest` → `om_oi_coin`, `sumOpenInterestValue` → `om_oi_usd` | `sum_open_interest`, `sum_open_interest_value` |
| 상위 트레이더 계정 비율 | `/futures/data/topLongShortAccountRatio` | `longShortRatio` → `om_ls_top_acct` | `count_toptrader_long_short_ratio` |
| 상위 트레이더 포지션 비율 | `/futures/data/topLongShortPositionRatio` `[확인 필요: 경로]` | `longShortRatio` → `om_ls_top_pos` | `sum_toptrader_long_short_ratio` |
| 전체 계정 비율 | `/futures/data/globalLongShortAccountRatio` | `longShortRatio` → `om_ls_global_acct` | `count_long_short_ratio` |
| 시장가 매수/매도 | `/futures/data/takerlongshortRatio` | `buySellRatio` → `om_taker_ratio` | `sum_taker_long_short_vol_ratio` |

- 공통 인자 `symbol`, `period=5m`, `limit`(기본 30, 최대 500), `startTime`/`endTime` — **최근 30일만** 조회 가능 (공식 문서)
- 한도: **IP당 5분 1000회** (공식 문서, IP 가중치 0). 폴러는 10코인 × 5지표 = 5분에 50회
- 응답 `timestamp`의 의미(구간 시작/끝) `[확인 필요]` — 공식 문서 예시 설명은 "구간 끝 시각". 매일 대조(`metrics_daily`)가 백필 파일 `create_time`과 몇 초 어긋나는지 실측해서 보고 (`best_offset_sec`). 설정값과 다르면 실시간 값을 믿지 않음
- 필드 → 컬럼 대응은 **추정**. 매일 대조에서 값이 0.01% 안으로 맞으면 대응이 맞다는 실측 증거가 됨
- 공개 지연(처음 받은 시각 − 행 시각) 분포를 매일 보고. 95%가 5분을 넘으면 백필 규칙(`create_time + 5분`) 재검토 (설계 세션)
- **실측 (서버 11-09~12, 코인 10개)**: 실시간 `timestamp` − 5분 = 파일 `create_time` (oi_coin·oi_usd·ls_top_pos 불일치 0). 처음 받는 시각 = `timestamp` + 약 362초(p95 367초, 가끔 60초) → 파일 `create_time` 값은 **create_time + 약 11분**에 알려짐 → 백필 규칙을 `create_time + 15분`으로 고침(0.3판). 계정 수 롱숏 비율 2개(`count_toptrader_long_short_ratio`, `count_long_short_ratio`)는 값이 같고 반올림 차이만(최대 3.3e-4). **`sum_taker_long_short_vol_ratio` ↔ `takerlongshortRatio.buySellRatio`는 전부 불일치(최대 49배, 지연 약 664초) — 대응 미확정 `[확인 필요]`**, 출구 파일에서 사용 중지. 일일 보고가 offset −30분~+10분 후보별 일치 수를 지표마다 보고하므로 0.3판 첫 보고에서 taker의 시각 어긋남인지 정의 차이인지 가려짐

## 5. 출처
- Hyperliquid 공식 문서: WebSocket Subscriptions, Rate limits and user limits — hyperliquid.gitbook.io
- QuickNode Hyperliquid info endpoints 문서 (500건 상한·페이지 방법)
- Chainstack `metaAndAssetCtxs` 레퍼런스
- @nktkas/hyperliquid SDK `fundingHistory` 스키마
- github.com/binance/binance-public-data 이슈 #211(metrics), #337(liquidationSnapshot 중단)
- 서버 실측: `omniscope_raw` 하트비트, 백필 보고서 (2026-11-08)
- 바이낸스 개발자 문서: USDⓈ-M Futures Market Data — Long/Short Ratio (globalLongShortAccountRatio) 페이지 (2026-11-08 확인: 30일, 5분 1000회, limit 최대 500)
