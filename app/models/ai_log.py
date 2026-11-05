from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, enum_type
from app.models.enums import PipelineKind, PipelineStatus, PipelineStep


class PipelineRun(Base):
    __tablename__ = "pipeline_runs"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    kind: Mapped[PipelineKind] = mapped_column(enum_type(PipelineKind))
    status: Mapped[PipelineStatus] = mapped_column(
        enum_type(PipelineStatus), default=PipelineStatus.RUNNING
    )
    rounds: Mapped[int] = mapped_column(default=0)
    budget_tokens: Mapped[int]
    used_tokens: Mapped[int] = mapped_column(default=0)


class AICallLog(Base):
    __tablename__ = "ai_call_logs"

    run_id: Mapped[str] = mapped_column(ForeignKey("pipeline_runs.id"), index=True)
    agent_run_id: Mapped[str | None] = mapped_column(ForeignKey("agent_runs.id"), index=True)
    step: Mapped[PipelineStep] = mapped_column(enum_type(PipelineStep))
    attempt: Mapped[int] = mapped_column(default=1, server_default="1")
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(100))
    prompt_hash: Mapped[str] = mapped_column(String(64))
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
    cost_usd: Mapped[float] = mapped_column(default=0.0)
    latency_ms: Mapped[int | None]
    error: Mapped[str | None] = mapped_column(Text)
