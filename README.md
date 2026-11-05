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

GitHub remote가 없어 서버 git hook으로 실행한다. push마다 ruff(L0), 단위 테스트(L1), `tests/acceptance/`(L2)를 실행하고, 결과를 push 출력과 `~/git/Haxa_Engine.git/ci/`에 남긴다. 실패해도 push는 거부되지 않으므로 결과를 확인해야 한다.

push된 코드는 Landlock 안에서 실행되므로 커널이 Landlock을 지원해야 한다. 지원하지 않으면 실행하지 않고 오류로 기록한다.

```bash
sh scripts/ci/install.sh                         # 처음 한 번, 그리고 scripts/ci를 바꾼 뒤
git remote add origin ~/git/Haxa_Engine.git      # 처음 한 번
tail -n 5 ~/git/Haxa_Engine.git/ci/history.jsonl # 최근 실행 기록
```

판정 기준은 `docs/decisions.md`, 단계별 검증 결과는 `docs/verification-log.md`에 있다.
