#!/bin/sh
# Capture the current demo data as the scheduled reset baseline.
# Usage: ./demo-snapshot.sh [--force]
# Stop public traffic until the snapshot is complete; this is a one-time operation.
set -eu
cd "$(dirname "$0")"
. ./demo/lib.sh

SNAP_DIR="${DEMO_SNAPSHOT_DIR:-$PWD/demo-snapshots/baseline}"
FORCE=0
[ "${1:-}" = "--force" ] && FORCE=1

if [ -f "$SNAP_DIR/opentcs.dump" ] && [ "$FORCE" -ne 1 ]; then
  echo "[snapshot] baseline already exists: $SNAP_DIR"
  echo "[snapshot] use --force to replace it"
  exit 1
fi

LOCK="${TMPDIR:-/tmp}/rcs-demo-snapshot.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  echo "[snapshot] another snapshot is running" >&2
  exit 1
fi
cleanup() {
  code=$?
  rmdir "$LOCK" 2>/dev/null || true
  if [ "$code" -ne 0 ]; then
    compose up -d >/dev/null 2>&1 || true
    echo "[snapshot] failed; stack restart attempted" >&2
  fi
}
trap cleanup EXIT INT TERM

PROJECT=$(demo_project)
MINIO_VOLUME="${PROJECT}_miniodata"
KERNEL_VOLUME="${PROJECT}_kerneldata"
MQTT_VOLUME="${PROJECT}_mqttdata"
if [ -z "${MINIO_BUCKET:-}" ] && [ -f .env ]; then
  MINIO_BUCKET=$(sed -n 's/^MINIO_BUCKET=//p' .env | tail -1)
fi
MINIO_BUCKET="${MINIO_BUCKET:-rcs-assets}"
DB_USER="${POSTGRES_USER:-opentcs}"
DB_NAME="${POSTGRES_DB:-opentcs}"
TMP="$SNAP_DIR.tmp.$$"

echo "[snapshot] stopping writers"
compose stop backend center kernel vda-sim minio mqtt >/dev/null

mkdir -p "$TMP"
echo "[snapshot] postgres"
compose exec -T db pg_dump -U "$DB_USER" -d "$DB_NAME" -Fc > "$TMP/opentcs.dump"

echo "[snapshot] minio assets"
docker run --rm \
  -v "$MINIO_VOLUME":/data:ro \
  -v "$TMP":/backup \
  -e MINIO_BUCKET="$MINIO_BUCKET" \
  postgres:16-alpine \
  sh -c 'tar czf /backup/minio-data.tar.gz -C /data "$MINIO_BUCKET"'

echo "[snapshot] kernel volume"
docker run --rm \
  -v "$KERNEL_VOLUME":/data:ro \
  -v "$TMP":/backup \
  postgres:16-alpine \
  tar czf /backup/kernel-data.tar.gz -C /data .

echo "[snapshot] mqtt volume"
docker run --rm \
  -v "$MQTT_VOLUME":/data:ro \
  -v "$TMP":/backup \
  postgres:16-alpine \
  tar czf /backup/mqtt-data.tar.gz -C /data .

cat > "$TMP/metadata.txt" <<META
created_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)
project=$PROJECT
database=$DB_NAME
minio_volume=$MINIO_VOLUME
kernel_volume=$KERNEL_VOLUME
mqtt_volume=$MQTT_VOLUME
META

( cd "$TMP" && demo_checksum opentcs.dump minio-data.tar.gz kernel-data.tar.gz mqtt-data.tar.gz > SHA256SUMS )
chmod 600 "$TMP"/*
# 安全切换：先把旧基线挪到 .prev，新的就位后再删旧的；中途失败可回滚
PREV="$SNAP_DIR.prev.$$"
if [ -d "$SNAP_DIR" ]; then mv "$SNAP_DIR" "$PREV"; fi
if mv "$TMP" "$SNAP_DIR"; then
  rm -rf "$PREV"
else
  [ -d "$PREV" ] && mv "$PREV" "$SNAP_DIR"
  echo "[snapshot] switch failed; previous baseline restored" >&2
  exit 1
fi

echo "[snapshot] restarting stack"
compose up -d >/dev/null

echo "[snapshot] ready: $SNAP_DIR"
ls -lh "$SNAP_DIR"
