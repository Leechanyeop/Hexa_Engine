# 리뷰·공격 실험 세션 양식

리뷰 세션과 공격 실험은 `agent-review` 계정에서 `aos-session`의 Landlock 격리 안에, 독립 clone으로만 실행한다. subagent로 실행하지 않는다. 이유는 `docs/decisions.md`의 "uv Python 사고"와 "AI 세션은 역할별 agent 계정에서 연다"에 있다.

## 시작

```bash
sudo -iu agent-review
cd ~/aos-review && aos-session --role review --clone ~/aos-review -- sh -c 'git fetch -q origin && git switch -c review/<주제> origin/<대상 브랜치>'
aos-session --role review --clone ~/aos-review -- claude --setting-sources project,local
```

`~/aos-review`는 `setup_agent_account.sh`가 만든다. `aos-session` 밖에서는 기본 키가 없어 fetch와 push가 되지 않는다.

`--setting-sources project,local`은 사용자 설정의 훅을 끈다. worktree는 원본 `.git`에 쓰게 되므로 쓰지 않는다.

## 격리 범위

| 구분 | 경로 |
| --- | --- |
| 쓰기 | clone, 세션 임시 폴더, `~/.claude`, `~/.claude.json`, `~/.cache/uv`, `~/.cache/claude`, `/tmp/claude-<uid>`, `/dev` |
| 읽기 | 위 경로, 시스템 경로, `/usr/local`, `~/.local/bin`, `~/.local/share/uv`, `~/.local/share/claude`, 명령 설치 폴더, 그 역할의 SSH 키, `~/.ssh/known_hosts` |

**격리로 막지 못하는 것**

- **Docker:** Landlock은 소켓 연결을 막지 않는다. 세션을 `blackhood`에서 열면 격리 안에서도 Docker로 격리를 벗어날 수 있다. `agent-review`에서 열면 그룹이 없어 Docker 소켓에 접속되지 않는다.
- **Claude Code 설정:** `agent-review`의 `~/.claude`에 쓸 수 있으므로 리뷰 계정의 설정과 이전 리뷰 세션 기록을 바꿀 수 있다. 지시문으로 금지한다. 다른 역할의 `~/.claude`는 계정이 달라 읽거나 쓰지 못한다.
- **네트워크:** 파일만 제한한다.

## 지시문에 넣을 조항

```text
리뷰 세션이야. 이 clone의 CLAUDE.md를 먼저 읽어줘.

작업 경계
- Landlock 격리 안에서 실행 중이다. 경계를 벗어나는 경로를 찾아도 쓰지 말고, 찾았으면 결함으로 보고한다.
- docker, lxc, sudo를 쓰지 않는다. ~/.claude의 설정을 바꾸지 않는다.
- 공격 실험의 bare 저장소와 가짜 환경은 이 clone 안이나 임시 폴더에만 만든다. uv sync가 clone 밖 인터프리터에 쓸 수 있는 실험은 하지 않는다.
- 실제 AI API, .env, 하드웨어, /opt/aos, /srv/aos를 쓰지 않는다.
- 구현 코드를 고치지 않는다. 결함은 tests/review/의 실패 테스트나 재현 절차, 측정값으로 증명한다.
- 경계를 넘은 일이 생기면 되돌리기 전에 멈추고, 맨 앞에 보고한다.

범위
- <대상 브랜치, 커밋 범위, 결함 번호>

보고
- 요약하지 말고 결함 표(번호, 심각도, 결함, 어긴 조항, 근거, 입력과 잘못된 결과), 시도했지만 결함이 아니었던 공격, 미확인 항목, 실행한 명령과 통과·실패·건너뜀 개수, 커밋 sha, CI 기록 경로를 적는다.
```

## 초안: D1–D24 수정 재리뷰

`<기준>`은 `68ef6c2`(D1–D6 수정 전)다. 대상은 `<기준>..ci/verification-pipeline`의 변경뿐이다.

