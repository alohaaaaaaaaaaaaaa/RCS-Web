"""basemap assets stored in MinIO

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-06
"""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

UPGRADE_SQL = """
-- 0001 里已有一个很早的 map_asset 雏形表（file_path/transform），未被使用。
-- 先把它改名保留，给新的内容寻址资产表让位。
ALTER TABLE IF EXISTS map_asset RENAME TO map_asset_legacy;
DROP TABLE IF EXISTS map_asset_ref;

CREATE TABLE map_asset (
    id uuid PRIMARY KEY,
    sha256 varchar(64) NOT NULL UNIQUE,
    mime varchar(64) NOT NULL,
    width integer NOT NULL,
    height integer NOT NULL,
    size_bytes bigint NOT NULL,
    storage_key varchar(512) NOT NULL,
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE map_asset_ref (
    id uuid PRIMARY KEY,
    asset_id uuid NOT NULL REFERENCES map_asset(id) ON DELETE CASCADE,
    map_id uuid NOT NULL REFERENCES map(id) ON DELETE CASCADE,
    draft_id uuid NOT NULL REFERENCES map_draft(id) ON DELETE CASCADE,
    kind varchar(32) NOT NULL DEFAULT 'basemap',
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_map_asset_ref_asset_draft_kind UNIQUE (asset_id, draft_id, kind)
);

CREATE INDEX ix_map_asset_ref_map ON map_asset_ref (map_id);
"""

DOWNGRADE_SQL = """
DROP TABLE IF EXISTS map_asset_ref;
DROP TABLE IF EXISTS map_asset;
ALTER TABLE IF EXISTS map_asset_legacy RENAME TO map_asset;
"""


def _execute_many(sql: str) -> None:
    for statement in (part.strip() for part in sql.split(";")):
        if statement:
            op.execute(statement)


def upgrade() -> None:
    _execute_many(UPGRADE_SQL)


def downgrade() -> None:
    _execute_many(DOWNGRADE_SQL)
