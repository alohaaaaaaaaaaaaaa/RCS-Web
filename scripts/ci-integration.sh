#!/usr/bin/env bash
# Ephemeral site only. The project, images, volumes, env file and loopback ports are private to this run.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
root=$PWD
seed=$root/deploy/docker/demo-seed
project="rcs-e2e-$(openssl rand -hex 6)"
work=$(mktemp -d)
settings=$work/ci.env
policy=build

# Ignore any inherited Compose project, customer endpoints, credentials and .env defaults.
compose() {
  env -i PATH="$PATH" HOME="$HOME" APP_PULL_POLICY="$policy" E2E_ADMIN_PASSWORD="$E2E_ADMIN_PASSWORD" \
    docker compose --env-file "$settings" --project-name "$project" \
      --profile vda -f "$root/deploy/docker/docker-compose.yml" "$@"
}

cleanup() {
  local status=$?
  if ((status)); then
    compose ps --all || true
    compose logs --tail 60 backend kernel minio-init mqtt || true
  fi
  compose down --volumes --remove-orphans --timeout 10 || status=1
  rm -rf "$work"
  exit "$status"
}

secret() {
  local value
  value=$(openssl rand -hex 32)
  if [[ ${GITHUB_ACTIONS:-} == true ]]; then printf '::add-mask::%s\n' "$value" >&2; fi
  printf '%s' "$value"
}

E2E_ADMIN_PASSWORD=$(secret)
export E2E_ADMIN_PASSWORD
cat >"$settings" <<ENV
IMAGE_PREFIX=$project
IMAGE_TAG=local
RCS_PROXY_PREFIX=172.29.245
RCS_DEMO=true
WEB_PORT=127.0.0.1:0
MQTT_PORT=127.0.0.1:0
MINIO_PORT=0
MINIO_CONSOLE_PORT=0
ORDER_WEBHOOKS=
CENTER_URL=
MQTT_REQUIRED=true
VDA_DISCOVERY_ENABLED=true
MINIO_REQUIRED=true
ENV
for key in POSTGRES_PASSWORD SECRET_KEY BOOTSTRAP_TOKEN AGENT_TOKEN KERNEL_API_KEY BRIDGE_TOKEN MINIO_ROOT_PASSWORD MINIO_APP_PASSWORD; do
  printf '%s=%s\n' "$key" "$(secret)" >>"$settings"
done
trap cleanup EXIT

(
  cd "$seed"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -c SHA256SUMS
  else
    shasum -a 256 -c SHA256SUMS
  fi
)
compose config --quiet
compose pull --policy missing db minio mqtt
compose build backend web kernel vda-sim
policy=never
RCS_DISPATCH_TEST_IMAGE="$project/kernel:local" bash scripts/test_dispatch_kernel.sh

# Create fresh Compose-owned volumes. MinIO must initialize its own metadata before the assets are added.
compose create --no-build --pull never db minio kernel mqtt
compose up -d --no-build --wait --wait-timeout 90 db minio
compose run --rm --no-deps -T minio-init
compose stop minio
compose exec -T db pg_restore --exit-on-error --no-owner -U opentcs -d opentcs <"$seed/opentcs.dump"
for volume in kernel minio; do
  docker run --rm --network none -i -v "${project}_${volume}data:/data" \
    postgres:16-alpine tar -xzf - -C /data <"$seed/$volume-data.tar.gz"
done

# No public demo overlay, no center, empty MQTT retained state, no webhook targets.
compose up -d --no-build --wait --wait-timeout 300 backend vda-sim
compose exec -T -e E2E_ADMIN_PASSWORD backend python - <<'PY'
import asyncio
import os
import time
import asyncpg
import httpx
from app.core.security import hash_password

async def replace_demo_logins():
    url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    db = await asyncpg.connect(url)
    try:
        async with db.transaction():
            await db.execute("DELETE FROM refresh_token")
            await db.execute("UPDATE users SET status='disabled' WHERE username <> 'admin'")
            changed = await db.execute(
                "UPDATE users SET password_hash=$1 WHERE username='admin' AND status='active'",
                hash_password(os.environ["E2E_ADMIN_PASSWORD"]),
            )
            if changed != "UPDATE 1":
                raise RuntimeError("Missing demo administrator")
    finally:
        await db.close()

asyncio.run(replace_demo_logins())
with httpx.Client(base_url=os.environ["KERNEL_BASE_URL"], timeout=10,
                  headers={"X-Api-Access-Key": os.environ["KERNEL_API_KEY"]}) as kernel:
    names = {v["name"] for v in kernel.get("vehicles").raise_for_status().json()
             if v["name"].startswith("AGV-")}
    if "AGV-01" not in names:
        raise RuntimeError("Demo fleet missing from kernel")
    for name in sorted(names):
        kernel.put(f"vehicles/{name}/integrationLevel",
                   params={"newValue": "TO_BE_UTILIZED"}).raise_for_status()
    for _ in range(60):
        vehicles = kernel.get("vehicles").raise_for_status().json()
        if names <= {v["name"] for v in vehicles if v.get("currentPosition")
                     and v.get("integrationLevel") == "TO_BE_UTILIZED"
                     and v.get("state") not in (None, "UNKNOWN", "UNAVAILABLE", "ERROR")}:
            break
        time.sleep(2)
    else:
        raise RuntimeError("Simulated fleet did not join dispatch")
PY

compose up -d --no-build --no-deps web
address=$(compose port web 80)
[[ "$address" =~ ^127\.0\.0\.1:[1-9][0-9]*$ ]]
export E2E_BASE_URL="http://$address"

wait_readiness() {
  local expected=$1 actual
  for _ in {1..60}; do
    actual=$(curl --silent --max-time 5 --output "$work/health.json" --write-out '%{http_code}' \
      "$E2E_BASE_URL/api/readyz" || true)
    if [[ "$actual" == "$expected" ]]; then
      python3 - "$work/health.json" "$expected" <<'PY'
import json
import sys
with open(sys.argv[1]) as response:
    data = json.load(response)
expected = "ready" if sys.argv[2] == "200" else "not_ready"
if data != {"status": expected}:
    raise SystemExit("Unexpected public readiness response")
PY
      echo "GET /api/readyz returned $actual"
      return
    fi
    sleep 2
  done
  echo "Expected readiness HTTP $expected, saw $actual" >&2
  return 1
}

wait_readiness 200
(
  cd web
  # Keep credentials and session cookies out of traces.
  if command -v pnpm >/dev/null 2>&1; then
    runner=(pnpm exec playwright)
  else
    runner=(./node_modules/.bin/playwright)
  fi
  "${runner[@]}" test --workers=1 --trace=off --output="$work/test-results" \
    tests/e2e.spec.ts tests/editor-basemap.spec.ts tests/map-template.spec.ts tests/ops-tabs.spec.ts
)

# Disconnect only this project's broker. The API must remain alive and identify MQTT as the failed check.
broker=$(compose ps -q mqtt)
network="${project}_default"
docker network disconnect "$network" "$broker"
wait_readiness 503
compose exec -T -e E2E_ADMIN_PASSWORD backend python - <<'PY'
import os
import httpx
with httpx.Client(base_url="http://127.0.0.1:8000/api/", timeout=10) as api:
    api.post("auth/login", json={"username": "admin", "password": os.environ["E2E_ADMIN_PASSWORD"]}).raise_for_status()
    probe = api.get("readyz/details")
    if probe.status_code != 503 or probe.json().get("failed") != ["mqtt"]:
        raise SystemExit("Expected MQTT to be the only failed readiness check")
PY
docker network connect --alias mqtt "$network" "$broker"
wait_readiness 200
