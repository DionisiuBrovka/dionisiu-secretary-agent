#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
mkdir -p backups
uv run --locked secretary backup "${1:-backups/$(date -u +%Y%m%dT%H%M%SZ)}"
