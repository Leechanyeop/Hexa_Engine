from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings

_BEGIN_IMMEDIATE = "aos_begin_immediate"


def ensure_sqlite_parent(url: str) -> None:
    database = make_url(url).database
    if database and database != ":memory:":
        Path(database).parent.mkdir(parents=True, exist_ok=True)


def make_engine(url: str, busy_timeout_ms: int = 5000) -> Engine:
    ensure_sqlite_parent(url)
    engine = create_engine(url, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def on_connect(dbapi_connection, _record):
        # 트랜잭션 시작을 드라이버 대신 아래 on_begin이 맡도록 한다.
        dbapi_connection.isolation_level = None
        for pragma in (
            f"PRAGMA busy_timeout={int(busy_timeout_ms)}",
            "PRAGMA journal_mode=WAL",
            "PRAGMA foreign_keys=ON",
        ):
            dbapi_connection.execute(pragma).close()

    @event.listens_for(engine, "begin")
    def on_begin(connection):
        immediate = connection.get_execution_options().get(_BEGIN_IMMEDIATE, False)
        connection.exec_driver_sql("BEGIN IMMEDIATE" if immediate else "BEGIN")

    return engine


def make_session_factory(engine: Engine, write: bool = False) -> sessionmaker[Session]:
    """write=True면 트랜잭션 시작부터 쓰기 잠금을 잡는다. 읽은 뒤 쓰는 작업은 이쪽을 쓴다."""
    bind = engine.execution_options(**{_BEGIN_IMMEDIATE: True}) if write else engine
    return sessionmaker(bind, expire_on_commit=False)


@lru_cache
def get_engine() -> Engine:
    settings = get_settings()
    return make_engine(settings.database_url, settings.sqlite_busy_timeout_ms)


@lru_cache
def get_session_factory() -> sessionmaker[Session]:
    return make_session_factory(get_engine())


@lru_cache
def get_write_session_factory() -> sessionmaker[Session]:
    return make_session_factory(get_engine(), write=True)


def get_session() -> Iterator[Session]:
    with get_session_factory()() as session:
        yield session


def get_write_session() -> Iterator[Session]:
    with get_write_session_factory()() as session:
        yield session
