# Repository layout

This repository is a clean deployment template for the Dionisiu Secretary agent. It contains everything needed to start a fresh instance and nothing that belongs to a previous instance: no memory, no secrets, no personal data.

## What is tracked

| Path | Role |
| --- | --- |
| `src/secretary/` | Application code: A2A server, agent, service tools, memory, storage, CLI, in-process scheduler, and the MCP bridge (`secretary mcp` stdio plus the `/mcp` HTTP endpoint) |
| `tests/` | Mock-based test suite |
| `profile/` | Default agent profile: identity, communication style, owner template, tool and memory instructions, the heartbeat schedule (`HEARTBEAT.md`), and the default `skills/` set |
| `deploy/` | Deployment artifacts: `compose.yaml`, `Containerfile`, Quadlet unit, container healthcheck |
| `scripts/` | Operator scripts: setup, container lifecycle, profile initialization, backup and restore, container smoke test |
| `docs/` | Setup guides (Google OAuth) and this layout document |
| `.env.example` | Environment variable template; `scripts/setup.sh` generates `.env` from it |
| `opencode.json`, `.opencode/` | OpenCode MCP integration for local use |

## What is generated at deployment time

| Path | Created by | Contents |
| --- | --- | --- |
| `.env` | `scripts/setup.sh` | Generated secrets: Bearer token, Google token encryption key, and the owner's settings |
| `config/` | `scripts/init-config.sh` | Editable copy of `profile/`, mounted read-only into the container at `/app/content` |
| `data/` | server startup | SQLite state: memory, checkpoints, control (tokens, encrypted Google credentials, operations), audit; scheduled results in `data/scheduled/` |
| `backups/` | `scripts/backup.sh` | Timestamped state archives |

## What never belongs to this repository

- Runtime state: `data/`, `backups/`, `config/` — SQLite databases, conversation history, audit records, the operation ledger.
- Secrets: `.env`, Google OAuth credentials, client secrets, PEM keys.
- Memory: stored owner requests, curated facts, and preferences.
- Editor and build caches: `.venv/`, `__pycache__/`, `.pytest_cache/`, `.ruff_cache/`.

`.gitignore` and `.containerignore` enforce these boundaries. When migrating an existing deployment, copy `.env` (0600), `data/` (0700), and a customized `config/` from the old directory with their permissions preserved. Never commit them.
