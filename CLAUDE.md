# Haxa_Engine (AOS) — Claude Code 작업 지침

이 저장소는 AOS(AI Orchestration System) 구현 저장소다. 모든 작업의 기준 문서는 `docs/design.md`(AOS 설계 문서 v1.0)이다.

## 작업 시작 전

- 작업을 시작하기 전에 `docs/design.md`에서 관련 장을 먼저 읽는다.
- HEXAD 공통 규칙 `docs/HEXAD_COMMON_RULES.md`와 현재 상태 `docs/HEXAD_STATUS.md`도 읽는다(있으면).
- 현재 구현 범위는 **MVP 1**이다 (설계 문서 10장 Development Roadmap, 11·12장의 "MVP 1에 추가되는 작업"). 그 밖의 기능은 요청이 없으면 구현하지 않는다.
- 설계 문서와 다르게 구현해야 할 이유가 생기면 코드를 바꾸기 전에 사용자에게 먼저 묻는다.

## 경로 대응

- 설계 문서의 저장소 루트 `aos/`는 이 디렉터리(`~/HexadSystems/Haxa_Engine`)를 뜻한다.
- 설계 문서 13장의 개발 경로 `~/aos-dev`도 이 디렉터리를 뜻한다.
- 운영 경로(`/opt/aos`, `/srv/aos`)는 읽거나 쓰지 않는다.

## 핵심 규칙 (설계 문서 요약)

- 계층: `api` → `services` → `models`. DB와 Vault 쓰기는 `services`에서만 한다.
- 작업·일정의 원천은 DB, 지식·학습 자료의 원천은 Markdown(Vault). Vault 쓰기는 DB → Vault 단방향, 뷰 파일 재생성과 AOS 블록 교체만 허용.
- 모든 AI 호출은 `LLMClient` 인터페이스를 거치고 `AICallLog`에 기록한다. 모델명은 설정 파일에만 둔다.
- AI 파이프라인: Claude 초안 → GPT 검토 → Claude 반영, 최대 2라운드, 토큰 예산 초과 시 중단.
- 테스트에서는 실제 API 대신 `FakeLLMClient`를 쓴다.
- 비밀값(API 키, 봇 토큰)은 `.env`에만 두고 커밋하지 않는다. `.env.example`만 커밋한다.

## 개발 규칙

- Python 3.12, FastAPI, SQLAlchemy 2.x, Alembic, APScheduler, python-telegram-bot v21.
- 스키마 변경은 항상 Alembic 마이그레이션으로 한다.
- LLM 호출 중에는 DB 트랜잭션을 열어두지 않는다.
- 설계 문서와 다르게 정한 규칙은 `docs/decisions.md`에 날짜와 이유를 적는다.
- 새 기능은 테스트와 함께 추가하고, 커밋 전 `pytest`와 `ruff`를 통과시킨다.
- 커밋은 작은 단위로, 메시지에 설계 문서의 단계(예: `MVP 1-1`)를 적는다.
- 하드웨어(아두이노, 측정 장비, 로봇)를 제어하는 코드는 사용자의 명시적 요청 없이 실행하지 않는다.
- 호스트에 패키지·서비스를 설치하거나 시스템 설정을 바꿀 수 있는 명령은 실행하지 않고 사용자에게 제시한다. 권한 상승 가능성은 읽기 전용 확인(`id`, `getent`, `dpkg -l`, 설정 파일)으로만 조사한다.

## 검증 규칙 (HEXAD Master Spec 13장)

핵심: **만든 쪽이 스스로 채점한 결과는 검증이 아니다.** Claude Code 세션은 역할을 하나만 맡는다. 세션을 시작할 때 사용자가 역할을 지정하며, 지정이 없으면 구현 세션으로 본다.

### 세션 역할

