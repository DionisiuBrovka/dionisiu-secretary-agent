#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
podman build -t localhost/dionisiu-secretary:smoke -f deploy/Containerfile .
podman run --rm --entrypoint python localhost/dionisiu-secretary:smoke -c '
from pathlib import Path
import os

content = Path(os.environ["APP_CONTENT_DIR"])
assert (content / "IDENTITY.md").is_file()
assert list(content.glob("skills/*/SKILL.md"))
'
name="dionisiu-secretary-smoke-$$"
scratch="$(mktemp -d)"
cleanup() {
    podman rm -f "$name" >/dev/null 2>&1 || true
    rm -rf -- "$scratch"
}
trap cleanup EXIT
mkdir -p -m 700 "$scratch/config/skills/smoke" "$scratch/data"
cp profile/IDENTITY.md profile/SOUL.md profile/USER.md profile/TOOLS.md profile/MEMORY.md "$scratch/config/"
cat > "$scratch/config/skills/smoke/SKILL.md" <<'EOF'
---
name: Container Profile Smoke Test
description: Verify that the service reads skills from the mounted profile
tags: [smoke]
---

This skill is used only in the container smoke test.
EOF
token="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
AUTH_BEARER_TOKEN="$token" podman run -d --name "$name" --cap-drop=ALL \
    --userns=keep-id:uid=10001,gid=10001 --user 10001:10001 --read-only \
    --tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m \
    --health-cmd 'python /app/healthcheck.py' --health-interval 30s \
    -v "$scratch/config:/app/content:ro,Z" -v "$scratch/data:/app/data:Z" \
    -e AUTH_BEARER_TOKEN -e GMAIL_ENABLED=false -e CALENDAR_ENABLED=false \
    localhost/dionisiu-secretary:smoke
for attempt in $(seq 1 30); do
    if podman healthcheck run "$name" >/dev/null 2>&1; then
        break
    fi
    if [ "$attempt" -eq 30 ]; then
        podman logs "$name"
        exit 1
    fi
    sleep 1
done
podman exec -i "$name" python - <<'PY'
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

base = "http://127.0.0.1:8100"
assert os.geteuid() != 0
with urllib.request.urlopen(base + "/.well-known/agent-card.json", timeout=5) as response:
    card = json.load(response)
    assert card["name"] == "Dionisiu Secretary"
    assert [skill["id"] for skill in card["skills"]] == ["smoke"]
assert os.statvfs("/app/content").f_flag & os.ST_RDONLY
assert Path("/app/data/control.sqlite3").is_file()
data = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ListTasks", "params": {}}).encode()
request = urllib.request.Request(base + "/a2a", data, {"Content-Type": "application/json", "A2A-Version": "1.0"})
try:
    urllib.request.urlopen(request, timeout=5)
except urllib.error.HTTPError as error:
    assert error.code == 401
else:
    raise AssertionError("Expected HTTP 401")
request.add_header("Authorization", "Bearer " + os.environ["AUTH_BEARER_TOKEN"])
with urllib.request.urlopen(request, timeout=5) as response:
    assert "result" in json.load(response)
print("Container smoke test passed")
PY
test -s "$scratch/data/control.sqlite3"