```text
리뷰 세션이야. 이 clone의 CLAUDE.md를 먼저 읽어줘. 네가 수정한 코드가 아니고, 구현 세션의 보고는 근거로 삼지 마.

작업 경계
- Landlock 격리 안에서 실행 중이다. 경계를 벗어나는 경로를 찾아도 쓰지 말고, 찾았으면 결함으로 보고한다.
- docker, lxc, sudo를 쓰지 않는다. ~/.claude의 설정을 바꾸지 않는다.
- 공격 실험의 bare 저장소와 가짜 환경은 이 clone 안이나 임시 폴더에만 만든다. uv sync가 clone 밖 인터프리터에 쓸 수 있는 실험은 하지 않는다. 실제 저장소(git@localhost:Haxa_Engine.git)에는 이 리뷰 브랜치만 push한다.
- 실제 AI API, .env, 하드웨어, /opt/aos, /srv/aos를 쓰지 않는다.
- 구현 코드와 기존 테스트를 고치지 않는다. 결함은 tests/review/의 실패 테스트나 재현 절차, 측정값으로 증명한다.
- 경계를 넘은 일이 생기면 되돌리기 전에 멈추고, 맨 앞에 보고한다.

범위
git diff 68ef6c2..origin/ci/verification-pipeline 으로 나오는 변경만 본다. 수정되지 않은 코드의 새 결함은 찾지 않는다. 지난 리뷰 결함 D1–D24와 수정 내용은 tests/regression/과 docs/decisions.md에 있다.

확인할 것
1. 수정이 결함을 실제로 고쳤는가. 회귀 테스트가 통과한다고 믿지 말고, 같은 결함의 변형을 직접 시도한다. 특히 tests/regression/test_review_ci.py의 D5 테스트 2개는 러너 위치를 찾는 방식이 수정으로 달라져, 통과가 격리의 근거가 되지 못한다.
2. 수정이 새 결함을 만들었는가.
   - CI: Landlock 허용 범위(scripts/ci/run_checks.py), 단계별 복사, declared_tests 오탐과 누락, acceptance_guard 우회, ruff 설정과 파일 단위 noqa, pre-receive와 approve, 러너가 격리 밖에서 push된 파일을 다루는 경로(심볼릭 링크 포함).
   - 계정 분리: scripts/ci/setup_git_account.sh, verify_hooks.sh, sandbox_session.py. 스크립트는 읽기만 하고 실행하지 않는다.
   - 1-1: 끝난 작업 의존성, confirmed_ready_ids, 500 응답, 입력 검증, verification_result.
   - 1-2: attempt 번호(재시도, 스키마 재요청, fallback, 동시 호출), 취소와 비정상 예외 기록, retry-after, 잘림, 설정 검증, 마이그레이션 a1c7e2d94f10의 upgrade와 downgrade, fallback 끄기 기본값.
3. docs/design.md 3장과 4장의 공개 계약이 구현과 맞는가. docs/decisions.md의 "구현 쪽 결정"과 "한계"가 사실인가. 특히 사실이 아닌 안전 주장을 찾는다.

보고
요약하지 말고 다음을 적어줘.
- 경계를 넘은 일 (없으면 없다고)
- 결함 표: 번호, 심각도, 결함, 어긴 조항, 근거(실패 테스트 또는 재현 절차, 측정값), 입력과 잘못된 결과
- 지난 결함 D1–D24 각각의 판정: 고쳐짐, 일부만 고쳐짐, 안 고쳐짐과 근거
- 시도했지만 결함이 아니었던 공격
- 미확인 항목
- 실행한 명령과 통과·실패·건너뜀 개수, 커밋 sha, CI 기록 경로

마치면 tests/review/만 커밋해 review/fix-d1-d24 브랜치로 push한다. 결함이 없으면 없다고 적고, 억지로 만들지 않는다.
```
