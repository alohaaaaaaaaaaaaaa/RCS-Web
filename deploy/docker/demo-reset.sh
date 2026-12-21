#!/bin/sh
# Restore the demo to its captured baseline. Intended for a daily systemd timer.
# All edits to maps, vehicles, orders, users, audits, kernel state and assets are lost.
set -eu
cd "$(dirname "$0")"
. ./demo/lib.sh
grep -qx 'RCS_DEMO=true' .env || { echo "[reset] requires RCS_DEMO=true" >&2; exit 1; }
export APP_PULL_POLICY=never

SNAP_DIR="${DEMO_SNAPSHOT_DIR:-$PWD/demo-snapshots/baseline}"
for f in opentcs.dump minio-data.tar.gz kernel-data.tar.gz mqtt-data.tar.gz SHA256SUMS; do
  [ -f "$SNAP_DIR/$f" ] || { echo "[reset] missing $SNAP_DIR/$f" >&2; exit 1; }
done

LOCK="${TMPDIR:-/tmp}/rcs-demo-reset.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  echo "[reset] another reset is running" >&2
  exit 1
fi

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
HEALTH_URL="${DEMO_HEALTH_URL:-http://127.0.0.1:8090/api/readyz}"

cleanup() {
  code=$?
  rmdir "$LOCK" 2>/dev/null || true
  if [ "$code" -ne 0 ]; then
    echo "[reset] failed; attempting to restart the stack" >&2
    compose up -d --no-build >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT INT TERM

echo "[reset] verifying baseline"
( cd "$SNAP_DIR" && demo_checksum -c SHA256SUMS >/dev/null )

echo "[reset] stopping services"
compose stop backend center kernel vda-sim minio mqtt web >/dev/null

echo "[reset] restoring postgres"
compose exec -T db psql -U "$DB_USER" -d postgres -v ON_ERROR_STOP=1 \
  -c "DROP DATABASE IF EXISTS $DB_NAME WITH (FORCE);" >/dev/null
compose exec -T db createdb -U "$DB_USER" -O "$DB_USER" "$DB_NAME"
compose exec -T db pg_restore -U "$DB_USER" -d "$DB_NAME" --no-owner < "$SNAP_DIR/opentcs.dump"

echo "[reset] restoring minio assets and kernel volume"
docker run --rm \
  -v "$MINIO_VOLUME":/data \
  -v "$SNAP_DIR":/snapshot:ro \
  -e MINIO_BUCKET="$MINIO_BUCKET" \
  postgres:16-alpine \
  sh -c 'rm -rf "/data/$MINIO_BUCKET"; mkdir -p "/data/$MINIO_BUCKET"; tar xzf /snapshot/minio-data.tar.gz -C /data'
docker run --rm \
  -v "$KERNEL_VOLUME":/data \
  -v "$SNAP_DIR":/snapshot:ro \
  postgres:16-alpine \
  sh -c 'find /data -mindepth 1 -maxdepth 1 -exec rm -rf {} +; tar xzf /snapshot/kernel-data.tar.gz -C /data'
docker run --rm \
  -v "$MQTT_VOLUME":/data \
  -v "$SNAP_DIR":/snapshot:ro \
  postgres:16-alpine \
  sh -c 'find /data -mindepth 1 -maxdepth 1 -exec rm -rf {} +; tar xzf /snapshot/mqtt-data.tar.gz -C /data'

echo "[reset] starting services"
compose up -d --no-build >/dev/null

echo "[reset] waiting for backend"
ok=0
for _ in $(seq 1 60); do
  if curl -fsS "$HEALTH_URL" >/dev/null 2>&1; then ok=1; break; fi
  sleep 2
done
[ "$ok" -eq 1 ] || { echo "[reset] backend did not become ready" >&2; exit 1; }

# openTCS keeps integration levels in memory, not in the restored kernel volume.
# Put the demo fleet back into dispatch after every reset.
echo "[reset] enabling demo vehicles"
compose exec -T backend python - <<'PY'
import os
import httpx

headers = {"X-Api-Access-Key": os.environ["KERNEL_API_KEY"]} if os.getenv("KERNEL_API_KEY") else {}
with httpx.Client(base_url=os.environ["KERNEL_BASE_URL"] + "/", headers=headers, timeout=10) as api:
    for vehicle in api.get("vehicles").raise_for_status().json():
        name = vehicle.get("name", "")
        if name.startswith("AGV-"):
            api.put(
                f"vehicles/{name}/integrationLevel", params={"newValue": "TO_BE_UTILIZED"}
            ).raise_for_status()
PY

echo "[reset] done at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
