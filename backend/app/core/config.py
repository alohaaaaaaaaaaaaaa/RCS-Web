"""应用配置（环境变量驱动，全部经 pydantic-settings）。"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    mode: str = "site"  # site | center
    app_name: str = "rcs-web"
    debug: bool = False
    log_level: str = "INFO"

    secret_key: str = "dev-secret-change-me"

    database_url: str = "postgresql+asyncpg://opentcs:opentcs@localhost:5432/opentcs"
    redis_url: str = "redis://localhost:6379/0"
    # 多实例启用 Redis 限速时，Redis 是必需依赖。
    redis_required: bool = False
    login_rate_limit_redis: bool = False
    # 逗号分隔。默认不信任转发头，浏览器仅允许同源。
    trusted_proxies: str = ""
    cors_origins: str = ""

    # kernel（site 模式必配）
    kernel_base_url: str = "http://localhost:55200/v1"
    kernel_api_key: str = ""
    rcs_admission_port: int = Field(default=55201, ge=1, le=65535)

    # VDA5050：后端以只读 MQTT 客户端旁听车辆上报，用于发现待接入的车
    vda_mqtt_host: str = "mqtt"
    vda_mqtt_port: int = 1883
    vda_mqtt_secure: bool = False
    vda_mqtt_username: str = ""
    vda_mqtt_password: str = ""
    vda_mqtt_ca_cert: str = ""
    vda_mqtt_client_cert: str = ""
    vda_mqtt_client_key: str = ""
    vda_interface_name: str = "uagv"
    vda_discovery_enabled: bool = True
    mqtt_required: bool = False

    site_id: str = "site-001"
    site_timezone: str = "Asia/Shanghai"

    # 开发模式：自动建表（仅 SQLite 本地开发用；生产走 Alembic 迁移）
    db_autocreate: bool = False

    # 桥接适配器共享密钥（空 = 关闭所有桥接端点）
    bridge_token: str = ""

    # 地图发布审批默认关闭。开启后，发布申请需由另一位有 map:publish 权限的用户审批。
    require_publish_approval: bool = False

    # 多现场：现场上报中心（site 模式）与中心接收（center 模式）
    center_url: str = ""  # 例 http://center:8000（生产 https://center:8443 + mTLS）
    agent_token: str = "dev-agent-token"
    heartbeat_interval_s: int = 30
    site_online_window_s: int = 90
    # mTLS：现场侧客户端证书（中心校验我们），CA 校验中心
    agent_tls_cert: str = ""
    agent_tls_key: str = ""
    agent_tls_ca: str = ""

    # 订单事件同步（订阅 kernel SSE 实时收敛账本）
    enable_order_sync: bool = True
    # 订单状态变化 webhook；每项 "url|secret"，多个用逗号分隔；为空则不发送
    order_webhooks: str = ""
    # 自动同步已有订单的确定状态。auto_apply 允许额外认领仅在内核存在的订单。
    reconcile_interval_s: int = Field(default=300, ge=1)
    reconcile_auto_apply: bool = False
    # 订单滞留检测（kernel watchdog 不管断连滞留 → BFF 侧兜底）
    order_watchdog_interval_s: int = 60
    order_stall_threshold_s: int = 300
    order_stall_auto_withdraw: bool = False

    access_token_ttl_min: int = 15
    refresh_token_ttl_days: int = 7

    # 首次初始化令牌（留空时关闭 /auth/bootstrap，已初始化实例不受影响）
    bootstrap_token: str = ""

    # 底图资产：MinIO / S3 兼容对象存储
    minio_endpoint: str = "minio:9000"
    minio_access_key: str = "rcs-app"
    minio_secret_key: str = "rcs-app-secret"
    minio_bucket: str = "rcs-assets"
    minio_secure: bool = False
    minio_ca_cert: str = ""
    minio_region: str = ""
    minio_required: bool = False
    basemap_max_bytes: int = 20 * 1024 * 1024
    # 无引用的底图资产回收（保守窗口，避免与正在保存的草稿竞争）
    asset_gc_enabled: bool = True
    asset_gc_interval_s: int = 6 * 3600
    asset_gc_orphan_age_hours: int = 168

    # 单进程部署：BFF 直接托管前端构建产物（生产可换成 nginx/CDN）
    serve_static: bool = True
    web_dist: str = ""  # 默认 <repo>/web/dist


@lru_cache
def get_settings() -> Settings:
    return Settings()
