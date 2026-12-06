"""baseline schema（《03-开发设计蓝图.md》§5 全量 DDL）

Revision ID: 0001
Revises:
Create Date: 2026-12-03
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


UPGRADE_SQL = """
-- ============ 站点 ============
CREATE TABLE site (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    code          text NOT NULL UNIQUE,
    name          text NOT NULL,
    timezone      text NOT NULL DEFAULT 'Asia/Shanghai',
    status        text NOT NULL DEFAULT 'pending',   -- pending|online|offline|retired
    agent_version text,
    last_seen_at  timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE site_credential (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id          uuid NOT NULL REFERENCES site(id) ON DELETE CASCADE,
    cert_fingerprint text NOT NULL UNIQUE,
    secret_hash      text NOT NULL,
    issued_at        timestamptz NOT NULL DEFAULT now(),
    revoked_at       timestamptz
);

-- ============ 权限 ============
CREATE TABLE users (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    username      text NOT NULL UNIQUE,
    display_name  text NOT NULL DEFAULT '',
    password_hash text,
    email         text,
    status        text NOT NULL DEFAULT 'active',    -- active|disabled
    sso_sub       text,
    last_login_at timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE role (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    code        text NOT NULL UNIQUE,
    name        text NOT NULL,
    description text NOT NULL DEFAULT ''
);

CREATE TABLE permission (
    code        text PRIMARY KEY,                    -- 例: map:publish
    name        text NOT NULL,
    description text NOT NULL DEFAULT ''
);

CREATE TABLE user_role (
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role_id uuid NOT NULL REFERENCES role(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, role_id)
);

CREATE TABLE role_permission (
    role_id         uuid NOT NULL REFERENCES role(id) ON DELETE CASCADE,
    permission_code text NOT NULL REFERENCES permission(code) ON DELETE CASCADE,
    PRIMARY KEY (role_id, permission_code)
);

CREATE TABLE user_site_scope (
    user_id   uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    site_id   uuid NOT NULL REFERENCES site(id) ON DELETE CASCADE,
    scope_type text NOT NULL DEFAULT 'site',         -- 预留 map 级数据权限
    PRIMARY KEY (user_id, site_id)
);

-- ============ 审批 ============
CREATE TABLE approval_policy (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id         uuid REFERENCES site(id) ON DELETE CASCADE,  -- NULL=全局
    action          text NOT NULL,                   -- map.publish | vehicle.control ...
    approvers_min   int  NOT NULL DEFAULT 2,
    expiry_minutes  int  NOT NULL DEFAULT 30,
    enabled         boolean NOT NULL DEFAULT true,
    UNIQUE (site_id, action)
);

CREATE TABLE approval_request (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id      uuid NOT NULL REFERENCES site(id) ON DELETE CASCADE,
    action       text NOT NULL,
    target_type  text NOT NULL,                      -- publish_job | ...
    target_id    uuid NOT NULL,
    payload      jsonb NOT NULL DEFAULT '{}'::jsonb,
    status       text NOT NULL DEFAULT 'pending',    -- pending|approved|rejected|expired
    requested_by uuid NOT NULL REFERENCES users(id),
    decided_by   uuid REFERENCES users(id),
    reason       text NOT NULL DEFAULT '',
    created_at   timestamptz NOT NULL DEFAULT now(),
    decided_at   timestamptz,
    expires_at   timestamptz NOT NULL
);
CREATE INDEX ix_approval_request_status ON approval_request (status, site_id);

-- ============ 地图（模型即数据） ============
CREATE TABLE map (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id    uuid NOT NULL REFERENCES site(id) ON DELETE CASCADE,
    code       text NOT NULL,
    name       text NOT NULL,
    floor      int  NOT NULL DEFAULT 0,
    status     text NOT NULL DEFAULT 'draft',        -- draft|active|archived
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (site_id, code)
);

CREATE TABLE map_draft (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    map_id         uuid NOT NULL REFERENCES map(id) ON DELETE CASCADE,
    revision       int  NOT NULL,
    payload        jsonb NOT NULL,                   -- 编辑器超集模型（蓝图 §14）
    editor_meta    jsonb NOT NULL DEFAULT '{}'::jsonb,
    state          text NOT NULL DEFAULT 'EDITING',  -- EDITING|SUBMITTED|APPROVED|PUBLISHED|REJECTED
    locked_by      uuid REFERENCES users(id),
    lock_expires_at timestamptz,
    updated_by     uuid REFERENCES users(id),
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (map_id, revision)
);

CREATE TABLE map_version (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    map_id     uuid NOT NULL REFERENCES map(id) ON DELETE CASCADE,
    revision   int  NOT NULL,
    payload    jsonb NOT NULL,                       -- 编译后的 kernel PlantModel 结构
    sha256     text NOT NULL,
    precheck   jsonb NOT NULL DEFAULT '{}'::jsonb,   -- 六项预检结果
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (map_id, revision)
);

CREATE TABLE publish_job (
    id                     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id                uuid NOT NULL REFERENCES site(id) ON DELETE CASCADE,
    map_version_id         uuid NOT NULL REFERENCES map_version(id),
    state                  text NOT NULL DEFAULT 'QUEUED',
    -- QUEUED|QUIESCING|PUBLISHING|VERIFYING|ACTIVE|FAILED|ROLLING_BACK|ROLLED_BACK|SUPERSEDED
    strategy               text NOT NULL DEFAULT 'immediate',  -- immediate|static_window
    requested_by           uuid NOT NULL REFERENCES users(id),
    approved_by            uuid REFERENCES users(id),
    quiesce_started_at     timestamptz,
    kernel_put_at          timestamptz,
    verify_result          jsonb,
    rollback_to_version_id uuid REFERENCES map_version(id),
    error                  text,
    created_at             timestamptz NOT NULL DEFAULT now(),
    updated_at             timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ix_publish_job_state ON publish_job (site_id, state);

CREATE TABLE map_asset (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    map_id     uuid NOT NULL REFERENCES map(id) ON DELETE CASCADE,
    kind       text NOT NULL,                        -- image|dxf|other
    file_path  text NOT NULL,
    transform  jsonb NOT NULL DEFAULT '{}'::jsonb,   -- 底图配准变换
    created_at timestamptz NOT NULL DEFAULT now()
);

-- ============ 订单账本（kernel 不持久化订单） ============
CREATE TABLE order_ledger (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id     uuid NOT NULL REFERENCES site(id) ON DELETE CASCADE,
    kernel_name text NOT NULL UNIQUE,                -- kernel 侧订单名
    kind        text NOT NULL,                       -- transport|sequence
    payload     jsonb NOT NULL,
    state       text NOT NULL DEFAULT 'CREATED',
    -- CREATED|DISPATCHABLE|DISPATCHED|FINISHED|WITHDRAWN|FAILED|RECONCILING
    created_by  uuid REFERENCES users(id),
    created_at  timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz
);
CREATE INDEX ix_order_ledger_state ON order_ledger (site_id, state);

CREATE TABLE order_event (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    site_id     uuid NOT NULL REFERENCES site(id) ON DELETE CASCADE,
    order_id    uuid NOT NULL REFERENCES order_ledger(id) ON DELETE CASCADE,
    seq         int  NOT NULL,
    event_type  text NOT NULL,
    payload     jsonb NOT NULL DEFAULT '{}'::jsonb,
    occurred_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (order_id, seq)
);

CREATE TABLE order_template (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id    uuid NOT NULL REFERENCES site(id) ON DELETE CASCADE,
    name       text NOT NULL,
    payload    jsonb NOT NULL,
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (site_id, name)
);

-- ============ 告警 / 审计 ============
CREATE TABLE alarm (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id     uuid NOT NULL REFERENCES site(id) ON DELETE CASCADE,
    severity    text NOT NULL DEFAULT 'warning',     -- info|warning|critical
    source      text NOT NULL,                       -- kernel|bff|agent|bridge
    code        text NOT NULL,
    title       text NOT NULL,
    detail      jsonb NOT NULL DEFAULT '{}'::jsonb,
    status      text NOT NULL DEFAULT 'open',        -- open|acked|resolved
    acked_by    uuid REFERENCES users(id),
    acked_at    timestamptz,
    created_at  timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz
);
CREATE INDEX ix_alarm_status ON alarm (site_id, status);

CREATE TABLE audit_log (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    site_id     uuid NOT NULL REFERENCES site(id) ON DELETE CASCADE,
    actor       uuid REFERENCES users(id),
    action      text NOT NULL,
    target_type text NOT NULL,
    target_id   text NOT NULL,
    before      jsonb,
    after       jsonb,
    reason      text NOT NULL DEFAULT '',
    ip          text,
    ok          boolean NOT NULL DEFAULT true,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ix_audit_log_time ON audit_log (site_id, created_at DESC);

-- ============ 系统 ============
CREATE TABLE kernel_profile (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id        uuid NOT NULL UNIQUE REFERENCES site(id) ON DELETE CASCADE,
    properties     jsonb NOT NULL DEFAULT '{}'::jsonb,   -- kernel 配置模板
    adapter_config jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE adapter_registry (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id    uuid NOT NULL REFERENCES site(id) ON DELETE CASCADE,
    adapter_id text NOT NULL,
    name       text NOT NULL DEFAULT '',
    enabled    boolean NOT NULL DEFAULT true,
    config     jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (site_id, adapter_id)
);

-- ============ 站点同步（现场→中心，断网不丢） ============
CREATE TABLE sync_outbox (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    site_id    uuid NOT NULL REFERENCES site(id) ON DELETE CASCADE,
    seq        bigint NOT NULL,
    type       text NOT NULL,                        -- heartbeat|stats|alarm|audit
    payload    jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    sent_at    timestamptz,
    UNIQUE (site_id, seq)
);
CREATE INDEX ix_sync_outbox_pending ON sync_outbox (site_id, sent_at) WHERE sent_at IS NULL;

CREATE TABLE sync_checkpoint (
    site_id    uuid PRIMARY KEY REFERENCES site(id) ON DELETE CASCADE,
    last_seq   bigint NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now()
);
"""

DOWNGRADE_SQL = """
DROP TABLE IF EXISTS sync_checkpoint;
DROP TABLE IF EXISTS sync_outbox;
DROP TABLE IF EXISTS adapter_registry;
DROP TABLE IF EXISTS kernel_profile;
DROP TABLE IF EXISTS audit_log;
DROP TABLE IF EXISTS alarm;
DROP TABLE IF EXISTS order_template;
DROP TABLE IF EXISTS order_event;
DROP TABLE IF EXISTS order_ledger;
DROP TABLE IF EXISTS map_asset;
DROP TABLE IF EXISTS publish_job;
DROP TABLE IF EXISTS map_version;
DROP TABLE IF EXISTS map_draft;
DROP TABLE IF EXISTS map;
DROP TABLE IF EXISTS approval_request;
DROP TABLE IF EXISTS approval_policy;
DROP TABLE IF EXISTS user_site_scope;
DROP TABLE IF EXISTS role_permission;
DROP TABLE IF EXISTS user_role;
DROP TABLE IF EXISTS permission;
DROP TABLE IF EXISTS role;
DROP TABLE IF EXISTS users;
DROP TABLE IF EXISTS site_credential;
DROP TABLE IF EXISTS site;
"""


def _iter_statements(sql: str):
    """把多语句 DDL 拆成单条执行。

    原因：asyncpg 的 prepared statement 不允许一次多条命令
    （否则报 "cannot insert multiple commands into a prepared statement"）。
    本迁移的 DDL 不含函数体/字符串内分号，按 ';' 拆分是安全的。
    """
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
