# 리뷰·공격 실험 세션 양식

리뷰 세션과 공격 실험은 `scripts/ci/sandbox_session.py`의 Landlock 격리 안에서, 독립 clone으로만 실행한다. subagent로 실행하지 않는다. 이유는 `docs/decisions.md`의 "uv Python 사고"에 있다.

## 시작

```bash
git clone git@localhost:Haxa_Engine.git ~/aos-review
cd ~/aos-review && git switch -c review/<주제> origin/<대상 브랜치>
python3 scripts/ci/sandbox_session.py --clone ~/aos-review -- claude --setting-sources project,local
```

`--setting-sources project,local`은 사용자 설정의 훅을 끈다. worktree는 원본 `.git`에 쓰게 되므로 쓰지 않는다.

## 격리 범위

| 구분 | 경로 |
| --- | --- |
| 쓰기 | clone, 세션 임시 폴더, `~/.claude`, `~/.claude.json`, `~/.cache/uv`, `~/.cache/claude`, `/tmp/claude-<uid>`, `/dev` |
| 읽기 | 위 경로, 시스템 경로, `/usr/local`, `~/.local/bin`, `~/.local/share/uv`, `~/.local/share/claude`, 명령 설치 폴더, push 전용 키와 `~/.ssh`의 `config`, `known_hosts` |

**격리로 막지 못하는 것**

- **Docker:** Landlock은 소켓 연결을 막지 않는다. `blackhood`가 `docker` 그룹에 있으면 격리 안에서도 Docker로 격리를 벗어날 수 있다. 지시문으로 금지한다.
- **Claude Code 설정:** `~/.claude`에 쓸 수 있으므로 설정과 다른 세션 기록을 바꿀 수 있다. 지시문으로 금지한다.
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
