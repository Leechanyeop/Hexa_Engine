"""인수 테스트 공용 도구. design.md 2장과 3·4장 "공개 계약"에 있는 이름만 쓴다.

앱은 계약의 실행 방법대로 별도 프로세스(`alembic upgrade head`, `uvicorn app.main:app`)로
띄우고 HTTP로만 호출한다. `app.*`는 수집 단계가 아니라 호출 시점에 import 한다.
`app.models` 직접 삽입은 픽스처 준비와 응답에 없는 값(TaskLog, 거부된 요청의 DB 상태) 읽기에만
쓴다.
"""

from __future__ import annotations

import importlib
import itertools
import os
import socket
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
API_KEY = "acc-Key-123"
_codes = itertools.count(1)


def sqlite_url(path: Path) -> str:
    return f"sqlite:///{path}"


def child_env(database_url: str, api_key: str | None) -> dict[str, str]:
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in {"API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "DATABASE_URL"}
    }
    env["DATABASE_URL"] = database_url
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if api_key is not None:
        env["API_KEY"] = api_key
    return env


def migrate(database_url: str) -> None:
    """계약: 같은 DATABASE_URL로 `alembic upgrade head`."""
    done = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO_ROOT,
        env=child_env(database_url, API_KEY),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert done.returncode == 0, f"alembic upgrade head 실패\n{done.stdout}\n{done.stderr}"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Server:
    """`uvicorn app.main:app --port <포트>` 프로세스 하나와 그 HTTP 클라이언트."""

    def __init__(self, database_url: str, api_key: str | None, log_path: Path) -> None:
        self.api_key = api_key
        self.port = _free_port()
        self._log_path = log_path
        self._log = log_path.open("wb")
        self._process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(self.port)],
            cwd=REPO_ROOT,
            env=child_env(database_url, api_key),
            stdout=self._log,
            stderr=subprocess.STDOUT,
        )
        self._http = httpx2.Client(
            base_url=f"http://127.0.0.1:{self.port}", timeout=60, trust_env=False
        )
        try:
            self._wait_until_listening()
        except BaseException:
            self.stop()
            raise

    def _wait_until_listening(self) -> None:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                pytest.fail(
                    "uvicorn app.main:app 이 시작 중 종료됨\n"
                    + self._log_path.read_text(errors="replace")
                )
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=1):
                    return
            except OSError:
                time.sleep(0.05)
        pytest.fail("uvicorn app.main:app 이 60초 안에 포트를 열지 않음")

    def stop(self) -> None:
        self._http.close()
        self._process.terminate()
        try:
            self._process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait(timeout=15)
        self._log.close()

    def request(
        self, method: str, path: str, *, key: Any = "default", **kwargs: Any
    ) -> httpx2.Response:
        """key: "default"는 서버 키, None은 헤더 없음, 그 밖은 그 값을 보낸다."""
        headers = dict(kwargs.pop("headers", {}))
        if key == "default":
            key = self.api_key
        if key is not None:
            headers["X-API-Key"] = key
        return self._http.request(method, path, headers=headers, **kwargs)

    def call(self, task_id: str, action: str, body: Any = None, **kwargs: Any) -> httpx2.Response:
        """`/api/v1/tasks/{id}/{action}`. skip-preview만 GET이다."""
        method = "GET" if action == "skip-preview" else "POST"
        if body is not None:
            kwargs["json"] = body
        return self.request(method, f"/api/v1/tasks/{task_id}/{action}", **kwargs)

    def raw(self, task_id: str, action: str, payload: bytes, **kwargs: Any) -> httpx2.Response:
        return self.call(
            task_id,
            action,
            content=payload,
            headers={"Content-Type": "application/json"},
            **kwargs,
        )

    # 자주 쓰는 요청
    def start(self, task: TaskRef) -> httpx2.Response:
        return self.call(task.id, "start")

    def complete(self, task: TaskRef, body: Any = None) -> httpx2.Response:
        return self.call(task.id, "complete", body)

    def block(self, task: TaskRef, reason: str = "장비 대기", **extra: Any) -> httpx2.Response:
        return self.call(task.id, "block", {"reason": reason, **extra})

    def depend(self, task: TaskRef, on: TaskRef) -> httpx2.Response:
        return self.call(task.id, "dependencies", {"depends_on_id": on.id})

    def preview(self, task: TaskRef) -> httpx2.Response:
        return self.call(task.id, "skip-preview")

    def skip(
        self, task: TaskRef, affected: list[str], ready: list[str] | None = None, **extra: Any
    ) -> httpx2.Response:
        body: dict[str, Any] = {"confirmed_affected_ids": affected, **extra}
        if ready is not None:
            body["confirmed_ready_ids"] = ready
        return self.call(task.id, "skip", body)

    def skip_confirmed(self, task: TaskRef) -> httpx2.Response:
        """skip-preview가 보여 준 그대로 확인하고 건너뛴다."""
        items = ok(self.preview(task))
        return self.skip(
            task,
            [item["id"] for item in items],
            [item["id"] for item in items if item["will_become_ready"]],
        )


