"""durable publish jobs (lease) + refresh tokens

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-03

Why:
- 发布任务原先用进程内 BackgroundTasks：BFF 重启会卡死在中途状态、多实例会重复执行。
  改为数据库租约队列（attempts/lease_owner/lease_expires_at）+ 启动恢复。
- 增加 refresh_token 表：访问令牌 15 分钟，没有刷新机制会逼操作员频繁重登。

NOTE: keep SQL ASCII-only; multi-statement DDL is split before execution.
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


UPGRADE_SQL = """
ALTER TABLE publish_job ADD COLUMN attempts integer NOT NULL DEFAULT 0;
ALTER TABLE publish_job ADD COLUMN lease_owner varchar(128);
ALTER TABLE publish_job ADD COLUMN lease_expires_at timestamptz;
CREATE INDEX ix_publish_job_lease ON publish_job (state, lease_expires_at);

CREATE TABLE refresh_token (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id      uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash   varchar(64) NOT NULL UNIQUE,
    expires_at   timestamptz NOT NULL,
    revoked_at   timestamptz,
    replaced_by  uuid,
    user_agent   varchar(256),
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ix_refresh_token_user ON refresh_token (user_id);
"""

DOWNGRADE_SQL = """
DROP TABLE IF EXISTS refresh_token;
DROP INDEX IF EXISTS ix_publish_job_lease;
ALTER TABLE publish_job DROP COLUMN IF EXISTS lease_expires_at;
ALTER TABLE publish_job DROP COLUMN IF EXISTS lease_owner;
ALTER TABLE publish_job DROP COLUMN IF EXISTS attempts;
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
