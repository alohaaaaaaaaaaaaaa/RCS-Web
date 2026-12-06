"""order idempotency key

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-03

Why: POST /orders 双击/重试会重复建单（ADR-015）。
方案：order_ledger 增加 idempotency_key（site 内唯一，可空），
相同 key 的重复请求返回第一次创建的订单。
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

UPGRADE_SQL = """
ALTER TABLE order_ledger ADD COLUMN idempotency_key varchar(128);
CREATE UNIQUE INDEX ix_order_ledger_idem ON order_ledger (site_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;
"""

DOWNGRADE_SQL = """
DROP INDEX IF EXISTS ix_order_ledger_idem;
ALTER TABLE order_ledger DROP COLUMN IF EXISTS idempotency_key;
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
