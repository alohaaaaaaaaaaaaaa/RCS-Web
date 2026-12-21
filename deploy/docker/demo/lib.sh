# Shared helpers for the public demo scripts. Callers must cd to deploy/docker.
compose() {
  docker compose --profile vda --profile center -f docker-compose.yml -f docker-compose.demo.yml "$@"
}

# Resolve the actual project opened by Compose, including overrides and symlinks.
# A project name alone is insufficient when another checkout uses the same name.
demo_project() {
  db_id=$(compose ps -q db) || return 1
  [ -n "$db_id" ] || { echo "Demo database must be running" >&2; return 1; }
  dir=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$db_id") || return 1
  [ -n "$dir" ] && [ "$(cd "$dir" && pwd -P)" = "$(pwd -P)" ] || {
    echo "Demo project belongs to a different deployment directory" >&2
    return 1
  }
  docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$db_id"
}

demo_checksum() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$@"
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$@"
  else
    docker run --rm --pull never --network none -v "$PWD:/snapshot:ro" -w /snapshot \
      postgres:16-alpine sha256sum "$@"
  fi
}
