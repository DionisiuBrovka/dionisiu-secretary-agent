#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ -z "${PODMAN_COMPOSE_PROVIDER:-}" ]] && command -v podman-compose >/dev/null; then
    export PODMAN_COMPOSE_PROVIDER="$(command -v podman-compose)"
fi

exec podman compose --project-directory . -f deploy/compose.yaml "$@"
