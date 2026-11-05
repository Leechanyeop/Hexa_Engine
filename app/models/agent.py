from typing import Any

from sqlalchemy import JSON, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, enum_type
from app.models.enums import AgentRunStatus, MemoryScope


class Agent(Base):
    __tablename__ = "agents"

    key: Mapped[str] = mapped_column(String(32), unique=True)
    role: Mapped[str] = mapped_column(Text)
    prompt_path: Mapped[str] = mapped_column(String(500))
    model_ref: Mapped[str] = mapped_column(String(100))
    reviewer_ref: Mapped[str | None] = mapped_column(String(100))
    tools: Mapped[list[str]] = mapped_column(JSON, default=list)
    memory_scope: Mapped[MemoryScope] = mapped_column(enum_type(MemoryScope))
    enabled: Mapped[bool] = mapped_column(default=True)


class AgentRun(Base):
    __tablename__ = "agent_runs"

    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), index=True)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"), index=True)
    task_id: Mapped[str | None] = mapped_column(ForeignKey("tasks.id"), index=True)
    pipeline_run_id: Mapped[str | None] = mapped_column(ForeignKey("pipeline_runs.id"), index=True)
    input_ref: Mapped[str | None] = mapped_column(String(500))
    output_ref: Mapped[str | None] = mapped_column(String(500))
    status: Mapped[AgentRunStatus] = mapped_column(
        enum_type(AgentRunStatus), default=AgentRunStatus.QUEUED
    )
    verdict: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # 나중에 소급할 수 없는 값이므로 필수로 둔다 (설계 문서 2장).
    agent_version: Mapped[str] = mapped_column(String(64))
