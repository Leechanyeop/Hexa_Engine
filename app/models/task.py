from datetime import date
from typing import Any

from sqlalchemy import JSON, CheckConstraint, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, enum_type
from app.models.enums import (
    FailureCategory,
    TaskExecutor,
    TaskLogChannel,
    TaskStatus,
    TaskType,
)


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        UniqueConstraint("project_id", "code"),
        CheckConstraint("priority BETWEEN 1 AND 5", name="priority_range"),
    )

    phase_id: Mapped[str] = mapped_column(ForeignKey("phases.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    code: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str | None] = mapped_column(Text)
    type: Mapped[TaskType] = mapped_column(enum_type(TaskType))
    priority: Mapped[int] = mapped_column(default=3)
    estimate_min: Mapped[int | None]
    actual_min: Mapped[int | None]
    due_date: Mapped[date | None]
    done_criteria: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    status: Mapped[TaskStatus] = mapped_column(enum_type(TaskStatus), default=TaskStatus.TODO)
    note_path: Mapped[str | None] = mapped_column(String(500))
    executor: Mapped[TaskExecutor] = mapped_column(
        enum_type(TaskExecutor), default=TaskExecutor.HUMAN
    )
    assigned_agent_id: Mapped[str | None] = mapped_column(ForeignKey("agents.id"))


class TaskDependency(Base):
    __tablename__ = "task_dependencies"
    __table_args__ = (
        UniqueConstraint("task_id", "depends_on_id"),
        CheckConstraint("task_id <> depends_on_id", name="no_self_dependency"),
    )

    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), index=True)
    depends_on_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), index=True)


class TaskLog(Base):
    __tablename__ = "task_logs"

    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), index=True)
    from_status: Mapped[TaskStatus] = mapped_column(enum_type(TaskStatus))
    to_status: Mapped[TaskStatus] = mapped_column(enum_type(TaskStatus))
    channel: Mapped[TaskLogChannel] = mapped_column(enum_type(TaskLogChannel))
    note: Mapped[str | None] = mapped_column(Text)
    failure_category: Mapped[FailureCategory | None] = mapped_column(enum_type(FailureCategory))
    failure_detail: Mapped[str | None] = mapped_column(Text)
