# AOS 설계 문서 v1.0

Nov 5, 2026 · @BlackHood

## 개요

AOS(AI Orchestration System)는 사용자가 목표를 입력하면 AI가 설계하고, 사용자가 승인한 로드맵을 작업으로 바꿔 매일 실행을 돕는 개인용 시스템이다. 이 문서는 MVP 1을 구현하기 위한 설계 기준이다.

**MVP 1 최종 목표:** 프로젝트 목표 입력 → AI 설계 → 사용자 승인 → 로드맵·작업 생성 → Obsidian 저장 → 매일 할 일을 Telegram으로 알림.

### 설계 원칙

1. **AI 독립성** — 모든 모델 호출은 `LLMClient` 인터페이스를 거친다. 모델 추가는 어댑터 하나로 끝난다.
2. **데이터 영속성** — 결정, 작업 상태, 학습 기록은 DB에 남는다. AI 대화가 사라져도 프로젝트는 복원된다.
3. **인간 중심 실행** — AI는 제안하고, 사용자가 승인하고, 시스템은 실행을 지원한다. 중요한 설계 변경은 승인 없이 반영되지 않는다.
4. **원천 분리** — 작업과 일정의 원천은 DB, 지식과 학습 자료의 원천은 Markdown이다.
5. **정해진 쓰기 경로** — AI는 DB와 Markdown을 직접 수정하지 않는다. 서비스 계층의 함수만 호출한다.

### 확정된 결정 사항

| 항목 | 결정 |
| --- | --- |
| 플랫폼 | 로컬 웹 기반 (FastAPI) |
| 초기 인터페이스 | Obsidian + Telegram (웹 대시보드는 이후) |
| Backend | Python 3.12 + FastAPI |
| 데이터베이스 | SQLite + SQLAlchemy 2.x + Alembic |
| AI 모델 | Claude API + OpenAI API |
| AI 협업 | Claude 초안 → GPT 검토 → Claude 반영 (순차) |
| 지식관리 | Obsidian Markdown Vault |
| 작업관리 | DB 중심 |
| 스케줄러 | APScheduler (프로세스 내장) |
| 배포 | Docker / docker compose |
| 운영 환경 | Ubuntu 전용 서버 24시간 운영, 처음부터 서버에서 개발 (개발·운영 분리, 13장) |
| 버전관리 | Git (코드 + Vault 각각) |

## 1. System Architecture

AOS는 인터페이스 → API → 서비스 → 저장소의 4계층 구조다. Telegram과 이후 웹 대시보드는 모두 같은 REST API를 쓰고, DB와 Vault에 대한 쓰기는 서비스 계층만 할 수 있다.

&#91;embedded content: AOS MVP 1 아키텍처 · 4계층, 서비스 6개\]

Scheduler는 API를 거치지 않고 서비스 계층 안에서 Telegram으로 직접 알림을 보낸다. Obsidian은 사용자가 읽고 메모하는 곳이며, 작업 상태 변경은 Telegram이나 API로만 들어온다.

### 컴포넌트 역할

| 컴포넌트 | 역할 | 의존 대상 |
| --- | --- | --- |
| Telegram Bot | 명령 입력, 작업 완료, 알림 수신 (설계 승인은 CLI·API, 공통 approval 서비스 생긴 뒤 그 버튼 — D-019) | FastAPI |
| FastAPI | 인증, 요청 검증, 라우팅 | 서비스 계층 |
| AI Pipeline | 설계 초안·검토·반영, 예산 관리 | LLMClient, Context Manager |
| Roadmap Engine | 승인된 설계를 Phase·Task·의존성으로 변환 | Task Service |
| Context Manager | AI 호출용 맥락 묶음 조립, 설계 요약 갱신 | SQLite |
| Task Service | 상태 전이, 의존성·순환 검사, 이력 기록 | SQLite |
| Obsidian Writer | 뷰 파일 생성, AOS 블록 교체 | SQLite, Vault |
| Scheduler | 오늘의 작업 선정, 정기 알림 | Task Service, Telegram |
| LLMClient | 모델 공통 인터페이스, 호출 로그 | Anthropic·OpenAI API |

### 핵심 데이터 흐름 (MVP 1)

1. 사용자가 Telegram `/new`로 목표 입력 → Project 생성(draft).
2. AI Pipeline이 Context Pack을 받아 설계안을 만들고 `DesignDoc`으로 저장.
3. Telegram으로 설계 요약 + 승인 방법 안내 발송 (버튼 없음).
4. 승인 → Roadmap Engine이 Phase·Task·의존성 생성, Context Manager가 요약과 결정 저장.
5. Obsidian Writer가 Overview·Roadmap·작업 노트 생성.
6. 다음 날 08:30 Scheduler가 오늘의 작업 발송 → 사용자가 `/done` → 상태 갱신 → Vault 재생성.

## 2. Database ERD

