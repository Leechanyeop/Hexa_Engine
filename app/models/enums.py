from enum import StrEnum


class ProjectStatus(StrEnum):
    DRAFT = "draft"
    DESIGNING = "designing"
    AWAITING_APPROVAL = "awaiting_approval"
    ACTIVE = "active"
    PAUSED = "paused"
    DONE = "done"


class PhaseStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    DONE = "done"


class TaskType(StrEnum):
    SETUP = "setup"
    LEARN = "learn"
    IMPLEMENT = "implement"
    HARDWARE = "hardware"
    DOCUMENT = "document"


class TaskStatus(StrEnum):
    TODO = "todo"
    READY = "ready"
    IN_PROGRESS = "in_progress"
    BLOCKED = "blocked"
    DONE = "done"
    SKIPPED = "skipped"


class TaskExecutor(StrEnum):
    AI = "ai"
    HUMAN_LEARNING = "human_learning"
    HUMAN = "human"


class TaskLogChannel(StrEnum):
    TELEGRAM = "telegram"
    API = "api"
    SCHEDULER = "scheduler"


class FailureCategory(StrEnum):
    SPEC = "spec"
    ENV = "env"
    BUG = "bug"
    DESIGN = "design"
    HARDWARE = "hardware"
    KNOWLEDGE = "knowledge"
    OTHER = "other"


class DecisionStatus(StrEnum):
    PROPOSED = "proposed"
    ACCEPTED = "accepted"
    SUPERSEDED = "superseded"


class DecisionSource(StrEnum):
    USER = "user"
    AI_PIPELINE = "ai_pipeline"


class DesignDocStatus(StrEnum):
    DRAFT = "draft"
    APPROVED = "approved"
    REJECTED = "rejected"


class PipelineKind(StrEnum):
    DESIGN = "design"
    REVISE = "revise"


class PipelineStatus(StrEnum):
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    OVER_BUDGET = "over_budget"


class PipelineStep(StrEnum):
    DRAFT = "draft"
    REVIEW = "review"
    REVISE = "revise"


class MemoryScope(StrEnum):
    PROJECT = "project"
    TASK = "task"


class AgentRunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUBMITTED = "submitted"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    FAILED = "failed"
