"""alarm dedup_key column + unique index on active alarms

Revision ID: 0010
Revises: 0009
"""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE alarm ADD COLUMN IF NOT EXISTS dedup_key varchar NOT NULL DEFAULT ''")
    op.execute(
        "UPDATE alarm SET dedup_key = COALESCE(detail->>'dedup_key', '') "
        "WHERE dedup_key = '' AND detail ? 'dedup_key'"
    )
    # 历史重复（同 site/source/code/dedup_key 的多条 open/acked）只留最新一条
    op.execute(
        "DELETE FROM alarm a USING alarm b "
        "WHERE a.id <> b.id AND a.site_id = b.site_id AND a.source = b.source "
        "AND a.code = b.code AND a.dedup_key = b.dedup_key "
        "AND a.status IN ('open', 'acked') AND b.status IN ('open', 'acked') "
        "AND (a.created_at, a.id) < (b.created_at, b.id)"
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_alarm_dedup ON alarm (site_id, source, code, dedup_key)")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_alarm_open_dedup ON alarm "
        "(site_id, source, code, dedup_key) WHERE status IN ('open', 'acked')"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_alarm_open_dedup")
    op.execute("DROP INDEX IF EXISTS ix_alarm_dedup")
    op.execute("ALTER TABLE alarm DROP COLUMN IF EXISTS dedup_key")
