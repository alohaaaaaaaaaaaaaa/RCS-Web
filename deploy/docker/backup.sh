#!/bin/sh
# Automated-capable backup: PostgreSQL + MinIO data volume.
# Usage: ./backup.sh [output-dir]
# Env:
#   BACKUP_ROOT             default ./backups
#   BACKUP_RETENTION_DAYS   default 14
#   BACKUP_REMOTE           optional rsync target, e.g. nas:/backups/rcs
#   BACKUP_ALERT_WEBHOOK    optional POST URL for failure alerts
set -eu
umask 077

cd "$(dirname "$0")"
STAMP=$(date +%Y%m%d-%H%M%S)
BACKUP_ROOT=${BACKUP_ROOT:-backups}
OUT_DIR="${1:-$BACKUP_ROOT/$STAMP}"
mkdir -p "$OUT_DIR"
OUT_ABS=$(cd "$OUT_DIR" && pwd)

LOCK="${TMPDIR:-/tmp}/rcs-web-backup.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  echo "[backup] another backup is already running" >&2
  exit 1
fi

ALERT_WEBHOOK=${BACKUP_ALERT_WEBHOOK:-}
alert() {
  [ -n "$ALERT_WEBHOOK" ] || return 0
  curl -fsS -m 10 -X POST "$ALERT_WEBHOOK" \
    -H 'Content-Type: application/json' \
    --data "{\"text\":\"RCS-Web backup failed: $1\"}" >/dev/null 2>&1 || true
}

cleanup() {
  code=$?
  rmdir "$LOCK" 2>/dev/null || true
  if [ "$code" -ne 0 ]; then
    alert "exit=$code on $(hostname)"
  fi
}
trap cleanup EXIT INT TERM

COMPOSE_FILES="-f docker-compose.yml"
if [ -f mqtt-secure/passwd ] && [ -f mqtt-secure/certs/server.key ]; then
  COMPOSE_FILES="$COMPOSE_FILES -f docker-compose.mqtt-secure.yml"
fi
if [ "${MINIO_TLS:-false}" = "true" ] || [ -f minio-tls/certs/ca.crt ]; then
  COMPOSE_FILES="$COMPOSE_FILES -f docker-compose.minio-tls.yml"
fi

compose() {
  # shellcheck disable=SC2086
  docker compose $COMPOSE_FILES "$@"
}

COMPOSE_PROJECT=$(compose config --format json 2>/dev/null \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])')
MINIO_VOLUME="${MINIO_VOLUME:-${COMPOSE_PROJECT}_miniodata}"
KERNEL_VOLUME="${KERNEL_VOLUME:-${COMPOSE_PROJECT}_kerneldata}"
MQTT_VOLUME="${MQTT_VOLUME:-${COMPOSE_PROJECT}_mqttdata}"
DB_USER="${POSTGRES_USER:-opentcs}"
DB_NAME="${POSTGRES_DB:-opentcs}"

echo "[backup] postgres -> $OUT_DIR/opentcs.dump"
compose exec -T db pg_dump -U "$DB_USER" -d "$DB_NAME" -Fc > "$OUT_DIR/opentcs.dump"

echo "[backup] minio volume $MINIO_VOLUME -> $OUT_DIR/minio-data.tar.gz"
for pair in "$MINIO_VOLUME minio-data.tar.gz" "$KERNEL_VOLUME kernel-data.tar.gz" "$MQTT_VOLUME mqtt-data.tar.gz"; do
  set -- $pair
  echo "[backup] volume $1 -> $OUT_DIR/$2"
  docker run --rm \
    -v "$1":/data:ro \
    -v "$OUT_ABS":/backup:rw \
    postgres:16-alpine \
    tar czf "/backup/$2" -C /data .
done

cat > "$OUT_DIR/metadata.txt" <<EOF
created_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)
host=$(hostname)
database=$DB_NAME
postgres_user=$DB_USER
minio_volume=$MINIO_VOLUME
kernel_volume=$KERNEL_VOLUME
mqtt_volume=$MQTT_VOLUME
compose_files=$COMPOSE_FILES
EOF

if command -v sha256sum >/dev/null 2>&1; then
  ( cd "$OUT_DIR" && sha256sum opentcs.dump minio-data.tar.gz kernel-data.tar.gz mqtt-data.tar.gz > SHA256SUMS )
else
  ( cd "$OUT_DIR" && shasum -a 256 opentcs.dump minio-data.tar.gz kernel-data.tar.gz mqtt-data.tar.gz > SHA256SUMS )
fi
( cd "$OUT_DIR" && sha256sum -c SHA256SUMS >/dev/null 2>&1 || shasum -a 256 -c SHA256SUMS >/dev/null )
chmod 600 "$OUT_DIR/opentcs.dump" "$OUT_DIR/minio-data.tar.gz" "$OUT_DIR/kernel-data.tar.gz" "$OUT_DIR/mqtt-data.tar.gz" "$OUT_DIR/metadata.txt" "$OUT_DIR/SHA256SUMS"

if [ -n "${BACKUP_REMOTE:-}" ]; then
  command -v rsync >/dev/null 2>&1 || { echo "[backup] rsync missing" >&2; exit 1; }
  echo "[backup] offsite -> $BACKUP_REMOTE/$STAMP"
  rsync -a "$OUT_ABS/" "$BACKUP_REMOTE/$STAMP/"
fi

RETENTION=${BACKUP_RETENTION_DAYS:-14}
if [ "$RETENTION" -gt 0 ]; then
  find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type d -name '20*' -mtime +"$RETENTION" -exec rm -rf {} + 2>/dev/null || true
fi

echo "[backup] done: $OUT_DIR"
ls -lh "$OUT_DIR"
