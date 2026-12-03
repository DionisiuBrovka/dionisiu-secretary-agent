#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
test -f .env
chmod 600 .env
./scripts/init-config.sh
scripts/compose.sh up -d --build
