#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077

mkdir -p -m 700 config data
for file in IDENTITY.md SOUL.md USER.md TOOLS.md MEMORY.md HEARTBEAT.md; do
    if [[ ! -e "config/$file" && ! -L "config/$file" ]]; then
        cp -- "profile/$file" "config/$file"
    fi
    if [[ ! -f "config/$file" || ! -r "config/$file" ]]; then
        printf 'Expected a readable file: config/%s\n' "$file" >&2
        exit 1
    fi
done

if [[ ! -e config/skills && ! -L config/skills ]]; then
    cp -R -- profile/skills config/skills
fi
if [[ ! -d config/skills || ! -r config/skills || ! -x config/skills ]]; then
    printf '%s\n' 'Expected a readable directory: config/skills' >&2
    exit 1
fi
