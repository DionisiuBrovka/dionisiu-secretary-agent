#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
mkdir -p data
chmod 700 data
uv sync
uv run secretary setup
