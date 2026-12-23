#!/usr/bin/env bash
# Uses a prebuilt local image and the backend Python environment. No live site or broker.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
root=$PWD
image=${RCS_DISPATCH_TEST_IMAGE:-rcs-web/kernel:admission-dev}
python=$root/backend/.venv/bin/python
if [[ ! -x $python ]]; then python=$(command -v python3); fi

work=$(mktemp -d)
cleanup() {
  local status=$? id
  if [[ -s $work/id ]]; then
    id=$(cat "$work/id")
    if ((status)); then docker logs --tail 30 "$id" >&2 || true; fi
    docker rm -fv "$id" >/dev/null || status=1
  fi
  rm -rf "$work"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

port() {
  local address
  address=$(docker port "$(cat "$work/id")" "$1/tcp")
  [[ $address =~ ^127\.0\.0\.1:([1-9][0-9]*)$ ]] || return 1
  printf '%s' "${BASH_REMATCH[1]}"
}

run_suite() {
  local suite=$1 api guard
  shift
  KERNEL_API_KEY=$(openssl rand -hex 32)
  export KERNEL_API_KEY
  docker run --pull never --detach --rm --cidfile "$work/id" \
    --publish 127.0.0.1::55200 --publish 127.0.0.1::55201 \
    --env KERNEL_API_KEY --env RCS_ADMISSION_BIND=0.0.0.0 \
    --env OPENTCS_KERNEL_MQTT_HOST=127.0.0.1 --env OPENTCS_SEED_MODEL=empty \
    --env OPENTCS_AUTO_PARK=false --env OPENTCS_AUTO_RECHARGE=false "$@" >/dev/null
  api=$(port 55200)
  guard=$(port 55201)
  # Keep local settings, proxies and credentials out of the test process.
  env -i PATH="$PATH" PYTHONPATH="$root/backend" RCS_ADMISSION_PORT="$guard" \
    "$python" -Bu "$root/scripts/test_dispatch_kernel.py" "$api" "$suite" <<<"$KERNEL_API_KEY"
  docker rm -fv "$(cat "$work/id")" >/dev/null
  rm -f "$work/id"
}

cd "$work"
run_suite dispatch "$image"
# Only the recovery test should see short-lived completed orders.
run_suite recovery --entrypoint sh "$image" -ec '
  printf "\norderpool.sweepInterval=800\norderpool.sweepAge=8000\n" >> config/opentcs-kernel.properties
  exec /entrypoint.sh
'
