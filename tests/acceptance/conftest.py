"""인수 테스트 픽스처. CI는 이 디렉터리의 conftest만 읽고 push된 pytest 설정을 쓰지 않는다."""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
for entry in (str(HERE), str(HERE.parents[1])):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from acceptance_support import (  # noqa: E402
    API_KEY,
    Db,
    Server,
    World,
    migrate,
    sqlite_url,
)


@pytest.fixture(scope="session")
def database_url(tmp_path_factory: pytest.TempPathFactory) -> str:
    url = sqlite_url(tmp_path_factory.mktemp("shared-db") / "aos.db")
    migrate(url)
    return url


@pytest.fixture(scope="session")
def db(database_url: str) -> Iterator[Db]:
    handle = Db(database_url)
    yield handle
    handle.engine.dispose()


@pytest.fixture(scope="session")
def api(database_url: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
    server = Server(database_url, API_KEY, tmp_path_factory.mktemp("server") / "uvicorn.log")
    yield server
    server.stop()


@pytest.fixture
def world(api: Server, db: Db) -> World:
    return db.world()


@pytest.fixture
def spawn_server(tmp_path: Path) -> Iterator[Callable[..., tuple[Server, Db]]]:
    """이 테스트만의 DB와 서버. API_KEY 조건이나 DB 고장을 따로 시험할 때 쓴다."""
    started: list[tuple[Server, Db]] = []

    def spawn(api_key: str | None) -> tuple[Server, Db]:
        name = f"own-{len(started)}"
        url = sqlite_url(tmp_path / f"{name}.db")
        migrate(url)
        server = Server(url, api_key, tmp_path / f"{name}.log")
        handle = Db(url)
        started.append((server, handle))
        return server, handle

    yield spawn
    for server, handle in started:
        server.stop()
        handle.engine.dispose()
