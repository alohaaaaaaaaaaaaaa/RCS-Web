"""Remember the vehicle actually assigned by the kernel."""

import sqlalchemy as sa

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # An old intendedVehicle is not evidence that the vehicle executed an order.
    op.add_column("order_ledger", sa.Column("processing_vehicle", sa.String(), nullable=True))
    op.add_column("order_ledger", sa.Column("execution_seen_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("order_ledger", "execution_seen_at")
    op.drop_column("order_ledger", "processing_vehicle")