def ok(response: httpx2.Response) -> Any:
    """성공 봉투: 200, {"data": …, "error": null}."""
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"data", "error"}, body
    assert body["error"] is None, body
    assert body["data"] is not None, body
    return body["data"]


def failed(response: httpx2.Response, status: int) -> str:
    """실패 봉투: 지정 상태 코드, {"data": null, "error": "<메시지>"}."""
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"data", "error"}, body
    assert body["data"] is None, body
    assert isinstance(body["error"], str) and body["error"].strip(), body
    return body["error"]


def plain(value: Any) -> Any:
    """enum 멤버와 문자열을 같은 값으로 비교할 수 있게 한다."""
    return getattr(value, "value", value)


def models() -> Any:
    return importlib.import_module("app.models")


@dataclass(frozen=True)
class TaskRef:
    id: str
    code: str
    title: str


class Db:
    """app.models 로 픽스처를 넣고, 응답에 없는 값을 읽는다."""

    def __init__(self, database_url: str) -> None:
        from sqlalchemy import create_engine

        self.url = database_url
        self.engine = create_engine(database_url, connect_args={"timeout": 30})

    def session(self) -> Any:
        from sqlalchemy.orm import Session

        return Session(self.engine)

    def add(self, model_name: str, **values: Any) -> str:
        with self.session() as session:
            row = getattr(models(), model_name)(**values)
            session.add(row)
            session.commit()
            return row.id

    def read(self, model_name: str, row_id: str, columns: list[str]) -> dict[str, Any]:
        with self.session() as session:
            row = session.get(getattr(models(), model_name), row_id)
            assert row is not None, f"{model_name} {row_id} 없음"
            return {column: plain(getattr(row, column)) for column in columns}

    def world(self) -> World:
        return World(self)

    def task_logs(self, task_id: str) -> list[dict[str, Any]]:
        from sqlalchemy import select

        log = models().TaskLog
        with self.session() as session:
            rows = session.scalars(
                select(log).where(log.task_id == task_id).order_by(log.created_at)
            ).all()
            return [
                {
                    "from": plain(row.from_status),
                    "to": plain(row.to_status),
                    "channel": plain(row.channel),
                    "note": row.note,
                    "failure_category": plain(row.failure_category),
                    "failure_detail": row.failure_detail,
                }
                for row in rows
            ]

    def transitions(self, task_id: str) -> list[tuple[Any, Any, Any]]:
        return [(log["from"], log["to"], log["channel"]) for log in self.task_logs(task_id)]


class World:
    """프로젝트와 단계 하나. 그 안의 작업을 만들고 저장 상태를 통째로 찍는다."""

    def __init__(self, db: Db) -> None:
        self.db = db
        self.project_id = db.add(
            "Project",
            name=f"p-{uuid.uuid4()}",
            goal="인수 테스트 목표",
            status="active",
            vault_path=f"01_Projects/{uuid.uuid4()}",
            summary="요약",
        )
        self.phase_id = db.add(
            "Phase",
            project_id=self.project_id,
            order=1,
            name="단계",
            goal="단계 목표",
            exit_criteria="완료 기준",
            status="active",
        )

    def task(self, status: str = "todo") -> TaskRef:
        number = next(_codes)
        code = f"T-{number:04d}"
        title = f"작업 {number}"
        task_id = self.db.add(
            "Task",
            project_id=self.project_id,
            phase_id=self.phase_id,
            code=code,
            title=title,
            type="implement",
            status=status,
        )
        return TaskRef(task_id, code, title)

    def link(self, task: TaskRef, on: TaskRef) -> None:
        """픽스처용 의존성 직접 삽입. 의존성 추가 자체를 시험할 때는 API를 쓴다."""
        self.db.add("TaskDependency", task_id=task.id, depends_on_id=on.id)

    def status(self, task: TaskRef) -> Any:
        """응답에 없는 작업의 상태. 거부된 요청이 상태를 바꾸지 않았는지 볼 때만 쓴다."""
        return self.db.read("Task", task.id, ["status"])["status"]

    def snapshot(self) -> dict[str, Any]:
        """이 프로젝트 작업의 상태, 시각, 로그, 의존성. 거부된 요청 전후를 비교한다."""
        from sqlalchemy import or_, select

        m = models()
        with self.db.session() as session:
            tasks = session.scalars(select(m.Task).where(m.Task.project_id == self.project_id))
            task_state = {
                row.id: (plain(row.status), row.actual_min, row.updated_at) for row in tasks
            }
            logs = session.scalars(
                select(m.TaskLog).where(m.TaskLog.task_id.in_(task_state))
            ).all()
            dependency = m.TaskDependency
            pairs = session.scalars(
                select(dependency).where(
                    or_(
                        dependency.task_id.in_(task_state),
                        dependency.depends_on_id.in_(task_state),
                    )
                )
            ).all()
            return {
                "tasks": task_state,
                "logs": sorted(
                    (row.task_id, plain(row.from_status), plain(row.to_status), row.note or "")
                    for row in logs
                ),
                "dependencies": sorted((row.task_id, row.depends_on_id) for row in pairs),
            }
