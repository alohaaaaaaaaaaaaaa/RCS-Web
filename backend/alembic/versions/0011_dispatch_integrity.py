"""Keep the caller's vehicle choice and a stable per-site delivery cursor."""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # NULL denotes a legacy order whose original automatic selection is unknown.
    op.add_column("order_ledger", sa.Column("requested_vehicle", sa.String(), nullable=True))
    op.add_column("order_event", sa.Column("delivery_cursor", sa.BigInteger(), nullable=True))
    # Existing consumers may keep the last cursor they received before the upgrade.
    op.execute("UPDATE order_event SET delivery_cursor = id")
    op.create_index(
        "uq_event_delivery", "order_event", ["site_id", "delivery_cursor"], unique=True
    )
    op.create_index(
        "ix_event_pending", "order_event", ["site_id", "id"],
        postgresql_where=sa.text("delivery_cursor IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_event_pending", table_name="order_event")
    op.drop_index("uq_event_delivery", table_name="order_event")
    op.drop_column("order_event", "delivery_cursor")
    op.drop_column("order_ledger", "requested_vehicle")
