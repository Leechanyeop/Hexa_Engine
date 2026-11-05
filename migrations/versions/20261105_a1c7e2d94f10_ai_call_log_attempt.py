"""ai_call_logs.attempt: 시도마다 한 행

Revision ID: a1c7e2d94f10
Revises: 314c8f912cf4
Create Date: 2026-11-05 10:20:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a1c7e2d94f10"
down_revision: str | None = "314c8f912cf4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("ai_call_logs") as batch_op:
        batch_op.add_column(sa.Column("attempt", sa.Integer(), server_default="1", nullable=False))


def downgrade() -> None:
    with op.batch_alter_table("ai_call_logs") as batch_op:
        batch_op.drop_column("attempt")
