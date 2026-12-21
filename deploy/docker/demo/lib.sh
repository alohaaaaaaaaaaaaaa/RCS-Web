# Shared helpers for the public demo scripts. Callers must cd to deploy/docker.
COMPOSE_ARGS="--profile vda --profile center -f docker-compose.yml -f docker-compose.demo.yml"

compose() {
  # shellcheck disable=SC2086
  docker compose $COMPOSE_ARGS "$@"
}

demo_project() {
  # 不依赖宿主 python3：优先 .env 的 COMPOSE_PROJECT_NAME，否则顶层 name: rcs-web
  if [ -n "${COMPOSE_PROJECT_NAME:-}" ]; then printf '%s\n' "$COMPOSE_PROJECT_NAME"; return; fi
  if [ -f .env ]; then
    v=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' .env | tail -1)
    [ -n "$v" ] && { printf '%s\n' "$v"; return; }
  fi
  printf 'rcs-web\n'
}

demo_checksum() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$@"
  else
    shasum -a 256 "$@"
  fi
}
