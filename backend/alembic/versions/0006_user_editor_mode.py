"""add user editor mode preference

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-05
"""

from alembic import op
import sqlalchemy as sa

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("editor_mode", sa.String(), nullable=False, server_default="simple"),
    )


def downgrade() -> None:
    op.drop_column("users", "editor_mode")
