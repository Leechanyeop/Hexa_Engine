# Haxa_Engine (AOS) — Claude Code 작업 지침

이 저장소는 AOS(AI Orchestration System) 구현 저장소다. 모든 작업의 기준 문서는 `docs/design.md`(AOS 설계 문서 v1.0)이다.

## 작업 시작 전

- 작업을 시작하기 전에 `docs/design.md`에서 관련 장을 먼저 읽는다.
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
