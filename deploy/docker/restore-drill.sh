#!/bin/sh
# Non-destructive restore drill: restores the dump into a throwaway Postgres
# container and extracts the MinIO tar into a throwaway volume.
# Usage: ./restore-drill.sh <backup-dir>
set -eu

if [ "${1:-}" = "" ]; then
  echo "usage: $0 <backup-dir>" >&2
  exit 2
fi
BACKUP_DIR=$(cd "$1" && pwd)
COMPOSE_DIR=$(cd "$(dirname "$0")" && pwd)
if [ -f "$BACKUP_DIR/SHA256SUMS" ]; then
  ( cd "$BACKUP_DIR" && { sha256sum -c SHA256SUMS 2>/dev/null || shasum -a 256 -c SHA256SUMS; } ) \
    || { echo "[drill] SHA256SUMS 校验失败" >&2; exit 1; }
fi
NAME="rcs-restore-drill-$$"
VOLUME="rcs-restore-drill-data-$$"
PASSWORD="drill-$$"

cleanup() {
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  docker volume rm "$VOLUME" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

docker volume create "$VOLUME" >/dev/null
docker run -d --name "$NAME" \
  -e POSTGRES_PASSWORD="$PASSWORD" \
  -e POSTGRES_DB=opentcs \
  -v "$BACKUP_DIR":/backup:ro \
  postgres:16-alpine >/dev/null

echo "[drill] waiting for postgres"
for _ in $(seq 1 30); do
  if docker exec "$NAME" pg_isready -U postgres -d opentcs >/dev/null 2>&1; then break; fi
  sleep 1
done

echo "[drill] restoring database"
docker exec -i "$NAME" pg_restore -U postgres -d opentcs --no-owner < "$BACKUP_DIR/opentcs.dump"
docker exec "$NAME" psql -U postgres -d opentcs -c \
  "select 'maps', count(*) from map union all select 'drafts', count(*) from map_draft union all select 'assets', count(*) from map_asset;"

echo "[drill] extracting MinIO volume"
docker run --rm \
  -v "$VOLUME":/data \
  -v "$BACKUP_DIR":/backup:ro \
  postgres:16-alpine \
  sh -c 'tar xzf /backup/minio-data.tar.gz -C /data && find /data -type f | wc -l' \
  | xargs -I{} echo "[drill] minio files: {}"

echo "[drill] restore drill OK (throwaway containers will be removed)"
