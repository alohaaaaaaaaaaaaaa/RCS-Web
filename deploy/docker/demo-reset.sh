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
SNAP_DIR=$(cd "$SNAP_DIR" && pwd -P)

PROJECT=$(demo_project)
LOCK="${TMPDIR:-/tmp}/$PROJECT-reset.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  echo "[reset] another reset is running" >&2
  exit 1
fi
trap 'rmdir "$LOCK"' EXIT
trap 'exit 1' INT TERM

# Verify the running deployment before stopping writers or touching any data.
kernel_id=$(compose ps -aq kernel)
[ "$(docker inspect -f '{{range .Config.Env}}{{if eq . "RCS_DEMO=true"}}yes{{end}}{{end}}' "$kernel_id")" = yes ] || {
  echo "[reset] the target kernel is not a demo" >&2
  exit 1
}
for volume in pgdata miniodata kerneldata mqttdata; do
  labels=$(docker volume inspect -f '{{index .Labels "com.docker.compose.project"}}/{{index .Labels "com.docker.compose.volume"}}' "${PROJECT}_$volume")
  [ "$labels" = "$PROJECT/$volume" ] || { echo "[reset] unexpected volume $volume" >&2; exit 1; }
done
MINIO_BUCKET="${MINIO_BUCKET:-$(sed -n 's/^MINIO_BUCKET=//p' .env | tail -1)}"
MINIO_BUCKET="${MINIO_BUCKET:-rcs-assets}"
case "$MINIO_BUCKET" in
  .*|*[!a-z0-9.-]*) echo "[reset] invalid MinIO bucket" >&2; exit 1 ;;
esac
DB_USER="${POSTGRES_USER:-opentcs}"
DB_NAME="${POSTGRES_DB:-opentcs}"

echo "[reset] verifying baseline"
( cd "$SNAP_DIR" && demo_checksum -c SHA256SUMS >/dev/null )
compose exec -T db pg_restore -l < "$SNAP_DIR/opentcs.dump" >/dev/null

echo "[reset] stopping services"
compose stop backend center kernel vda-sim minio mqtt web >/dev/null

echo "[reset] restoring postgres"
compose exec -T db dropdb -U "$DB_USER" --if-exists --force "$DB_NAME"
compose exec -T db createdb -U "$DB_USER" -O "$DB_USER" "$DB_NAME"
compose exec -T db pg_restore --exit-on-error -U "$DB_USER" -d "$DB_NAME" --no-owner < "$SNAP_DIR/opentcs.dump"

echo "[reset] restoring demo volumes"
for service in minio kernel mqtt; do
  # Stream the archive so the helper needs no host-directory write access.
  docker run --rm -i --pull never --network none -v "${PROJECT}_${service}data:/data" \
    -e MINIO_BUCKET="$MINIO_BUCKET" postgres:16-alpine sh -ec '
      if [ "$1" = minio ]; then
        # Keep this installation’s MinIO identity and credentials.
        rm -rf "/data/$MINIO_BUCKET"
      else
        find /data -mindepth 1 -maxdepth 1 -exec rm -rf {} +
      fi
      tar xzf - -C /data
    ' sh "$service" < "$SNAP_DIR/$service-data.tar.gz"
done

echo "[reset] starting services"
compose up -d --no-build --pull never >/dev/null

echo "[reset] waiting for backend"
ready() {
  if [ -n "${DEMO_HEALTH_URL:-}" ] && command -v curl >/dev/null 2>&1; then
    curl -fsS --max-time 5 "$DEMO_HEALTH_URL"
  else
    compose exec -T web wget -q -T 5 -O /dev/null http://127.0.0.1/api/readyz
  fi
}
attempt=0
until ready >/dev/null 2>&1; do
  attempt=$((attempt + 1))
  [ "$attempt" -lt 60 ] || { echo "[reset] backend did not become ready" >&2; exit 1; }
  sleep 2
done

# A demo configured for manual connection will not report simulator positions.
drivers=$(compose exec -T kernel sh -c 'printf "%s" "${OPENTCS_AUTO_ENABLE_DRIVERS:-true}"')
if [ "$drivers" = false ]; then
  echo "[reset] demo restored with driver auto-start disabled, skipping vehicle activation"
  exit 0
fi

# Integration levels live in memory. Wait for simulator positions and apply the
# same current-telemetry and position checks as the vehicle management API.
echo "[reset] enabling demo vehicles"
compose exec -T backend python - <<'PY'
import asyncio

from app.adapters.kernel_client.http import HttpKernelGateway
from app.application.fleet.activation import check_activation, set_checked_level
from app.application.fleet.discovery import VdaDiscovery, set_discovery
from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.model_lock import order_submission_lock


async def enable_fleet():
    settings = get_settings()
    discovery = VdaDiscovery(settings.vda_mqtt_host, settings.vda_mqtt_port,
                             interface_name=settings.vda_interface_name, client_id="demo-reset")
    discovery.start()
    set_discovery(discovery)
    try:
        gateway = HttpKernelGateway()
        async with SessionLocal() as session, order_submission_lock(session):
            names = [v["name"] for v in await gateway.list_vehicles()
                     if v.get("name", "").startswith("AGV-")]
            for name in names:
                await check_activation(gateway, name, wait_for_adoption=True)
            for name in names:
                await set_checked_level(gateway, name, "TO_BE_UTILIZED")
    finally:
        discovery.stop()


asyncio.run(enable_fleet())
PY

echo "[reset] done at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
