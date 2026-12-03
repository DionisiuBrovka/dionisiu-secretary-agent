#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
./scripts/init-config.sh
scripts/compose.sh build
scripts/compose.sh up -d --force-recreate
