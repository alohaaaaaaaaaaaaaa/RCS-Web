"""map draft optimistic lock (lock_version)

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-03

Why: 两个编辑者同时保存草稿，后写覆盖先写（ADR-008）。
方案：map_draft 增加 lock_version，保存时带 expected_lock_version，
不匹配返回 409；每次成功保存 +1。
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

UPGRADE_SQL = """
ALTER TABLE map_draft ADD COLUMN lock_version integer NOT NULL DEFAULT 0;
"""

DOWNGRADE_SQL = """
ALTER TABLE map_draft DROP COLUMN IF EXISTS lock_version;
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
