#!/usr/bin/env bash
set -euo pipefail
archive="$(realpath -e -- "${1:?Укажите каталог резервной копии}")"
cd "$(dirname "$0")/.."
uv run --locked secretary restore "$archive" "${@:2}"
