"""backfill operator-withdrawn orders

openTCS withdraws an in-flight order as WITHDRAWN -> FAILED. Older BFF code
then overwrote the ledger with FAILED, losing the operator-cancel semantics.
The order_event chain still contains the WITHDRAWN transition, so repair those
historical rows once here. New rows are protected by OrderLedgerService.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-05
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

UPGRADE_SQL = """
UPDATE order_ledger AS l
SET state = 'WITHDRAWN'
WHERE l.state = 'FAILED'
  AND EXISTS (
    SELECT 1
    FROM order_event AS e
    WHERE e.order_id = l.id
      AND e.event_type = 'state_changed'
      AND e.payload ->> 'kernel_state' = 'WITHDRAWN'
  );
"""

DOWNGRADE_SQL = """
-- informational data repair only; no automatic downgrade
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
    # Keep repaired operator-cancel semantics on downgrade.
    return