| 역할 | 하는 일 | 할 수 없는 일 |
| --- | --- | --- |
| 인수 테스트 세션 | MVP 단계 시작 전, `docs/design.md`의 완료 조건만 보고 `tests/acceptance/`에 테스트 작성 | `src/`(구현 코드) 읽기·수정 |
| 구현 세션 | 기능 구현, 단위 테스트(`tests/unit/` 등) 작성 | `tests/acceptance/` 수정·삭제·skip 처리 |
| 리뷰 세션 | diff를 완료 조건과 대조, 경계값·잘못된 입력·동시성·권한 우회를 시도, 결함은 실패하는 테스트로 증명해 `tests/review/`에 제출 | 구현 코드 수정, 기존 테스트를 통과하도록 변경 |

- 모든 세션은 역할의 계정(`agent-impl`, `agent-acceptance`, `agent-review`)에서 `aos-session --role <impl|acceptance|review> --clone ~/aos-<역할> -- claude`로 연다. 세 계정은 sudo, docker, lxd가 없고, 계정마다 자기 역할의 SSH 키 하나만 있으며 서로의 홈을 읽지 못한다. acceptance 키는 `acceptance/*`, review 키는 `review/*`에만 push하고, impl 키는 그 두 곳에 push하지 못한다.
- 인수 테스트가 명세와 맞지 않는다고 판단되면 구현 세션은 테스트를 고치지 않고 사용자에게 보고한다.
- 리뷰 세션의 결함 주장에는 실패 테스트, 재현 절차, 측정값 중 하나가 반드시 따라야 한다.
- 리뷰 세션과 공격 실험 세션은 subagent로 실행하지 않는다. 지시문은 `docs/review-session-template.md`의 양식을 쓴다.
- `tests/review/`의 테스트는 해당 결함을 고친 뒤 통과하면 `tests/regression/`으로 옮긴다.

### 통과 판정

- 통과 여부는 세션의 보고가 아니라 CI 기록으로 판정한다. push마다 `ruff`(L0), 단위 테스트와 `tests/regression/`(L1), `tests/acceptance/`(L2)가 실행된다.
- `main`은 CI PASS 기록과 사용자 승인 표시가 모두 있는 커밋만 받는다. 승인 표시는 사용자가 `sudo -u git`으로 남긴다. L2가 없는 커밋은 `--no-l2 "이유"`가 있어야 승인되고 이유가 기록된다.
- 보고할 때는 "통과했다" 대신 실행한 명령과 결과 요약(통과·실패·건너뜀 개수)을 그대로 적는다.
- 테스트를 건너뛰거나(skip, xfail) 완료 조건을 낮추는 변경은 사용자 승인 없이 하지 않는다.

### 필요한 검증 수준

| 산출물 | 필요 수준 |
| --- | --- |
| 작업 브랜치 커밋 | L0, L1 |
| main 병합 | L0–L3 + 사용자 diff 승인 |
| DB 마이그레이션 | L0–L3 + upgrade·downgrade 테스트 + 실행 전 백업 + 사용자 승인 |
| 인증·권한·보안 코드 | L0–L3 + 권한 우회 시도 테스트 + 사용자 승인 |
| MVP 단계 완료 | L0–L3 + 사용자 앞 시연 |

L3 = 리뷰 세션(새 세션 또는 다른 모델)의 적대적 리뷰.

### 기록

- 설계 문서와 다르게 정한 규칙은 `docs/decisions.md`에 날짜, 내용, 이유를 적는다.
- 검증 결과(단계, 수준, 검증 주체, 결과, 근거 경로)는 `docs/verification-log.md`에 남긴다. AOS의 `VerificationRun` 테이블이 생기면 그쪽으로 옮긴다.
- MVP 단계가 끝날 때마다 mutation testing(mutmut)을 1회 실행하고 결과를 verification-log에 남긴다.

### DB 트랜잭션

- LLM 호출, 네트워크 호출, 외부 프로세스 실행 중에는 DB 트랜잭션을 열어 두지 않는다.
