from sqlalchemy import ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, enum_type
from app.models.enums import PhaseStatus, ProjectStatus


class Project(Base):
    __tablename__ = "projects"

    name: Mapped[str] = mapped_column(String(200))
    goal: Mapped[str] = mapped_column(Text)
    status: Mapped[ProjectStatus] = mapped_column(
        enum_type(ProjectStatus), default=ProjectStatus.DRAFT
    )
    vault_path: Mapped[str | None] = mapped_column(String(500))
    # DesignDoc과 서로 참조하므로 use_alter로 순환을 끊는다.
    current_design_id: Mapped[str | None] = mapped_column(
        ForeignKey("design_docs.id", use_alter=True)
    )
    summary: Mapped[str | None] = mapped_column(Text)


class Phase(Base):
    __tablename__ = "phases"
    __table_args__ = (UniqueConstraint("project_id", "order"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    order: Mapped[int]
    name: Mapped[str] = mapped_column(String(200))
    goal: Mapped[str | None] = mapped_column(Text)
    exit_criteria: Mapped[str | None] = mapped_column(Text)
    status: Mapped[PhaseStatus] = mapped_column(enum_type(PhaseStatus), default=PhaseStatus.PENDING)
