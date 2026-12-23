"""Bind manual recovery to the order revision and retain conflicting assignments."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nullable columns keep existing orders and avoid rewriting a large ledger.
    op.add_column("order_ledger", sa.Column(
        "conflicting_vehicles", sa.JSON().with_variant(JSONB(), "postgresql"),
    ))
    op.add_column("order_ledger", sa.Column("recovery_revision", sa.Uuid()))
    op.add_column("order_ledger", sa.Column("replay_id", sa.Uuid()))


def downgrade() -> None:
    op.drop_column("order_ledger", "replay_id")
    op.drop_column("order_ledger", "recovery_revision")
    op.drop_column("order_ledger", "conflicting_vehicles")
