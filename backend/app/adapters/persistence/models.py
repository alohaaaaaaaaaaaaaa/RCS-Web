"""持久层 ORM 模型（SQLAlchemy 2.0，对齐 Alembic 最新版本）。

生产使用 PostgreSQL 的 JSONB 和 bigint identity，SQLite 使用兼容的 JSON 和 INTEGER 主键。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Connection,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    inspect,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

_JSON = JSON().with_variant(JSONB(), "postgresql")
_IDENTITY_TYPE = BigInteger().with_variant(Integer(), "sqlite")


class Base(DeclarativeBase):
    pass


def ensure_sqlite_order_columns(conn: Connection) -> None:
    """SQLite uses create_all instead of Alembic, which leaves old columns unchanged."""
    if conn.dialect.name != "sqlite":
        return
    existing = {column["name"] for column in inspect(conn).get_columns("order_ledger")}
    for column in ("requested_vehicle", "processing_vehicle"):
        if column not in existing:
            conn.exec_driver_sql(f"ALTER TABLE order_ledger ADD COLUMN {column} VARCHAR")
    if "execution_seen_at" not in existing:
        conn.exec_driver_sql("ALTER TABLE order_ledger ADD COLUMN execution_seen_at DATETIME")
    if "conflicting_vehicles" not in existing:
        conn.exec_driver_sql("ALTER TABLE order_ledger ADD COLUMN conflicting_vehicles JSON")
    for column in ("recovery_revision", "replay_id"):
        if column not in existing:
            conn.exec_driver_sql(f"ALTER TABLE order_ledger ADD COLUMN {column} CHAR(32)")


def uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, primary_key=True, default=uuid.uuid4)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def now_col() -> Mapped[datetime]:
    # Python 侧默认值：兼容 SQLite(测试) 与 PostgreSQL(生产)
    return mapped_column(DateTime(timezone=True), default=_utcnow)


def updated_col() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class Site(Base):
    __tablename__ = "site"

    id: Mapped[uuid.UUID] = uuid_pk()
    code: Mapped[str] = mapped_column(Text, unique=True)
    name: Mapped[str] = mapped_column(Text)
    timezone: Mapped[str] = mapped_column(Text, default="Asia/Shanghai")
    status: Mapped[str] = mapped_column(Text, default="pending")
    agent_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = now_col()
    updated_at: Mapped[datetime] = updated_col()


class Map(Base):
    __tablename__ = "map"
    __table_args__ = (UniqueConstraint("site_id", "code"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    site_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("site.id", ondelete="CASCADE"))
    code: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    floor: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(Text, default="draft")  # draft|active|archived
    # 内置地图模板：可编辑、可作为新图来源，但不可删除
    is_template: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = now_col()
    updated_at: Mapped[datetime] = updated_col()


class MapDraft(Base):
    __tablename__ = "map_draft"
    __table_args__ = (UniqueConstraint("map_id", "revision"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    map_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("map.id", ondelete="CASCADE"))
    revision: Mapped[int] = mapped_column(Integer)
    payload: Mapped[dict[str, Any]] = mapped_column(_JSON)  # 编辑器超集模型
    editor_meta: Mapped[dict[str, Any]] = mapped_column(_JSON, default=dict)
    state: Mapped[str] = mapped_column(Text, default="EDITING")
    # EDITING|SUBMITTED|APPROVED|PUBLISHED|REJECTED
    locked_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    lock_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    # 乐观锁版本号（ADR-008）：保存携带 expected_lock_version，不匹配 409
    lock_version: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = now_col()
    updated_at: Mapped[datetime] = updated_col()


class MapAsset(Base):
    """底图等二进制资产的元数据；内容在 MinIO，不在 JSONB 里。"""

    __tablename__ = "map_asset"

    id: Mapped[uuid.UUID] = uuid_pk()
    sha256: Mapped[str] = mapped_column(String(64), unique=True)
    mime: Mapped[str] = mapped_column(String(64))
    width: Mapped[int] = mapped_column(Integer)
    height: Mapped[int] = mapped_column(Integer)
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    storage_key: Mapped[str] = mapped_column(String(512))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id"), nullable=True
    )
    created_at: Mapped[datetime] = now_col()


class MapAssetRef(Base):
    """草稿对资产的引用；图片本体只存一份，删除草稿由 FK 清理。"""

    __tablename__ = "map_asset_ref"
    __table_args__ = (
        UniqueConstraint("asset_id", "draft_id", "kind"),
        Index("ix_map_asset_ref_map", "map_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("map_asset.id", ondelete="CASCADE")
    )
    map_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("map.id", ondelete="CASCADE"))
    draft_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("map_draft.id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(String(32), default="basemap")
    created_at: Mapped[datetime] = now_col()


class MapVersion(Base):
    __tablename__ = "map_version"
    __table_args__ = (UniqueConstraint("map_id", "revision"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    map_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("map.id", ondelete="CASCADE"))
    revision: Mapped[int] = mapped_column(Integer)
    payload: Mapped[dict[str, Any]] = mapped_column(_JSON)  # 编译后的 kernel PlantModel 结构
    sha256: Mapped[str] = mapped_column(Text)
    precheck: Mapped[dict[str, Any]] = mapped_column(_JSON, default=dict)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = now_col()


PUBLISH_STATES = (
    "QUEUED",
    "QUIESCING",
    "PUBLISHING",
    "VERIFYING",
    "ACTIVE",
    "FAILED",
    "ROLLING_BACK",
    "ROLLED_BACK",
    "SUPERSEDED",
)


class PublishJob(Base):
    __tablename__ = "publish_job"
    __table_args__ = (
        Index("ix_publish_job_state", "site_id", "state"),
        Index("ix_publish_job_lease", "state", "lease_expires_at"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    site_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("site.id", ondelete="CASCADE"))
    map_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("map_version.id"))
    state: Mapped[str] = mapped_column(Text, default="QUEUED")
    strategy: Mapped[str] = mapped_column(Text, default="static_window")
    requested_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    approved_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    quiesce_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    kernel_put_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    verify_result: Mapped[dict[str, Any] | None] = mapped_column(_JSON, nullable=True)
    # 发布前从内核读回的模型快照：首次发布没有上一 ACTIVE 版本时用于回滚
    pre_publish_model: Mapped[dict[str, Any] | None] = mapped_column(_JSON, nullable=True)
    rollback_to_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("map_version.id"), nullable=True
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 持久化任务队列：租约（多实例防重复执行 + 崩溃恢复）
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = now_col()
    updated_at: Mapped[datetime] = updated_col()


class RefreshToken(Base):
    """刷新令牌（轮换 + 重放检测；只存哈希）。"""

    __tablename__ = "refresh_token"
    __table_args__ = (Index("ix_refresh_token_user", "user_id"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    replaced_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = now_col()


class OrderLedger(Base):
    """订单账本：kernel 不持久化订单，真相在此（蓝图 §6.2）。"""

    __tablename__ = "order_ledger"
    __table_args__ = (
        Index("ix_order_ledger_state", "site_id", "state"),
        Index(
            "ix_order_ledger_idem",
            "site_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
            sqlite_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    site_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("site.id", ondelete="CASCADE"))
    kernel_name: Mapped[str] = mapped_column(Text, unique=True)
    # 空串代表自动选车，NULL 代表迁移前的老记录。
    requested_vehicle: Mapped[str | None] = mapped_column(String, nullable=True)
    # 内核确认的实际执行车辆，不能用请求或预选车辆推断。
    processing_vehicle: Mapped[str | None] = mapped_column(String, nullable=True)
    # Even a status-only execution snapshot rules out replay after a restart.
    execution_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Keep the first vehicle for history, but never lose a conflicting observation.
    conflicting_vehicles: Mapped[list[str] | None] = mapped_column(_JSON)
    # Recovery dialogs cover one exact ledger revision, including new vehicle evidence.
    recovery_revision: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, default=uuid.uuid4, onupdate=uuid.uuid4,
    )
    # Only manual replays need an instance marker to reject delayed events of the old run.
    replay_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # 幂等键（ADR-015）：site 内唯一，可空；重复请求返回同一订单
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    kind: Mapped[str] = mapped_column(Text, default="transport")  # transport|sequence
    payload: Mapped[dict[str, Any]] = mapped_column(_JSON)
    state: Mapped[str] = mapped_column(Text, default="CREATED")
    # CREATED|DISPATCHABLE|DISPATCHED|FINISHED|WITHDRAWN|FAILED|RECONCILING|WITHDRAWING
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = now_col()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OrderEvent(Base):
    """订单事件（append-only，恢复与回放依据）。"""

    __tablename__ = "order_event"
    __table_args__ = (
        UniqueConstraint("order_id", "seq"),
        Index("uq_event_delivery", "site_id", "delivery_cursor", unique=True),
        Index(
            "ix_event_pending",
            "site_id",
            "id",
            postgresql_where=text("delivery_cursor IS NULL"),
            sqlite_where=text("delivery_cursor IS NULL"),
        ),
    )

    # 补拉游标在事务提交可见后分配，event.id 仍是 webhook 的去重标识。
    delivery_cursor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    id: Mapped[int] = mapped_column(_IDENTITY_TYPE, Identity(always=True), primary_key=True)
    site_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("site.id", ondelete="CASCADE"))
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("order_ledger.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(Integer)
    event_type: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(_JSON, default=dict)
    occurred_at: Mapped[datetime] = now_col()


class OrderTemplate(Base):
    """订单模板（M3）：把常用目的地组合存起来，批量套用。"""

    __tablename__ = "order_template"
    __table_args__ = (UniqueConstraint("site_id", "name"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    site_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("site.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(_JSON)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = now_col()


class Alarm(Base):
    """告警（M3 告警中心）：kernel/BFF/agent/bridge 各来源统一汇聚。"""

    __tablename__ = "alarm"
    __table_args__ = (
        Index("ix_alarm_status", "site_id", "status"),
        Index("ix_alarm_dedup", "site_id", "source", "code", "dedup_key"),
        Index(
            "uq_alarm_open_dedup",
            "site_id",
            "source",
            "code",
            "dedup_key",
            unique=True,
            postgresql_where=text("status IN ('open', 'acked')"),
            sqlite_where=text("status IN ('open', 'acked')"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    site_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("site.id", ondelete="CASCADE"))
    severity: Mapped[str] = mapped_column(Text, default="warning")  # info|warning|critical
    source: Mapped[str] = mapped_column(Text)  # kernel|bff|agent|bridge
    code: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    detail: Mapped[dict[str, Any]] = mapped_column(_JSON, default=dict)
    # 去重键独立成列：可索引、可做唯一约束（JSON 里的 key 既扫全表也拦不住并发重复）
    dedup_key: Mapped[str] = mapped_column(String, default="", server_default="")
    status: Mapped[str] = mapped_column(Text, default="open")  # open|acked|resolved
    acked_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = now_col()
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_log_time", "site_id", text("created_at DESC")),)

    id: Mapped[int] = mapped_column(_IDENTITY_TYPE, Identity(always=True), primary_key=True)
    site_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("site.id", ondelete="CASCADE"))
    actor: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    action: Mapped[str] = mapped_column(Text)
    target_type: Mapped[str] = mapped_column(Text)
    target_id: Mapped[str] = mapped_column(Text)
    before: Mapped[dict[str, Any] | None] = mapped_column(_JSON, nullable=True)
    after: Mapped[dict[str, Any] | None] = mapped_column(_JSON, nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    ip: Mapped[str | None] = mapped_column(Text, nullable=True)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = now_col()


class ApprovalRequest(Base):
    __tablename__ = "approval_request"
    __table_args__ = (Index("ix_approval_request_status", "status", "site_id"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    site_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("site.id", ondelete="CASCADE"))
    action: Mapped[str] = mapped_column(Text)
    target_type: Mapped[str] = mapped_column(Text)
    target_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    payload: Mapped[dict[str, Any]] = mapped_column(_JSON, default=dict)
    status: Mapped[str] = mapped_column(Text, default="pending")
    # pending|approved|rejected|expired
    requested_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    decided_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id"), nullable=True
    )
    reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = now_col()
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SyncOutbox(Base):
    """现场→中心上行队列（断网不丢）。"""

    __tablename__ = "sync_outbox"
    __table_args__ = (
        UniqueConstraint("site_id", "seq"),
        Index(
            "ix_sync_outbox_pending",
            "site_id",
            "sent_at",
            postgresql_where=text("sent_at IS NULL"),
            sqlite_where=text("sent_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(_IDENTITY_TYPE, Identity(always=True), primary_key=True)
    site_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("site.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(BigInteger)
    type: Mapped[str] = mapped_column(Text)  # heartbeat|stats|alarm|audit
    payload: Mapped[dict[str, Any]] = mapped_column(_JSON, default=dict)
    created_at: Mapped[datetime] = now_col()
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SyncCheckpoint(Base):
    __tablename__ = "sync_checkpoint"

    site_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("site.id", ondelete="CASCADE"), primary_key=True
    )
    last_seq: Mapped[int] = mapped_column(BigInteger, default=0)
    updated_at: Mapped[datetime] = updated_col()


class User(Base):
    """用户（M1 登录 / M4 RBAC）。"""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = uuid_pk()
    username: Mapped[str] = mapped_column(Text, unique=True)
    display_name: Mapped[str] = mapped_column(Text, default="")
    password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    email: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(Text, default="active")
    sso_sub: Mapped[str | None] = mapped_column(Text, nullable=True)
    editor_mode: Mapped[str] = mapped_column(String, default="simple")
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = now_col()


class Role(Base):
    __tablename__ = "role"

    id: Mapped[uuid.UUID] = uuid_pk()
    code: Mapped[str] = mapped_column(Text, unique=True)
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text, default="")


class Permission(Base):
    __tablename__ = "permission"

    code: Mapped[str] = mapped_column(Text, primary_key=True)  # 例: map:publish
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text, default="")


class UserRole(Base):
    __tablename__ = "user_role"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    role_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("role.id", ondelete="CASCADE"), primary_key=True
    )


class RolePermission(Base):
    __tablename__ = "role_permission"

    role_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("role.id", ondelete="CASCADE"), primary_key=True
    )
    permission_code: Mapped[str] = mapped_column(
        ForeignKey("permission.code", ondelete="CASCADE"), primary_key=True
    )


class UserSiteScope(Base):
    __tablename__ = "user_site_scope"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    site_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("site.id", ondelete="CASCADE"), primary_key=True
    )
    scope_type: Mapped[str] = mapped_column(Text, default="site")
