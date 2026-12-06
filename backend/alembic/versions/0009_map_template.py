"""mark the built-in map template

Revision ID: 0009
Revises: 0008
"""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE map ADD COLUMN IF NOT EXISTS is_template boolean NOT NULL DEFAULT false")
    op.execute("UPDATE map SET is_template = true WHERE name = 'template'")


def downgrade() -> None:
    op.execute("ALTER TABLE map DROP COLUMN IF EXISTS is_template")