MVP 1은 11개 테이블로 구성한다(에이전트 확장용 \`Agent\`, \`AgentRun\` 포함). 중심은 `Project → Phase → Task` 계층과, 작업 간 의존성을 담는 `TaskDependency`, 맥락을 담는 `Decision`, 비용·품질 추적을 위한 `AICallLog`다. 모든 테이블은 `id`(UUID 문자열), `created_at`, `updated_at`을 공통으로 가진다.

### 관계 요약

- Project 1 : N Phase, Phase 1 : N Task
- Task N : M Task (TaskDependency로 연결, 순환 금지)
- Project 1 : N Decision, Project 1 : N DesignDoc, Project 1 : N PipelineRun
- PipelineRun 1 : N AICallLog
- Task 1 : N TaskLog (상태 변경 이력)

### Project

| 컬럼 | 타입 | 설명 |
| --- | --- | --- |
| name | str | 프로젝트명 |
| goal | text | 사용자가 입력한 원래 목표 |
| status | enum | draft · designing · awaiting\_approval · active · paused · done |
| vault\_path | str | Vault 내 프로젝트 폴더 (`01_Projects/<slug>`) |
| current\_design\_id | FK → DesignDoc | 현재 확정된 설계안 |
| summary | text | Context Manager가 유지하는 설계 요약 |

### Phase

| 컬럼 | 타입 | 설명 |
| --- | --- | --- |
| project\_id | FK → Project |  |
| order | int | 로드맵 순서 |
| name | str | 예: 개발환경 구축 |
| goal | text | 이 단계의 목표 |
| exit\_criteria | text | 단계 완료 기준 |
| status | enum | pending · active · done |

### Task

| 컬럼 | 타입 | 설명 |
| --- | --- | --- |
| phase\_id | FK → Phase |  |
| project\_id | FK → Project | 조회 편의용 중복 키 |
| title / description | str / text | 작업명, 설명 |
| type | enum | setup · learn · implement · hardware · document |
| priority | int | 1(높음) \~ 5(낮음) |
| estimate\_min | int | AI 추정 소요 시간(분) |
| actual\_min | int | 실제 소요 시간(분), 완료 시 입력 |
| due\_date | date | 선택 |
| done\_criteria | JSON | 유형별 완료 조건 (`{"kind":"command","check":"ros2 --version"}` 등) |
| status | enum | todo · ready · in\_progress · blocked · done · skipped |
| note\_path | str | 연결된 Obsidian 노트 경로 |

Task에는 사람이 읽는 표시용 코드 `code`(예: `T-0012`, 프로젝트 내 순번)를 추가로 둔다. Telegram 명령과 Obsidian 파일명에 쓰고, UUID는 내부 키로만 쓴다.

에이전트 확장을 위해 Task에 두 필드를 더 둔다.

| 컬럼 | 타입 | 설명 |
| --- | --- | --- |
| executor | enum | ai · human\_learning · human — 누가 수행하는가. human\_learning은 사람이 학습하며 직접 수행하고 AI는 교육·검토만 한다 |
| assigned\_agent\_id | FK → Agent | ai 작업일 때 담당 에이전트 (MVP 2부터 사용) |

### TaskDependency

| 컬럼 | 타입 | 설명 |
| --- | --- | --- |
| task\_id | FK → Task | 뒤에 오는 작업 |
| depends\_on\_id | FK → Task | 먼저 끝나야 하는 작업 |

`(task_id, depends_on_id)`는 유일하며, 삽입 시 순환 여부를 검사한다. 선행 작업이 모두 `done` 또는 `skipped`이면 `todo` → `ready`로 자동 전환한다. 진행 중(`in_progress`) 작업에 아직 끝나지 않은 선행 작업을 추가하는 요청은 거부한다(409).

작업을 건너뛰면(`skipped`) 뒤 작업의 선행 조건이 충족된 것으로 본다. 영향이 크므로 건너뛰기 전에 영향받는 뒤 작업 목록을 보여주고 사용자 확인을 받는다.

추가 전이 규칙은 다음과 같다.

- `ready` 작업은 `start` 없이 바로 `done`으로 완료할 수 있다.
- `blocked` 작업은 `start`로 재개한다.
- 다른 프로젝트의 작업은 선행 작업으로 지정할 수 없다(409).

### Decision

| 컬럼 | 타입 | 설명 |
| --- | --- | --- |
| project\_id | FK → Project |  |
| title | str | 결정 내용 한 줄 |
| context / rationale | text | 배경, 이유 |
| status | enum | proposed · accepted · superseded |
| superseded\_by | FK → Decision | 대체된 경우 |
| source | enum | user · ai\_pipeline |

### DesignDoc

| 컬럼 | 타입 | 설명 |
| --- | --- | --- |
| project\_id | FK → Project |  |
| version | int | 1부터 증가 |
| content | JSON | 구조화된 설계안 (개요, 단계, 작업 초안) |
| review | JSON | GPT 검토 결과 |
| status | enum | draft · approved · rejected |
| pipeline\_run\_id | FK → PipelineRun | 생성한 실행 |

### PipelineRun / AICallLog

| 컬럼 | 테이블 | 설명 |
| --- | --- | --- |
| project\_id, kind, status | PipelineRun | 실행 종류(design · revise), 상태(running · done · failed · over\_budget) |
| rounds, budget\_tokens, used\_tokens | PipelineRun | 검토 횟수와 예산 |
| run\_id, step | AICallLog | draft · review · revise |
| agent\_run\_id | AICallLog | FK → AgentRun, nullable. AgentRun 단위가 아닌 호출이면 null |
| attempt | AICallLog | 시도 번호. 같은 호출 안에서 1부터 시작한다 |
| provider, model | AICallLog | anthropic / openai, 실제로 응답한 모델 (응답이 없으면 요청한 모델) |
| prompt\_hash, input\_tokens, output\_tokens | AICallLog | 프롬프트 원문은 파일로, 해시만 DB에 |
| cost\_usd, latency\_ms, error | AICallLog | 비용, 지연, 오류 |

AICallLog는 호출이 아니라 시도마다 한 행이다. 재시도, 스키마 재요청, 서버 측 fallback의 시도도 각각 한 행이며, 토큰과 비용은 그 시도의 값이다.

### TaskLog

| 컬럼 | 타입 | 설명 |
| --- | --- | --- |
| task\_id | FK → Task |  |
| from\_status / to\_status | enum | 상태 변경 |
| channel | enum | telegram · api · scheduler |
| note | text | 메모, 검증 결과 |

### Agent

에이전트는 모델이 아니라 역할 정의다. 같은 모델 API를 쓰는 여러 에이전트가 있을 수 있다.

| 컬럼 | 타입 | 설명 |
| --- | --- | --- |
| key | str | planner · reviewer · executor · knowledge · educator · researcher |
| role | text | 역할 한 줄 설명 |
| prompt\_path | str | `app/agents/prompts/<key>.md` |
| model\_ref | str | 설정 파일의 역할 매핑 키 (모델명 직접 저장 안 함) |
| reviewer\_ref | str | 교차 검토 모델 키, 없으면 null |
| tools | JSON | 허용 도구 목록 (예: `["read_context", "submit_design"]`) |
| memory\_scope | enum | project · task — 접근 가능한 맥락 범위 |
| enabled | bool | 단계적 도입용 |

### AgentRun

| 컬럼 | 타입 | 설명 |
| --- | --- | --- |
| agent\_id | FK → Agent |  |
| project\_id / task\_id | FK | 작업 대상 |
| pipeline\_run\_id | FK → PipelineRun | 상위 실행 |
| input\_ref | str | 받은 Context Pack 또는 작업 명세 파일 |
| output\_ref | str | 제출한 산출물 (설계안, diff, 노트) |
| status | enum | queued · running · submitted · accepted · rejected · failed |
| verdict | JSON | 검증 결과 (테스트, 리뷰 이슈) |

AgentRun 1 : N AICallLog. 에이전트별 작업 이력(Agent Memory)은 별도 저장소 없이 AgentRun을 조회해 만든다.

자기개선 확장(12장)을 위해 MVP 1부터 다음 필드를 기록한다. 나중에 소급해서 만들 수 없는 데이터이기 때문이다.

| 테이블 | 추가 컬럼 | 설명 |
| --- | --- | --- |
| AgentRun | agent\_version | 프롬프트 파일 해시 + 모델명 + 도구 목록의 해시 |
| TaskLog | failure\_category | 실패·막힘 분류 (spec · env · bug · design · hardware · knowledge · other) |
| TaskLog | failure\_detail | 실패 원인 설명 |

## 3. API Specification

REST API는 `/api/v1` 아래에 둔다. Telegram 봇과 이후 웹 대시보드는 모두 이 API의 클라이언트다. 로컬 전용이지만 `X-API-Key` 헤더로 인증하고, 오래 걸리는 AI 작업은 `202 Accepted`와 실행 ID를 돌려준다.

### Projects

| 메서드 | 경로 | 설명 |
| --- | --- | --- |
| POST | /projects | 목표를 입력해 프로젝트 생성 (status = draft) |
| GET | /projects | 프로젝트 목록과 진행률 |
| GET | /projects/{id} | 상세: 단계, 진행률, 현재 설계 |
| PATCH | /projects/{id} | 이름, 상태(paused 등) 변경 |

### Design (AI Pipeline)

| 메서드 | 경로 | 설명 |
| --- | --- | --- |
| POST | /projects/{id}/design | 설계 파이프라인 실행 → 202 + run\_id |
| GET | /runs/{run\_id} | 실행 상태, 사용 토큰, 비용 |
| GET | /projects/{id}/designs | 설계안 버전 목록 |
| POST | /designs/{id}/approve | 승인 → Roadmap Engine이 Phase·Task 생성 |
| POST | /designs/{id}/reject | 반려 + 피드백 → 다음 버전 수정 실행 |

### Tasks

| 메서드 | 경로 | 설명 |
| --- | --- | --- |
| GET | /tasks/today | 오늘 할 수 있는 작업 (ready, 우선순위 순) |
| GET | /projects/{id}/tasks | 프로젝트 작업 목록 (status 필터) |
| POST | /tasks/{id}/start | in\_progress로 변경 |
| POST | /tasks/{id}/complete | 완료 요청 (actual\_min, 메모, 검증 결과) |
| POST | /tasks/{id}/block | blocked + 사유 |
| GET | /tasks/{id}/skip-preview | 건너뛰면 영향받는 뒤 작업 목록 |
| POST | /tasks/{id}/skip | 건너뛰기 (확인한 영향 목록이 현재와 다르면 409) |
| POST | /tasks/{id}/dependencies | 선행 작업 추가 (순환이거나, 진행 중 작업에 미완료 선행 작업을 추가하면 409) |

### Context & Knowledge

| 메서드 | 경로 | 설명 |
| --- | --- | --- |
| GET | /projects/{id}/context | AI에 주입할 맥락 묶음 (요약, 승인된 결정, 상태) |
| POST | /projects/{id}/decisions | 결정 기록 추가 |
| POST | /projects/{id}/sync-vault | DB → Obsidian 뷰 파일 재생성 |

### System

| 메서드 | 경로 | 설명 |
| --- | --- | --- |
| GET | /health | 상태 확인 |
| GET | /usage | 기간별 AI 토큰·비용 합계 |
| POST | /telegram/webhook | Telegram 업데이트 수신 (폴링 모드면 미사용) |

### 공통 규칙

- 응답은 `{"data": …, "error": null}` 형식으로 통일한다.
- 상태 전이 규칙 위반은 `409 Conflict`(예: 선행 작업이 남은 작업의 start).
- 요청·응답 스키마는 Pydantic 모델로 정의하고, FastAPI가 OpenAPI 문서를 자동 생성한다.

### 공개 계약: 작업 API (MVP 1-1)

인수 테스트의 기준이다. 인수 테스트는 이 절과 2장, 4장의 공개 계약만 보고 작성하며, 여기 없는 이름에 의존하지 않는다. 표의 API는 Telegram 등 다른 채널이 생기기 전 MVP 1-1에서 먼저 구현한다.

**실행 방법**

| 항목 | 계약 |
| --- | --- |
| 앱 | `app.main:app` (ASGI). `uvicorn app.main:app --port <포트>`로 실행한다 |
| 작업 디렉터리 | 저장소 루트 |
| DB | 환경 변수 `DATABASE_URL`(예: `sqlite:///<tmp_path>/aos.db`). 프로세스 시작 시 한 번 읽는다 |
| 스키마 생성 | 같은 환경 변수로 `alembic upgrade head` |
| 인증 키 | 환경 변수 `API_KEY`. 비어 있거나 없으면 인증이 필요한 요청을 모두 거부한다 |
| 테스트 데이터 | 작업을 만드는 API는 MVP 1-1에 없다. `app.models`의 `Project`, `Phase`, `Task`, `TaskDependency`와 2장의 컬럼으로 DB에 직접 넣는다. `id`, `created_at`, `updated_at`은 생략할 수 있다. `Task`의 필수 값은 `project_id`, `phase_id`, `code`, `title`, `type`, `status`다 |
| 직접 삽입의 범위 | **`app.models` 직접 삽입은 픽스처 준비용으로만 허용한다.** 검증 대상 동작(상태 전이, 의존성 추가, 건너뛰기)을 직접 삽입으로 대신하지 않는다. 결과는 API 응답으로 확인하고, 응답에 없는 `TaskLog`와 `AICallLog`, 거부된 요청이 남긴 DB 상태만 읽어서 확인한다 |
| CI 실행 조건 | 임시 파일은 pytest의 `tmp_path`에만 쓴다. 그 밖의 경로는 격리로 막힌다. `conftest.py`는 `tests/acceptance/` 안의 것만 읽고, push된 pytest 설정(`addopts` 등)은 쓰지 않는다. 플러그인 자동 로드는 꺼져 있다 |

**인증과 응답**

- `/health`를 뺀 표의 모든 경로는 헤더 `X-API-Key`가 필요하다. 없거나 틀리면 401이다.
- 성공은 200과 `{"data": …, "error": null}`, 실패는 `{"data": null, "error": "<메시지>"}`다.
- 없는 작업은 404, 요청 본문 검증 실패는 422, 전이 규칙 위반은 409다.

**경로**

| 메서드 | 경로 | 요청 본문 | 성공 시 `data` |
| --- | --- | --- | --- |
| GET | `/api/v1/health` | 없음 | `{"status": "ok", "env": …}` |
| POST | `/api/v1/tasks/{id}/start` | 없음 | 작업 |
| POST | `/api/v1/tasks/{id}/complete` | 없거나 `{"actual_min": 0 이상 2147483647 이하 정수, "note": 문자열, "verification_result": 문자열}`, 모두 선택 | 작업 |
| POST | `/api/v1/tasks/{id}/block` | `{"reason": 공백만이 아닌 문자열, "failure_category": 선택}` | 작업 |
| POST | `/api/v1/tasks/{id}/dependencies` | `{"depends_on_id": 선행 작업 id}` | 뒤 작업 |
| GET | `/api/v1/tasks/{id}/skip-preview` | 없음 | 영향받는 작업 목록 |
| POST | `/api/v1/tasks/{id}/skip` | `{"confirmed_affected_ids": [id, …], "confirmed_ready_ids": [id, …], "note": 선택}`. `confirmed_ready_ids`는 생략하면 빈 목록 | 작업 |

문자열 필드에 짝 없는 서로게이트가 있으면 422다. 처리되지 않은 서버 오류는 500과 `{"data": null, "error": "<메시지>"}`이며 내부 정보를 담지 않는다. `verification_result`는 `TaskLog.note`에 `검증 결과: <값>`으로 함께 남고 완료를 막지 않는다.

작업 응답에는 `id`, `code`, `status`, `actual_min`이 있다. 영향받는 작업 항목에는 `id`, `code`, `title`, `status`, `will_become_ready`가 있다. `failure_category`는 2장 TaskLog의 분류 값이다. 상태 변경마다 `TaskLog` 한 건이 `channel = api`로 남는다.

**상태 전이**

| 요청 | 허용되는 현재 상태 | 결과 | 그 밖의 상태 |
| --- | --- | --- | --- |
| start | `ready`, 그리고 선행 작업이 모두 끝난 `blocked` | `in_progress` | 409 |
| complete | `ready`, `in_progress` | `done` | 409 |
| block | `todo`, `ready`, `in_progress` | `blocked` | 409 |
| skip | `done`, `skipped`를 뺀 모든 상태 | `skipped` | 409 |

**의존성과 건너뛰기**

- 끝난 작업은 `done` 또는 `skipped`다. 선행 작업이 모두 끝나면 `todo` 작업은 `ready`가 된다.
- 다음 의존성 추가는 409이고 아무것도 저장하지 않는다: 순환(자기 자신 포함), 이미 등록된 쌍, 다른 프로젝트의 작업, 끝나지 않은 선행 작업을 `in_progress`나 끝난 작업에 추가.
- `ready` 작업에 끝나지 않은 선행 작업을 추가하면 200이고 그 작업은 `todo`로 돌아간다.
- `skip-preview`는 끝나지 않은 뒤 작업을 전이적으로 돌려주되 이미 끝난 작업 너머로는 가지 않는다. `will_become_ready`는 이 작업을 건너뛰면 그 뒤 작업이 `ready`가 되는지를 뜻한다.
- `skip`의 `confirmed_affected_ids`가 현재 영향 목록과, `confirmed_ready_ids`가 현재 `will_become_ready`가 참인 작업 목록과 집합으로 다르면 409이고 상태를 바꾸지 않는다.

## 4. AI Pipeline

설계 파이프라인은 Claude 초안 → GPT 검토 → Claude 반영의 고정 3단계이며, 검토는 최대 2라운드, 실행당 토큰 예산을 넘으면 즉시 멈춘다. 모든 단계의 출력은 JSON 스키마로 강제하고, 모든 호출은 `AICallLog`에 남긴다.

### LLMClient 인터페이스

```python
class LLMClient(Protocol):
    provider: str          # "anthropic" | "openai"
    model: str

    async def generate(
        self,
        system: str,
        messages: list[Message],
        response_schema: type[BaseModel] | None = None,
        max_tokens: int = 4000,
    ) -> LLMResult: ...    # text, parsed, input_tokens, output_tokens, cost_usd
```

- 어댑터: `AnthropicClient`, `OpenAIClient`. 새 모델은 어댑터 하나만 추가한다.
- 역할 매핑은 설정 파일에서 정한다: `designer: anthropic/<model>`, `reviewer: openai/<model>`. 모델명은 코드에 하드코딩하지 않는다.
- 재시도: 네트워크·429·5xx 오류는 지수 백오프로 최초 1회 + 재시도 최대 3회 = 최대 4회 호출한다. 스키마 파싱 실패는 최초 1회 + 재요청 1회 = 최대 2회 호출 후 실패 처리. 거절과 `max_tokens` 잘림은 재시도하지 않는다.
- SDK 자체 재시도는 끄고, 시도마다 `AICallLog` 한 행을 남긴다(시도 번호, 실제 응답 모델, 오류, 토큰, 비용).
- `retry-after`는 일시적 오류 전체(429, 5xx)에서 따르되, 유한한 양수만 인정하고 대기는 120초를 넘지 않는다.
- **Anthropic 서버 측 fallback은 기본값 끄기다.** 거절은 위 규칙대로 재시도 없이 실패 처리한다. `config/models.toml`의 `[anthropic] fallbacks = "default"`로 켤 수 있고, 켜면 서버 안의 시도도 각각 `AICallLog` 한 행이 되며 `model`에 그 시도의 실제 모델이 남는다.

### 공개 계약: LLMClient (MVP 1-2)

인수 테스트의 기준이다. 실제 API는 호출하지 않는다. 어댑터는 `http_client`로 HTTP를 대체해 시험한다.

**값과 오류** (`app.ai.client`)

| 이름 | 계약 |
| --- | --- |
| `Message(role, content)` | `role`은 `"user"` 또는 `"assistant"` |
| `LLMResult` | `text`, `parsed`, `input_tokens`, `output_tokens`, `cost_usd`, `model`. `model`은 실제로 응답한 모델이다 |
| `ModelPrice(input, output)` | 100만 토큰당 USD. 비용은 `(입력 토큰 × input + 출력 토큰 × output) / 1,000,000` |
| `LLMError` | 재시도하지 않는 실패의 기반 클래스. `input_tokens`, `output_tokens`, `cost_usd`, `model` 속성을 가진다 |
| `LLMTransientError` | 네트워크 오류, 429, 5xx. `LLMError`의 하위 클래스. `retry_after` 속성은 응답 헤더의 유한한 양수 값 또는 `None` |
| `LLMSchemaError` | 응답이 `response_schema`를 통과하지 못함 |
| `LLMRefusalError` | 모델이 거절함 |
| `LLMTruncatedError` | `max_tokens`나 문맥 한도(`model_context_window_exceeded`)로 잘림 |
| `LLMConfigError` | 모델 설정이나 API 키 문제 |

**클라이언트**

| 이름 | 생성 | 동작 |
| --- | --- | --- |
| `app.ai.fake.FakeLLMClient` | `FakeLLMClient(responses=[…], input_tokens=, output_tokens=, cost_usd=, model=)` (`responses` 외 선택) | 항목을 순서대로 돌려준다. 문자열이나 `BaseModel`은 응답 텍스트, 예외는 그대로 던진다. 받은 호출은 `.calls`에 쌓인다 |
| `app.ai.anthropic_client.AnthropicClient` | 키워드 전용 `api_key`, `model`, `prices`(모델명 → `ModelPrice`), `timeout_sec`, `http_client` | `provider = "anthropic"`. 거절·잘림·스키마 실패를 위 오류로 바꾼다 |
| `app.ai.openai_client.OpenAIClient` | 키워드 전용 `api_key`, `model`, `price`, `timeout_sec`, `http_client` | `provider = "openai"`. 같은 `LLMResult`와 오류를 쓴다 |
| `app.ai.retry.RetryingLLMClient` | `RetryingLLMClient(inner, sleep=비동기 함수)` | 일시적 오류는 최초 1회 + 재시도 최대 3회 = 최대 4회 호출한다. 대기는 지수 백오프로 커지고, `retry_after`가 더 길면 그 값을 따르되 120초를 넘지 않는다. 스키마 실패는 최초 1회 + 재요청 1회 = 최대 2회 호출한다. 거절과 잘림은 다시 보내지 않는다 |
| `app.ai.logged.LoggedLLMClient` | `LoggedLLMClient(inner, write_session_factory, prompt_log_dir, *, run_id, step, agent_run_id=None)` | 시도 한 번마다 `AICallLog` 한 행을 남긴다. `LLMError`로 실패한 시도는 `error`와 사용량을, 그 밖의 예외와 취소는 `error`와 사용량 0을 남긴다(취소의 `error`는 `cancelled`). 프롬프트 원문은 `<prompt_log_dir>/<prompt_hash>.json`에 저장한다 |

`http_client`는 `httpx2.AsyncClient`다. `write_session_factory`는 `app.db.make_session_factory(app.db.make_engine(url), write=True)`로 만든다. `run_id`는 2장의 `PipelineRun.id`이고 `step`은 `app.models.enums.PipelineStep`이다.

**시도 기록** (`app.models.AICallLog`)

재시도까지 기록하려면 `RetryingLLMClient(LoggedLLMClient(…))`로 감싼다. 바깥 `generate` 호출 한 번에 대해 다음과 같이 남는다.

| 컬럼 | 계약 |
| --- | --- |
| `attempt` | 1부터 시작해 시도마다 1씩 늘어난다. 일시적 오류 재시도와 스키마 재요청이 같은 번호 체계를 쓴다. 다음 `generate` 호출은 다시 1부터 시작한다 |
| `model` | 그 시도에서 실제로 응답한 모델. 응답이 없는 시도는 요청한 모델. fallback을 켰으면 서버 안의 시도마다 그 모델이 남는다 |
| `error` | 성공한 시도는 null, 실패한 시도는 오류 내용. fallback으로 다음 모델로 넘어간 시도는 `fallback: 다음 모델로 전환` |
| `input_tokens`, `output_tokens`, `cost_usd` | 합계가 아니라 그 시도의 값. 응답이 없는 시도는 0 |

예: 일시적 오류 4번이면 `attempt` 1~4의 네 행이 모두 `error`와 함께 남는다. 스키마 실패 뒤 성공이면 `attempt` 1은 `error`와 사용량, 2는 `error` 없이 사용량이 남는다.

**모델 설정** (`app.ai.registry`)

- `load_model_config(path)`는 `[roles]`의 `역할 = "제공사/모델"`과 `[prices."모델"]`의 `input`, `output`을 읽어 `.roles[역할]`의 `.provider`, `.model`과 `.prices[모델]`을 돌려준다. 가격 항목의 출처, 확인 날짜, 캐시 가격은 기록용이며 비용 계산에 쓰지 않는다.
- 형식이나 타입이 틀린 역할, 가격이 없는 역할 모델, `input`이나 `output`이 없거나 0 이상의 숫자가 아닌 가격, 없는 파일은 `LLMConfigError`다.

### 실행 단계

1. **Context 조립** — Context Manager가 목표, 승인된 결정, 설계 요약을 묶는다.
2. **Draft (Claude)** — 출력 스키마 `DesignDraft`: 개요(목적, 최종 목표, 환경, 하드웨어, 기술), 단계 목록, 단계별 작업 초안(유형, 추정 시간, 선행 작업, 완료 조건), 가정, 미해결 질문.
3. **Review (GPT)** — 출력 스키마 `DesignReview`: 이슈 목록(심각도 high · medium · low, 위치, 설명, 제안), 전체 판정 `approve | revise`.
4. **Revise (Claude)** — high·medium 이슈를 반영한 새 `DesignDraft` + 각 이슈 처리 내역(반영 · 기각 + 이유).
5. **종료 판정** — 판정이 approve이거나 2라운드에 도달하면 종료. `DesignDoc`(status = draft)으로 저장하고 승인 요청 (Telegram은 요약·승인 방법 안내만, 승인은 CLI·API — D-019).
6. **사용자 승인** — 승인 시 Roadmap Engine 실행, 반려 시 피드백을 입력으로 Revise부터 다시 실행.

### 예산과 안전장치

| 항목 | 기본값 | 초과 시 |
| --- | --- | --- |
| 검토 라운드 | 최대 2 | 마지막 초안을 그대로 승인 요청 |
| 실행당 토큰 | 설정값 (예: 60k) | status = over\_budget, 지금까지 결과 저장 |
| 월간 비용 | 설정값 (USD) | 새 실행 거부 + Telegram 경고 |
| 단일 호출 타임아웃 | 120초 | 재시도 정책 적용 |

### 품질 측정

`AICallLog`와 `DesignDoc.review`를 이용해 다음 지표를 본다. 이 데이터가 쌓이면 역할 분담과 라운드 수를 근거를 가지고 조정한다.

- GPT 검토가 설계를 실제로 바꾼 비율 (반영된 이슈 수 / 전체 이슈 수)
- 사용자 첫 승인율, 반려 사유
- 프로젝트당 설계 비용

## 5. Context Management

AI 호출에는 대화 기록 전체가 아니라 DB에서 조립한 **맥락 묶음(Context Pack)** 하나만 넣는다. 맥락의 원천이 DB이므로 대화가 끊겨도 프로젝트는 같은 상태로 이어진다.

### Context Pack 구성

| 구성 요소 | 원천 | 크기 상한 | 내용 |
| --- | --- | --- | --- |
| 프로젝트 목표 | Project.goal | 원문 | 사용자가 처음 입력한 목표 |
| 설계 요약 | Project.summary | 약 1,500 토큰 | 확정된 설계의 핵심만 |
| 결정 기록 | Decision (accepted) | 최근 20건 | 제목 + 이유 한 줄 |
| 현재 상태 | Task, Phase 집계 | 약 500 토큰 | 활성 단계, 진행 중·막힌 작업, 진행률 |
| 작업별 맥락 | 해당 Task + 선행 작업 | 필요 시 | 작업 관련 호출일 때만 |

### 갱신 규칙

- **설계 승인 시** — Claude가 승인된 설계안으로 `Project.summary`를 새로 작성한다. 설계안의 가정·결정은 `Decision`(source = ai\_pipeline, status = accepted)으로 저장한다.
- **사용자 결정 시** — Telegram `/decide` 또는 API로 `Decision`을 추가한다. 기존 결정을 바꾸면 이전 것은 superseded로 표시하고 링크한다.
- **상태 스냅샷** — 저장하지 않고 호출 시점에 DB에서 계산한다. 따라서 항상 최신이다.
- AI는 `Decision`을 accepted로 직접 만들 수 없다. 파이프라인 외부에서 AI가 제안한 결정은 proposed로 저장되고 사용자 승인을 기다린다.

### Obsidian 반영

결정 기록은 `01_Projects/<slug>/Decisions.md`로 생성된다(읽기용 뷰). 사용자는 Obsidian에서 결정을 읽되, 수정은 Telegram이나 API로 한다.

## 6. Obsidian Integration

AOS는 Vault에 두 종류의 파일만 쓴다. DB에서 통째로 생성하는 **뷰 파일**과, 사용자 노트 안의 **AOS 블록**이다. 그 밖의 내용은 절대 수정하지 않는다.

### Vault 구조

```
AOS_VAULT/
├── 00_Inbox/                  # 사용자 메모, AOS는 읽기만
├── 01_Projects/
│   └── ros2-robot/
│       ├── Overview.md        # 뷰: 목표, 설계 요약, 진행률
│       ├── Roadmap.md         # 뷰: 단계와 작업, 상태 체크박스
│       ├── Decisions.md       # 뷰: 결정 기록
│       └── Tasks/
│           └── T-0012 ROS2 Publisher.md   # 작업 노트 (AOS 블록 + 사용자 영역)
├── 02_Knowledge/              # 개념 노트 (MVP 3에서 자동 생성)
├── 03_Learning/
├── 04_Resources/
└── 05_Logs/                   # 일일 로그 (뷰)
```

### 쓰기 규칙

| 파일 종류 | 소유자 | AOS 동작 | 사용자 편집 |
| --- | --- | --- | --- |
| 뷰 파일 (Overview, Roadmap, Decisions, Logs) | DB | 매번 전체 재생성 | 덮어써짐 (상단에 경고 문구) |
| 작업 노트 | 공동 | AOS 블록 안만 교체 | 블록 밖은 자유 |
| 개념·학습 노트 | 사용자 | 신규 생성만, 이후 AOS 블록만 | 자유 |
| Inbox | 사용자 | 읽기만 | 자유 |

AOS 블록 형식:

```markdown
<!-- AOS:BEGIN task=T-0012 -->
상태: ready · 우선순위 2 · 추정 60분
선행: [[T-0011 ROS2 설치]]
완료 조건: talker 노드 실행 후 listener에서 메시지 수신
<!-- AOS:END -->

## 내 메모
(여기부터는 사용자 영역)
```

### Frontmatter

모든 AOS 생성 파일은 frontmatter로 DB와 연결된다. 파일 이름이 바뀌어도 `aos_id`로 찾는다.

```yaml
---
aos_id: T-0012
aos_type: task
project: ros2-robot
status: ready
updated: 2026-11-05
---
```

### 동기화

- 방향은 **DB → Vault 단방향**이다. 작업 상태 변경은 Telegram 또는 API로만 한다.
- 쓰기는 임시 파일에 쓴 뒤 rename하는 원자적 방식으로, Obsidian이 반쯤 쓰인 파일을 읽지 않게 한다.
- AOS 블록을 찾지 못하면 노트를 수정하지 않고 경고 로그만 남긴다.
- Vault는 별도 Git 저장소로 관리하고, AOS가 쓰기 전 자동 커밋해 되돌릴 수 있게 한다.
- 외부 AI API로 보내는 노트 범위는 `01_Projects`, `02_Knowledge`로 제한한다. `00_Inbox`와 개인 폴더는 전송하지 않는다.

## 7. Scheduler

MVP 1의 스케줄러는 시간 블록을 배정하지 않는다. 대신 매일 "오늘 할 수 있는 작업" 목록을 계산해 알리고, 실제 소요 시간을 기록해 다음 단계의 일정 배정에 쓸 데이터를 모은다.

### 오늘의 작업 선정

1. 상태가 `ready`인 작업만 후보로 둔다 (선행 작업이 모두 done 또는 skipped).
2. 활성 프로젝트의 활성 단계 작업을 우선한다.
3. 정렬: 마감일 임박 → 우선순위 → 단계 순서 → 생성 순.
4. 하루 작업 가능 시간(설정값, 예: 180분)을 넘지 않을 때까지 `estimate_min`을 더해 자른다.
5. `in_progress` 작업은 시간 계산과 무관하게 맨 위에 항상 표시한다.

### 잡 목록

| 잡 | 주기 (KST) | 동작 |
| --- | --- | --- |
| morning\_brief | 매일 08:30 | 오늘의 작업 목록 Telegram 발송 |
| evening\_check | 매일 21:30 | 진행 중 작업 확인 요청, 미완료 작업 질문 |
| deadline\_alert | 매일 09:00 | 마감 2일 이내 작업 알림 |
| stale\_check | 매주 월 09:00 | 7일 이상 in\_progress인 작업 점검 요청 |
| vault\_sync | 상태 변경 시 + 매시 | 뷰 파일 재생성 |
| usage\_report | 매주 일 20:00 | AI 비용·토큰 주간 요약 |

### 구현 메모

- APScheduler `AsyncIOScheduler`를 FastAPI lifespan에서 시작한다. 잡 저장소는 같은 SQLite(`SQLAlchemyJobStore`)를 써서 재시작 후에도 유지한다.
- 시간대는 `Asia/Seoul`로 고정하고, 시각은 설정 파일에서 바꾼다.
- 서버 재시작이나 장애로 놓친 잡은 `misfire_grace_time`(예: 1시간) 안이면 실행하고, 그 이후면 건너뛴다. 아침 브리핑을 저녁에 받는 일을 막기 위해서다.
- 진행률 = 완료 작업의 estimate\_min 합 / 전체 estimate\_min 합. 작업 수 기준보다 실제 분량을 반영한다.

### 이후 단계 (MVP 2 이후)

- `actual_min / estimate_min` 비율로 유형별 보정 계수를 계산해 추정치를 조정한다.
- 시간 블록 배정과 재배치는 AI가 제안하고 사용자가 승인한다. 확정된 블록만 Google Calendar에 기록한다.

## 8. Telegram Integration

Telegram 봇은 MVP 1의 주 입력·알림 채널이다. 봇은 API의 얇은 클라이언트로만 동작하고, 비즈니스 로직은 서비스 계층에 둔다. 본인 chat\_id 외의 메시지는 모두 무시한다.

### 명령어

| 명령 | 예시 | 동작 |
| --- | --- | --- |
| /new | /new ROS2 자율주행 로봇 만들기 | 프로젝트 생성 + 설계 파이프라인 실행 |
| /projects | /projects | 프로젝트 목록과 진행률 |
| /today | /today | 오늘의 작업 목록 |
| /start\_task | /start\_task T-0012 | 작업 시작 |
| /done | /done T-0012 55 talker 확인 | 완료 (실제 분, 메모) |
| /block | /block T-0013 LiDAR 미도착 | 막힘 처리 + 사유 |
| /decide | /decide ros2-robot Humble 사용 | 결정 기록 추가 |
| /status | /status ros2-robot | 단계별 진행률, 막힌 작업 |
| /usage | /usage | 이번 달 AI 비용 |

### 인라인 버튼

- 설계안 알림: **\[자세히\]** — 승인·반려는 CLI·API로 한다 (D-019).
- 오늘의 작업: 작업별 **\[시작\] \[완료\]** 버튼. 완료를 누르면 실제 소요 시간을 묻는다.
- 상태 변경 결과는 메시지를 수정해 반영하고 새 메시지를 쌓지 않는다.

### 알림 메시지 예시

```
[오늘의 작업] 11월 6일 (목) · 예상 165분

▶ 진행 중
  T-0011 ROS2 설치 검증 (30분)

① T-0012 ROS2 Publisher 실습 · 60분 · P2
② T-0013 Subscriber 구현 · 45분 · P2
③ T-0020 Node 개념 정리 · 30분 · P3

ros2-robot 진행률 18%
```

### 구현 메모

- 라이브러리: `python-telegram-bot` v21 (asyncio). 서버에서도 **long polling**을 쓴다. 공인 주소와 HTTPS가 필요 없고, 서버에 열어야 할 인바운드 포트가 없기 때문이다.
- 봇 토큰과 허용 chat\_id는 `.env`에만 둔다.
- 장문(설계안 전문)은 Telegram에 보내지 않고 요약 + Obsidian 파일 경로만 보낸다.
- 작업 ID는 짧은 표시용 코드(`T-0012`)를 쓴다. UUID는 내부용이다.

## 9. Directory Structure

코드는 계층별로 나눈다: `api`(입출력) → `services`(비즈니스 로직) → `models`(DB). AI, Obsidian, Telegram은 각각 독립 패키지이며 서비스 계층을 통해서만 DB에 접근한다.

```
aos/
├── app/
│   ├── main.py                 # FastAPI 앱, lifespan(스케줄러·봇 시작)
│   ├── config.py               # pydantic-settings, .env 로드
│   ├── db.py                   # 엔진, 세션
│   ├── models/                 # SQLAlchemy 모델
│   │   ├── project.py          # Project, Phase
│   │   ├── task.py             # Task, TaskDependency, TaskLog
│   │   ├── decision.py         # Decision, DesignDoc
│   │   ├── ai_log.py           # PipelineRun, AICallLog
│   │   └── agent.py            # Agent, AgentRun
│   ├── schemas/                # Pydantic 요청·응답 + AI 출력 스키마
│   │   ├── api.py
│   │   └── design.py           # DesignDraft, DesignReview
│   ├── api/v1/                 # 라우터
│   │   ├── projects.py
│   │   ├── designs.py
│   │   ├── tasks.py
│   │   └── system.py
│   ├── services/               # 비즈니스 로직 (유일한 쓰기 경로)
│   │   ├── project_service.py
│   │   ├── task_service.py     # 상태 전이, 의존성, 순환 검사
│   │   ├── roadmap_engine.py   # 승인된 설계 → Phase·Task
│   │   ├── context_manager.py  # Context Pack 조립·요약 갱신
│   │   ├── ai_log_service.py   # AICallLog 기록
│   │   └── today.py            # 오늘의 작업 선정
│   ├── ai/
│   │   ├── client.py           # LLMClient Protocol, LLMResult
│   │   ├── anthropic_client.py
│   │   ├── openai_client.py
│   │   ├── registry.py         # 역할 → 모델 매핑
│   │   ├── retry.py            # 재시도 (지수 백오프, 스키마 재요청)
│   │   ├── logged.py           # 호출마다 AICallLog 기록
│   │   ├── prompt_log.py       # 프롬프트 원문 파일 저장
│   │   ├── fake.py             # 테스트용 FakeLLMClient
│   │   ├── pipeline.py         # Draft → Review → Revise
│   │   ├── budget.py
│   │   └── prompts/            # 프롬프트 템플릿 (.md)
│   ├── obsidian/
│   │   ├── writer.py           # 원자적 쓰기, AOS 블록 교체
│   │   ├── templates/          # Jinja2 뷰 템플릿
│   │   └── sync.py
│   ├── scheduler/
│   │   └── jobs.py
│   └── telegram/
│       ├── bot.py
│       ├── handlers.py
│       └── formatters.py
├── config/
│   └── models.toml             # 역할 → 모델 매핑과 가격
├── migrations/                 # Alembic
├── tests/
│   ├── unit/                   # 상태 전이, 의존성, 선정 로직
│   ├── ai/                     # 가짜 LLMClient로 파이프라인 테스트
│   └── fixtures/
├── data/                       # SQLite 파일, 프롬프트 로그 (gitignore)
├── docker/
│   └── Dockerfile
├── docker-compose.yml          # aos 서비스, Vault·data 볼륨 마운트
├── .env.example
├── pyproject.toml              # uv 또는 poetry
└── README.md
```

- 테스트에서는 `FakeLLMClient`가 고정 JSON을 돌려준다. API 비용 없이 파이프라인 전체를 검증할 수 있다.
- Vault 경로는 `.env`의 `VAULT_PATH`로 지정하고 Docker에서는 볼륨으로 마운트한다.

## 10. Development Roadmap

MVP 1은 6단계로 구현하며, 각 단계는 아래 완료 조건을 모두 통과해야 다음 단계로 넘어간다. 1-2와 1-5는 서로 의존하지 않으므로 병행할 수 있다.

### MVP 1-0 프로젝트 기반

- [ ] Git 저장소, `pyproject.toml`, Dockerfile, docker-compose 구성
- [ ] `.env.example`, config 로드, `/health` 응답
- [ ] pytest, ruff 실행 환경

### MVP 1-1 데이터 모델

- [ ] 11개 테이블 모델(`Agent`, `AgentRun` 포함) + 첫 Alembic 마이그레이션
- [ ] `task_service`: 상태 전이 규칙, 의존성 추가 시 순환 검사, 선행 완료 시 ready 자동 전환
- [ ] 단위 테스트: 순환 거부, 선행 미완료 작업 start 시 409

### MVP 1-2 LLMClient

- [ ] Anthropic, OpenAI 어댑터가 같은 `LLMResult`를 반환
- [ ] 스키마 강제 출력(JSON) 파싱, 재시도, 비용 계산
- [ ] 모든 호출이 `AICallLog`에 기록됨
- [ ] `FakeLLMClient`로 테스트 가능

### MVP 1-3 AI Pipeline

- [ ] Draft → Review → Revise, 최대 2라운드, 예산 초과 시 중단
- [ ] 결과가 `DesignDoc`(version 증가)으로 저장
- [ ] 실제 목표 3개(예: ROS2 자율주행 로봇)로 실행해 설계안 품질과 비용 확인

### MVP 1-4 Roadmap Engine

- [ ] 승인된 설계 → Phase, Task, TaskDependency 생성 (하나의 트랜잭션)
- [ ] 설계안의 선행 작업 참조가 잘못되면 생성 거부 + 오류 목록
- [ ] 승인 시 Context Manager가 설계 요약과 Decision 저장

### MVP 1-5 Obsidian 연동

- [ ] Overview, Roadmap, Decisions 뷰 생성 (템플릿)
- [ ] 작업 노트 생성, AOS 블록만 교체하고 사용자 영역 보존 (테스트로 검증)
- [ ] 원자적 쓰기, 쓰기 전 Vault 자동 커밋

### MVP 1-6 Telegram 연동

- [ ] 명령어 9개와 인라인 버튼 (시작·완료), 설계안 알림은 \[자세히\]만 — 승인·반려는 CLI·API (D-019)
- [ ] morning\_brief, evening\_check, deadline\_alert 잡 동작
- [ ] 허용된 chat\_id 외 메시지 무시

### MVP 1 완료 판정

- [ ] Telegram `/new`로 목표 입력부터 승인, 로드맵 생성, Obsidian 파일 생성까지 사람 개입은 승인 한 번 (CLI·API)
- [ ] 다음 날 아침 오늘의 작업이 도착하고, `/done`이 Roadmap.md에 반영됨
- [ ] ROS2 프로젝트를 2주간 실제로 사용하며 문제점을 기록

### 이후 단계

| 단계 | 핵심 기능 |
| --- | --- |
| MVP 2 | 작업 유형별 Verification, 소요 시간 보정, 결정 제안 흐름 |
| MVP 3 | 개념 노트 자동 생성, 위키링크 기반 선수 개념 추천, 학습 퀴즈 |
| MVP 4 | 시간 블록 배정·재배치 제안, Google Calendar 연동 |
| MVP 5 | 웹 대시보드, 상황별 모델 선택 |

## 11. Agent Architecture (확장 계획)

AOS의 최종 형태는 "사람 1명 + AI 전문 조직"이다. 다만 총괄은 LLM이 아닌 **코드로 만든 워크플로 엔진**이 맡고, 에이전트는 v1.0 데이터 계층 위에 단계적으로 추가한다. MVP 1부터 `Agent` 추상화를 쓰므로 이후 확장 시 구조 변경이 없다.

### 에이전트의 정의

에이전트 = 역할 + 시스템 프롬프트 + 허용 도구 + 모델 매핑 + 메모리 범위. 모델은 교체 가능한 부품이며, 여러 에이전트가 같은 모델 API를 공유할 수 있다.

```python
@dataclass
class AgentSpec:
    key: str                 # "planner"
    prompt_path: str         # prompts/planner.md
    model_ref: str           # config의 역할 매핑 키
    reviewer_ref: str | None # 교차 검토가 효과가 확인된 경우만
    tools: list[str]         # 허용 도구 화이트리스트
    memory_scope: Literal["project", "task"]

class Agent(Protocol):
    async def run(self, assignment: Assignment) -> Submission: ...
```

### Master = 워크플로 엔진

업무 할당, 우선순위, 의존성, 상태 전이는 규칙이므로 코드(상태 머신)가 처리한다. LLM은 판단이 필요한 지점에서만 호출한다.

| 기능 | 처리 주체 | 이유 |
| --- | --- | --- |
| 다음 작업 선택, 의존성 확인 | 코드 (Task Service) | 결정적이고 추적 가능해야 함 |
| 에이전트 배정 | 코드 (작업 유형 → 에이전트 매핑표) | 같은 상황에 같은 결과 |
| 예산·라운드 제한 | 코드 (budget.py) | 무한 루프 방지 |
| 사용자 승인 요청 | 코드 (CLI·API. Telegram은 알림, 공통 approval 서비스 생기면 그 버튼 — D-019) | 승인 지점이 고정되어야 함 |
| 설계 범위 판단, 조사 필요 여부 | LLM (planner 내부 판단) | 실제 판단이 필요한 부분 |
| 진행 보고 요약 | LLM | 문장 생성 |

### 공통 규칙: 할당 → 제출 → 검증 → 반영

1. 워크플로 엔진이 `AgentRun`(queued)을 만들고 작업 명세와 Context Pack을 할당한다.
2. 에이전트는 허용된 도구만 써서 산출물을 **제출**한다(status = submitted). DB나 Vault를 직접 수정하지 않는다.
3. 검증 단계가 산출물을 판정한다: 테스트·명령 결과가 우선이고, Review 에이전트는 그 결과를 해석하고 요구사항과 대조한다.
4. 중요 변경(설계, 코드 병합)은 사용자 승인 후, 서비스 계층이 **반영**한다(status = accepted).

### 데이터 계층 매핑

| 제안된 계층 | AOS 구현 |
| --- | --- |
| Shared Memory | Context Pack (설계 요약 + 승인된 결정 + 현재 상태) |
| Agent Memory | AgentRun 이력 조회 (memory\_scope로 범위 제한) |
| Task Queue | Task + AgentRun(queued) |
| Artifact Storage | Vault, `data/artifacts/`, Git 브랜치 |
| Decision Log | Decision |
| Event Log | AICallLog + TaskLog + AgentRun |

### 에이전트 도입 순서

| 단계 | 에이전트 | 구현 방식 | 기본 모델 |
| --- | --- | --- | --- |
| MVP 1 | planner | v1.0 Draft·Revise를 에이전트로 표현 (Planning + Architect 통합) | Claude |
| MVP 1 | reviewer | v1.0 Review 단계 | GPT |
| MVP 2 | executor | 외부 코딩 에이전트(Claude Code, Codex 등)를 Docker 샌드박스와 작업 브랜치에서 실행, diff 제출 → 사용자 승인 후 병합 | 도구 의존 |
| MVP 2 | reviewer 확장 | 테스트 실행 결과 + 요구사항 대조 | GPT |
| MVP 3 | knowledge | 작업 완료 시 개념 노트, 위키링크 | Claude |
| MVP 3 | educator | executor = human\_learning 작업의 선수 개념, 실습, 퀴즈 | Claude |
| MVP 4 | researcher | 웹 검색 도구를 가진 조사 에이전트 | 측정 후 결정 |

Planning과 Architect는 책임이 실제로 갈라질 때(예: 설계 규모가 커져 별도 검토가 필요할 때) 분리한다.

### 모델 배치 원칙

- 기본은 에이전트당 **단일 모델**이다. 교차 검토는 설계 확정과 코드 병합에만 적용한다.
- 주·검토 모델 배정은 `AICallLog`의 측정값(검토가 결과를 바꾼 비율, 사용자 승인율, 비용)으로 정한다. 근거 없는 고정 배치는 하지 않는다.
- 모델명은 설정 파일에만 두고, 에이전트는 `model_ref`로만 참조한다.

### 사람의 역할과 학습 목표

사람은 목표 설정, 설계 승인, 예산 승인, 병합·최종 승인을 맡는다. 동시에 AOS의 원래 목표인 학습을 지키기 위해 작업마다 `executor`를 지정한다.

| executor | 수행 | AI 역할 |
| --- | --- | --- |
| ai | 에이전트 | 수행 + 검증, 사람은 승인 |
| human\_learning | 사람 | educator가 교육·과제, reviewer가 결과 검토 |
| human | 사람 | 일정·알림만 (하드웨어 조립 등) |

Roadmap Engine은 작업 생성 시 executor 초안을 제안하고, 사용자가 설계 승인 단계에서 확정한다.

### 보안과 권한

- executor 에이전트는 Docker 샌드박스 안에서만 명령을 실행하고, 네트워크와 마운트 경로를 제한한다.
- 쓰기 대상은 작업 브랜치뿐이며 main 병합은 사용자 승인 후 서비스 계층이 수행한다.
- 에이전트별 도구 화이트리스트를 벗어난 호출은 거부하고 Event Log에 남긴다.

### MVP 1에 추가되는 작업

- [ ] `Agent`, `AgentRun` 모델과 마이그레이션
- [ ] `AgentSpec` 레지스트리, planner·reviewer 프롬프트 파일 분리
- [ ] AI Pipeline의 Draft·Review·Revise를 AgentRun 단위로 기록
- [ ] Task에 `executor` 필드, 설계 승인 메시지에서 executor 확인

## 12. Self-Improvement Architecture

AOS의 자기개선은 모델의 지능을 바꾸는 것이 아니라, **경험을 구조화해 재사용하고 작업 방식을 측정 기반으로 고치는 것**이다. 기술 목표는 하나다: 이전에 해결하지 못한 엔지니어링 문제를 다음에는 해결하게 만드는 것. 개선은 반드시 벤치마크로 측정하고 재현할 수 있어야 한다.

### 추가 모듈

| 모듈 | 역할 | 기반 (기존 구조) | 도입 |
| --- | --- | --- | --- |
| Engineering Memory | 시도·실패·교훈의 축적과 검색 | Decision, TaskLog, AgentRun, Vault | MVP 2 |
| Performance Evaluator | 실제 결과 기반 지표 측정 | AICallLog, AgentRun.verdict, actual\_min | MVP 2 |
| Meta-Agent | 에이전트 설정 개선안 제안·검증 | AgentSpec, agent\_version, 프롬프트 Git | MVP 4 |
| Experiment Engine | 시뮬레이션·실기 실험 실행과 데이터 수집 | executor 샌드박스, 검증 규칙 | MVP 4 이후 |

### Engineering Memory

"무엇을 결정했다"(Decision)에 더해 "무엇을 시도했고, 왜 실패했고, 무엇을 바꿔 해결했다"를 저장한다.

**Attempt** — 하나의 시도

| 컬럼 | 타입 | 설명 |
| --- | --- | --- |
| task\_id / project\_id | FK | 대상 작업 |
| hypothesis | text | 이 시도가 확인하려는 것 |
| change | JSON | 바꾼 것 (예: `{"gate_resistor": "10Ω→4.7Ω", "dead_time": "200ns→350ns"}`) |
| environment | enum | simulation · bench · robot |
| metrics | JSON | 측정값 (스위칭 손실, 온도, 성공률 등) + 단위 |
| outcome | enum | success · partial · failure |
| failure\_category / cause | enum / text | 실패 분류와 원인 분석 |
| parent\_attempt\_id | FK → Attempt | 이전 시도에서 이어진 경우 |
| evidence\_ref | str | 로그, 그래프, ROS2 bag 경로 |

**Lesson** — 여러 시도에서 얻은 재사용 가능한 교훈

| 컬럼 | 타입 | 설명 |
| --- | --- | --- |
| title | str | 예: H-Bridge 발열 시 게이트 저항과 Dead Time부터 점검 |
| domain\_tags | JSON | power-electronics, ros2, slam 등 |
| applies\_when | text | 적용 조건 |
| evidence | 관계 | 근거 Attempt 목록 (LessonAttempt 조인 테이블) |
| status | enum | proposed · accepted · deprecated |
| use\_count / success\_after\_use | int | 적용 횟수, 적용 후 성공 횟수 |

운영 규칙:

- Attempt는 작업 실행 중 자동 기록한다. Lesson은 knowledge 에이전트가 제안하고 **사용자 승인 후 accepted**가 된다.
- Context Pack에 "관련 교훈" 항목을 추가한다. 작업의 도메인 태그와 설명으로 accepted Lesson을 최대 5개 검색해 넣는다.
- 검색은 SQLite FTS5로 시작하고, Lesson이 수백 건을 넘으면 임베딩 검색(sqlite-vec 등)을 추가한다.
- Lesson마다 Vault `02_Knowledge/Lessons/`에 노트를 생성해 사람도 읽을 수 있게 한다.
- 적용 후 성공률이 낮은 Lesson은 deprecated 후보로 표시한다.

### Performance Evaluator

AI의 자기평가는 지표에 쓰지 않는다. 테스트·측정·사용자 판정만 쓴다.

| 대상 | 지표 | 데이터 원천 |
| --- | --- | --- |
| 설계 (planner) | 첫 승인율, 승인 후 뒤집힌 결정 수 | DesignDoc, Decision.superseded |
| 검토 (reviewer) | 검토로 바뀐 이슈 비율, 이후 발견된 놓친 오류 | DesignDoc.review, TaskLog |
| 개발 (executor) | 테스트 첫 통과율, 재작업 횟수, 병합 거부율 | AgentRun.verdict |
| 학습 (educator) | 퀴즈 정답률, human\_learning 작업 완료 시간 | TaskLog, 퀴즈 기록 |
| 공통 | 작업당 비용, 소요 시간, 추정 대비 실제 | AICallLog, Task.actual\_min |
| 시스템 | 벤치마크 통과율 | BenchmarkResult |

**Benchmark** — 실제 프로젝트는 매번 조건이 달라 비교가 어렵다. 그래서 고정된 작업 세트를 둔다.

- `BenchmarkTask`: 입력(목표, 맥락), 정답 판정 방법(테스트, 기준값, 체크리스트), 출처(과거에 실패한 작업 포함)
- `BenchmarkResult`: agent\_version별 실행 결과, 점수, 비용
- 과거에 실패한 작업을 벤치마크에 넣고, 시스템이 바뀔 때마다 다시 풀린다. **이 통과율의 상승이 자기개선의 측정값이다.**

### Meta-Agent

Meta-Agent는 로봇이 아니라 AI 조직 자체를 개선 대상으로 삼는다. 운영 시스템을 직접 바꾸지 않고, 코드 변경과 같은 제안 → 검증 → 승인 흐름을 따른다.

1. Performance Evaluator의 지표에서 약점을 찾는다 (예: reviewer가 전원 회로 설계 오류를 자주 놓침).
2. 개선안을 만든다: 프롬프트 수정, 모델 교체, 검증 절차 추가, 업무 분배 변경. 각 개선안은 새 `agent_version`이 된다.
3. 개발 환경에서 벤치마크와 과거 작업 재실행(replay)으로 기존 버전과 비교한다.
4. 개선 근거(점수, 비용 변화, 표본 수)와 함께 Telegram으로 승인을 요청한다.
5. 승인 시 운영 설정에 반영하고, 일정 기간 지표를 추적해 악화되면 이전 버전으로 되돌린다.

제약:

- 개인 사용 데이터는 표본이 작다. 표본 수가 기준(설정값) 미만이면 결론이 아니라 "관찰"로만 보고한다.
- Meta-Agent는 자기 자신의 설정, 예산 한도, 권한 규칙을 바꿀 수 없다.
- 자동 반영은 하지 않는다. 충분한 이력이 쌓인 뒤 저위험 변경(예: 프롬프트 문구)에 한해 재검토한다.

### Experiment Engine

도메인별 실험 도구를 executor 샌드박스의 도구로 연결하고, 결과를 Attempt로 기록한다.

| 도메인 | 도구 예시 | 수집 데이터 |
| --- | --- | --- |
| 회로 | ngspice 등 SPICE 시뮬레이터 | 파형, 손실, 온도 추정 |
| 로봇 소프트웨어 | ROS2 + Gazebo 시뮬레이션 | 경로 오차, 충돌, 성공률 |
| 실기 | ROS2 bag, 센서 로그 | 실제 성능 지표 |
| 파라미터 탐색 | 스크립트 기반 그리드·베이지안 탐색 | 조합별 지표 |

- 실기 테스트는 느리고 사람이 개입해야 하므로 전체 반복 속도의 병목이다. **시뮬레이션에서 최대한 걸러낸 후보만 실기로 보낸다.**
- 실기 테스트는 항상 executor = human 작업으로 생성하고, 안전 조건(전원 차단, 작업 범위)을 완료 조건에 포함한다.
- 시뮬레이션 결과와 실기 결과의 차이도 Attempt로 기록해 시뮬레이션 신뢰도를 추적한다.

### 발전 단계와 현실성

| 세대 | 능력 | 구현 기반 | 전망 |
| --- | --- | --- | --- |
| 1 | 지시에 따른 개발 | v1.0 | 가능 |
| 2 | 스스로 분해·계획 | AI Pipeline, Roadmap Engine | 가능 |
| 3 | 여러 에이전트 협업 | 11장 | 가능 |
| 4 | 실패 분석·경험 재사용 | Engineering Memory | 가능, 투자 가치가 가장 큼 |
| 5 | 협업 방식 자체 개선 | Meta-Agent + Benchmark | 사람 승인 전제로 가능 |
| 6 | 새 설계·최적화 기법 탐색 | Experiment Engine | 정해진 탐색 공간 안에서 부분적으로 가능 |
| 7 | 복잡한 로봇의 자율 연구개발 | 전체 | 불확실, 하드웨어 실험과 안전 때문에 사람 개입 지속 가능성 큼 |

모델 파인튜닝은 제공사와 모델별 지원 여부가 달라 현재 설계에 포함하지 않는다. 대신 AICallLog, Attempt, BenchmarkResult를 깨끗하게 남겨 나중에 학습 데이터로 쓸 수 있게 한다.

### MVP 1에 미리 넣는 것

- [ ] `AgentRun.agent_version` 기록 (프롬프트 해시 + 모델명 + 도구 목록)
- [ ] `TaskLog.failure_category`, `failure_detail` 구조화 필드와 Telegram `/block` 입력 연결
- [ ] 프롬프트 파일 Git 관리, 커밋 해시를 agent\_version에 포함
- [ ] 실패하거나 반려된 설계를 나중에 벤치마크로 쓸 수 있도록 입력 Context Pack 보존

## 13. Deployment & Operations

AOS는 Ubuntu 전용 서버에서 24시간 운영하며, 개발도 처음부터 같은 서버에서 한다. 같은 장비 안에서 **개발과 운영을 디렉터리, 계정, 데이터 단위로 분리**하는 것이 이 장의 핵심이다.

### 작업 분담

| 위치 | 하는 일 |
| --- | --- |
| claude.ai (이 문서) | 설계, 아키텍처 결정, 검토 |
| 서버의 Claude Code (SSH + tmux) | 코드 작성, 테스트, 실행, 커밋 |
| 사용자 PC·폰 | Obsidian으로 Vault 열람, Telegram으로 조작 |

이 설계 문서는 저장소의 `docs/design.md`로 내보내 Claude Code가 작업 기준으로 읽게 한다. 설계가 바뀌면 이 문서를 먼저 고치고 다시 내보낸다.

### 서버 구성

| 구분 | 개발 | 운영 |
| --- | --- | --- |
| 경로 | `~/aos-dev` | `/opt/aos` |
| 계정 | `dev` (sudo 없음, Claude Code 실행) | `aos` (서비스 전용, 로그인 불가) |
| compose 프로젝트 | `aos-dev` | `aos` |
| DB | `~/aos-dev/data/aos.db` | `/srv/aos/data/aos.db` |
| Vault | 테스트용 `~/aos-dev/vault-test` | `/srv/aos/vault` |
| `.env` | 개발용 API 키, 테스트 봇 | 운영 키, 운영 봇 (`aos`만 읽기 가능, 권한 600) |
| Telegram 봇 | 테스트 봇 | 운영 봇 |

- 개발 계정은 운영 경로(`/opt/aos`, `/srv/aos`)를 읽거나 쓸 수 없다. 코딩 에이전트가 실행 중인 시스템을 건드리지 못하게 하기 위해서다.
- 개발과 운영은 서로 다른 Telegram 봇을 써서 테스트 알림이 운영 대화에 섞이지 않게 한다.
- 이 권한 분리는 이후 executor 에이전트(11장)의 보안 기반이 된다.

### 배포 흐름

1. 개발 환경에서 기능 완성, 테스트 통과, `main`에 병합.
2. 버전 태그 생성 (예: `v0.1.0`).
3. 운영 경로에서 태그 체크아웃 → `alembic upgrade head` → `docker compose up -d --build`.
4. `/health` 확인 후 Telegram으로 배포 완료 알림.
5. 문제 시 이전 태그로 되돌리고, 마이그레이션 전 백업한 DB로 복원.

배포 과정은 `scripts/deploy.sh`로 고정해 사람이든 에이전트든 같은 절차를 따르게 한다. 운영 배포는 항상 사용자가 실행한다.

### 접속 보안

- SSH는 키 인증만 허용하고 비밀번호 로그인과 root 로그인을 끈다.
- `ufw`로 인바운드를 기본 차단한다. Telegram은 long polling이므로 열어야 할 인바운드 포트가 없다.
- 외부에서 SSH가 필요하면 22번 포트를 공개하지 않고 Tailscale 같은 VPN을 쓴다.
- 무인 보안 업데이트(`unattended-upgrades`)를 켠다.
- 웹 대시보드(MVP 5)도 VPN 안에서만 접근하게 한다.

### Obsidian Vault 동기화

Vault 원본은 서버의 `/srv/aos/vault`에 두고 PC와 폰으로 동기화한다. 방식은 하나를 골라야 한다.

| 방식 | 장점 | 주의점 |
| --- | --- | --- |
| Git (Obsidian Git 플러그인) | 이미 Vault를 Git으로 관리, 변경 이력 | 동기화 주기만큼 지연, 폰 설정이 번거로움 |
| Syncthing | 거의 실시간, 무료, 서버↔PC↔폰 직접 | Git 이력과 별개로 관리 |
| Obsidian Sync | 설정이 가장 쉬움 | 유료, 서버 측 클라이언트 구성 필요 |

어느 방식이든 6장의 **DB → Vault 단방향, AOS 블록만 교체** 규칙이 충돌을 막는다. 사용자가 PC에서 수정한 뷰 파일은 다음 생성 때 덮어써지므로, 메모는 작업 노트의 사용자 영역에 쓴다.

**결정: Git + Syncthing 조합** (사용자 기기: PC + 안드로이드)

| 역할 | 도구 | 동작 |
| --- | --- | --- |
| 이력·백업 | Git (서버 내부) | AOS가 Vault에 쓰기 전 자동 커밋, 매일 원격 저장소로 푸시 |
| 기기 전달 | Syncthing | 서버 ↔ PC ↔ 안드로이드 폰 거의 실시간 동기화 |

- Syncthing은 서버에서 `aos` 계정이 아닌 별도 `sync` 계정으로 실행하고, Vault 폴더에만 읽기·쓰기 권한을 준다.
- `.stignore`에 `.git`, `.obsidian/workspace*.json`을 넣어 Git 내부 파일과 기기별 창 배치 파일은 동기화하지 않는다.
- Syncthing 연결은 Tailscale 안에서만 하도록 기기 주소를 VPN 주소로 고정하고, 공개 릴레이와 전역 탐색은 끈다.
- 동기화 충돌이 생기면 Syncthing이 `.sync-conflict` 파일을 남긴다. AOS는 이 파일을 감지해 Telegram으로 알리고, 원본은 건드리지 않는다.
- 사용자가 PC·폰에서 작업 노트의 사용자 영역을 수정하면 서버로 돌아와 다음 Git 커밋에 포함된다.

### 백업

| 대상 | 주기 | 방법 | 보관 |
| --- | --- | --- | --- |
| SQLite DB | 매일 03:00 + 배포 직전 | `sqlite3 .backup`으로 일관된 사본 | 서버 30일 + 외부 저장소 |
| Vault | AOS 쓰기 전 자동 커밋 | Git 원격 저장소로 푸시 | 원격 전체 이력 |
| `.env`, 설정 | 변경 시 | 암호화해 별도 보관 | 수동 |
| 프롬프트 로그 (`data/`) | 매주 | 압축 후 외부 저장소 | 90일 |

백업은 복원 테스트를 해야 의미가 있다. 매월 한 번 개발 환경에 복원해 동작을 확인한다.

### 상태 감시

- 운영 컨테이너는 `restart: unless-stopped`로 재부팅·장애 후 자동 시작한다.
- 스케줄러가 5분마다 `/health`, 디스크 사용량, 마지막 백업 시각을 확인하고 이상하면 Telegram으로 알린다.
- 스케줄러 자체가 멈추는 경우를 위해 서버의 systemd 타이머가 컨테이너 상태를 별도로 점검한다.
- 로그는 Docker 로그 로테이션(크기 제한)을 설정해 디스크가 차지 않게 한다.

### 같은 서버의 다른 서비스

다른 서비스(예: 개인 금융관리 앱)를 함께 운영할 경우 compose 프로젝트, 서비스 계정, 데이터 경로(`/srv/<서비스명>`), 포트를 분리한다. AI API 키도 서비스별로 따로 발급해 비용을 구분한다.

### 서버 준비 체크리스트

- [ ] `dev`, `aos` 계정 생성과 경로 권한 설정
- [ ] SSH 키 인증, 비밀번호·root 로그인 차단, `ufw`, Tailscale
- [ ] Docker, docker compose, Git, tmux 설치
- [ ] Claude Code 설치 (`dev` 계정)
- [ ] 개발·운영 Telegram 봇 각각 생성
- [ ] Vault 경로 생성, Syncthing 설치(서버·PC·안드로이드)와 \`.stignore\` 설정, Vault Git 원격 저장소 연결
- [ ] 백업 스크립트와 외부 저장소 연결, 복원 테스트 1회
- [ ] 저장소에 `docs/design.md` 추가
