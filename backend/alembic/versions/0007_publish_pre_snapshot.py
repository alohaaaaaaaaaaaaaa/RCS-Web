"""publish pre-snapshot for first-publish rollback

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-06

Why: the first publish has no previous ACTIVE version to roll back to. If
the kernel accepts the PUT but verification fails, the job must still be
able to restore the model that was running before the publish. Store the
pre-publish kernel model on the job before PUT and use it as the rollback
target when no previous ACTIVE version exists.
"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


UPGRADE_SQL = """
ALTER TABLE publish_job ADD COLUMN pre_publish_model jsonb;
"""

DOWNGRADE_SQL = """
ALTER TABLE publish_job DROP COLUMN IF EXISTS pre_publish_model;
"""


def _iter_statements(sql: str):
    for raw in sql.split(";"):
        stmt = raw.strip()
        if stmt:
            yield stmt


def upgrade() -> None:
    for stmt in _iter_statements(UPGRADE_SQL):
        op.execute(stmt)


def downgrade() -> None:
    for stmt in _iter_statements(DOWNGRADE_SQL):
        op.execute(stmt)
