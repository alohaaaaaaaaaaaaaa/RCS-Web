# Shared helpers for the public demo scripts. Callers must cd to deploy/docker.
COMPOSE_ARGS="--profile vda --profile center -f docker-compose.yml -f docker-compose.demo.yml"

compose() {
  # shellcheck disable=SC2086
  docker compose $COMPOSE_ARGS "$@"
}

demo_project() {
  compose config --format json 2>/dev/null \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])'
}

demo_checksum() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$@"
  else
    shasum -a 256 "$@"
  fi
}
