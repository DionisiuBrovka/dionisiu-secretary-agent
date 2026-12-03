#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
request="${1:-Дай краткую утреннюю сводку: встречи на сегодня, важные письма и задачи на день.}"
if [[ -x .venv/bin/secretary ]]; then
    exec .venv/bin/secretary ask "$request"
fi
exec uv run --locked secretary ask "$request"
