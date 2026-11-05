# Haxa_Engine (AOS)

사용자가 승인한 AI 설계를 로드맵과 작업으로 바꿔 매일 실행을 돕는 개인용 시스템이다. 설계 기준은 [docs/design.md](docs/design.md)다.

## 로컬 개발

```bash
cp .env.example .env
uv sync
uv run alembic upgrade head
uv run uvicorn app.main:app --port 8020
uv run pytest
uv run ruff check .
```

## Docker

```bash
cp .env.example .env
mkdir -p data vault-test
docker compose build
docker compose run --rm aos alembic upgrade head
docker compose up -d
curl http://127.0.0.1:8020/api/v1/health
```

## CI

GitHub remote가 없어 서버 git hook으로 실행한다. push마다 ruff(L0), 단위 테스트와 `tests/regression/`(L1), `tests/acceptance/`(L2)를 실행하고, 결과를 push 출력과 저장소의 `ci/`에 남긴다. 저장소는 git 계정 소유 `/home/git/Haxa_Engine.git`이다(`scripts/ci/setup_git_account.sh` 실행 후). `main`은 PASS와 승인 표시가 있는 커밋만 받는다: `sudo -u git -H /home/git/Haxa_Engine.git/hooks/approve <sha>`. L2가 없는 커밋은 뒤에 `--no-l2 "이유"`를 붙여야 승인된다. 작업 브랜치는 CI가 실패해도 push가 거부되지 않으므로 결과를 확인해야 한다.

AI 세션은 역할의 계정(`agent-impl`, `agent-acceptance`, `agent-review`)에서 `aos-session --role <impl|acceptance|review> --clone ~/aos-<역할> -- claude`로 연다. 계정마다 자기 역할의 키 하나만 있고, 키마다 push할 수 있는 브랜치가 고정되어 있다(`docs/decisions.md`).

push된 코드는 Landlock 안에서 실행되므로 커널이 Landlock을 지원해야 한다. 지원하지 않으면 실행하지 않고 오류로 기록한다.

```bash
sudo sh scripts/ci/setup_git_account.sh               # 처음 한 번 (git 계정, SSH, hook)
sudo sh scripts/ci/setup_agent_account.sh             # 그다음 한 번 (역할별 계정, 역할 키, 확인)
sudo -u git -H sh scripts/ci/install.sh               # scripts/ci를 바꾼 뒤 (git이 읽을 수 있는 경로에서)
tail -n 5 /home/git/Haxa_Engine.git/ci/history.jsonl  # 최근 실행 기록
```

호스트에 적용하기 전 컨테이너 예행 방법은 `scripts/ci/rehearse.sh` 머리말에 있다. 판정 기준은 `docs/decisions.md`, 단계별 검증 결과는 `docs/verification-log.md`에 있다.
