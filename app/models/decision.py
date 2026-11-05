from typing import Any

from sqlalchemy import JSON, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, enum_type
from app.models.enums import DecisionSource, DecisionStatus, DesignDocStatus


class Decision(Base):
    __tablename__ = "decisions"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    context: Mapped[str | None] = mapped_column(Text)
    rationale: Mapped[str | None] = mapped_column(Text)
    status: Mapped[DecisionStatus] = mapped_column(
        enum_type(DecisionStatus), default=DecisionStatus.PROPOSED
    )
    superseded_by: Mapped[str | None] = mapped_column(ForeignKey("decisions.id"))
    source: Mapped[DecisionSource] = mapped_column(enum_type(DecisionSource))


class DesignDoc(Base):
    __tablename__ = "design_docs"
    __table_args__ = (UniqueConstraint("project_id", "version"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    version: Mapped[int]
    content: Mapped[dict[str, Any]] = mapped_column(JSON)
    review: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    status: Mapped[DesignDocStatus] = mapped_column(
        enum_type(DesignDocStatus), default=DesignDocStatus.DRAFT
    )
    pipeline_run_id: Mapped[str | None] = mapped_column(ForeignKey("pipeline_runs.id"))
