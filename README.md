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
