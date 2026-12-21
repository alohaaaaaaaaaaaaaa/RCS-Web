#!/bin/sh
# Keep the repository entry point and the Docker installer in sync.
set -eu
cd "$(dirname "$0")/deploy/docker"
exec ./install.sh "$@"
