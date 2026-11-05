from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings


def ensure_sqlite_parent(url: str) -> None:
    database = make_url(url).database
    if database and database != ":memory:":
        Path(database).parent.mkdir(parents=True, exist_ok=True)


def make_engine(url: str, busy_timeout_sec: float = 5.0) -> Engine:
    ensure_sqlite_parent(url)
    engine = create_engine(
        url, connect_args={"check_same_thread": False, "timeout": busy_timeout_sec}
    )

    @event.listens_for(engine, "connect")
    def on_connect(dbapi_connection, _record):
        # 트랜잭션 시작을 드라이버 대신 아래 on_begin이 맡도록 한다.
        dbapi_connection.isolation_level = None
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    @event.listens_for(engine, "begin")
    def on_begin(connection):
        # 순환 검사처럼 읽은 뒤 쓰는 작업이 동시 요청과 엇갈리지 않도록 처음부터 쓰기 잠금을 잡는다.
        connection.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)


@lru_cache
def get_session_factory() -> sessionmaker[Session]:
    return make_session_factory(make_engine(get_settings().database_url))


def get_session() -> Iterator[Session]:
    with get_session_factory()() as session:
        yield session
