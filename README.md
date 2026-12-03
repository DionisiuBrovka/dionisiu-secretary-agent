# Dionisiu Secretary

A single-owner A2A secretary for Gmail, Google Calendar, Google Tasks, and long-term memory. It uses English instructions and replies to the owner in Russian. The sample configuration uses the remote `knorina/deep` model.

This repository is a clean deployment template: it holds the code, the default agent profile in `profile/`, and the deployment files, but no runtime state, memory, or secrets. [Repository layout](docs/STRUCTURE.md)

## Quick start

Run `./scripts/setup.sh` from the project directory. It installs dependencies and creates a mode-0600 `.env` with a random Bearer token and Fernet key. Set `LLM_API_KEY` if your model server requires it.

Start the server in one terminal and open a chat in another.

```bash
uv run secretary serve
uv run secretary chat
```

Set `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, and `GOOGLE_ACCOUNT_EMAIL` in `.env`. Enable the services you want with `GMAIL_ENABLED`, `CALENDAR_ENABLED`, and `TASKS_ENABLED`. Run `uv run secretary auth google`, then restart the server. Set `TASKS_READ_ONLY=true` to allow browsing without writes. Set `GOOGLE_TASKS_LIST_ID` to override the default list. [Google OAuth setup](docs/GOOGLE.md)

To run in a container, stop the local server and run `./scripts/start.sh`. The script prefers `podman-compose` when available. With Docker Compose as the provider, start the user socket with `systemctl --user start podman.socket`. Check with `uv run secretary status` or `uv run secretary doctor`. [Podman Compose providers](https://docs.podman.io/en/latest/markdown/podman-compose.1.html)

## Container layout

Paths are relative to the repository root; `scripts/compose.sh` points Compose at `deploy/compose.yaml` with the project directory set to the repository root.

| Location | Role |
| --- | --- |
| Container image | Python, dependencies from `uv.lock`, the installed secretary, and the default profile for standalone runs |
| `./config/` | Editable owner profile. Mounted read-only at `/app/content` |
| `./data/` | Persistent SQLite state, including memory, tasks, checkpoints, audit, and encrypted Google credentials. Mounted read-write at `/app/data` |
| `./.env` | Host settings passed as environment variables |

`./scripts/start.sh` and `./scripts/update.sh` prepare the mounts, preserve existing profile files, and build the image. For direct Compose or Quadlet use, run `./scripts/init-config.sh` once first. It copies the Markdown templates and the initial set of skills from `profile/` into `config/`. The mounted profile directory is excluded from Git and the image build context.

Edit `config/IDENTITY.md`, `config/SOUL.md`, `config/USER.md`, `config/TOOLS.md`, or `config/MEMORY.md` to change the secretary's behavior. Put new skills in `profile/skills/<skill-id>/SKILL.md` or `config/skills/<skill-id>/SKILL.md` for the mounted profile. Apply profile changes with `./scripts/compose.sh restart secretary` or the corresponding systemd restart for Quadlet. Existing SQLite state survives restarts and image updates. For local Python development, the default instructions come from `profile/`. Set `APP_CONTENT_DIR=config` if you want to test the mounted profile outside the container.

`config/HEARTBEAT.md` describes an optional scheduled briefing. It is an operator template and the running service does not schedule or load it into the system instructions.

Compose and Quadlet configure their health probes against the local `/healthz` endpoint. A scheduled briefing can run from a separate systemd timer and submit an ordinary read-only A2A request. For reproducible deployments, publish a versioned image and back up the profile independently of the SQLite state.

| Default URL | Purpose |
| --- | --- |
| `http://localhost:8100/.well-known/agent-card.json` | Public A2A 1.0 Agent Card |
| `http://localhost:8100/a2a` | A2A JSON-RPC and SSE |
| `http://localhost:8100/healthz` | Startup check |
| `http://localhost:8100/audit` | Bearer-protected operation log |
| `http://localhost:8100/auth/token` | PIN exchange for a temporary Bearer token, disabled by default |

For external clients, supply the Agent Card URL and a Bearer token. The agent accepts the same key as `Authorization: Bearer <key>` or as the `X-API-Key: <key>` header. For a public service, use an HTTPS reverse proxy, set the origin in `APP_PUBLIC_URL`, and turn off SSE buffering at the proxy. Compose binds to localhost by default. Set `APP_BIND_HOST` and `APP_PORT` to change the published address. Restrict access to the rootless account that owns the files and Podman process.

## Features

- **A2A** supports conversations, tasks, SSE, cancellation, clarification, and confirmation bound to operation arguments. Artifacts include response text, JSON reports, and requested Gmail attachments.
- **Gmail** searches messages and threads, retrieves attachments, manages drafts, sends and replies, and updates labels and read status. Ordinary deletion moves a message to Trash.
- **Calendar** searches and manages timed, all-day, and recurring events. It handles event card colors, busy or free status, visibility, Google Meet, guest lists, reminders, RSVP, and moves between calendars. FreeBusy checks conflicts and finds open time. Secondary calendars and subscription settings require `CALENDAR_MANAGEMENT_ENABLED=true` and the additional OAuth grant in the [Google setup guide](docs/GOOGLE.md).
- **Google Tasks** reads and creates lists and tasks, edits titles, notes, and due dates, completes and reopens tasks, and deletes tasks or lists. List deletion requires individual confirmation. Google Tasks stores due dates without times.
- **Memory** automatically records accepted owner requests and clarification answers when `MEMORY_ENABLED=true`. It redacts recognized secrets, stores a source task ID, and indexes requests under the `owner-request` tag. These records track what was requested. Use the audit log or service to verify completion. Memory also supports curated facts, commitments, and preferences.
- **Skills** include Conclusion, Daily Briefing, Weekly Review, Inbox Management, Meeting Preparation, Task Extraction, Planning, and Cross-Service Search. A new skill needs a folder with a `SKILL.md`, YAML fields for `name`, `description`, `tags`, optional `examples`, and English workflow instructions. Restart to publish the metadata in the Agent Card and load the body via `load_skill`.

To color a card, ask for a color when creating the event or when editing it. The tool uses Google's event palette, such as ID 11 for Tomato red and 9 for Blueberry blue. An existing event can return to the calendar's default color. Calendar display colors use a separate palette. [Google Calendar color reference](https://developers.google.com/workspace/calendar/api/v3/reference/colors)

## Architecture

```mermaid
flowchart LR
    Client["A2A client or local MCP bridge"] --> Api["FastAPI · Bearer · A2A SDK"]
    Api --> Graph["LangChain create_agent · LangGraph"]
    Graph --> Model["OpenAI-compatible model API"]
    Graph --> Policy["Permissions and confirmations"]
    Policy --> Google["Gmail · Calendar · Tasks"]
    Policy --> Peers["Configured A2A peers"]
    Api --> Memory["SQLite · FTS5 memory"]
    Policy --> Memory
    Graph --> Checkpoint["SQLite · AsyncSqliteSaver"]
    Api --> Control["SQLite · tasks, tokens, OAuth, operations"]
    Control --> Audit["SQLite · audit copy"]
```

The system instructions come from `IDENTITY.md`, `SOUL.md`, `USER.md`, `TOOLS.md`, `MEMORY.md`, and skill metadata in the active profile.

## External client example

Install `a2a-sdk>=1.4,<2` and `httpx`. Supply `AUTH_BEARER_TOKEN` through the client environment.

```python
import asyncio
import os

import httpx
from a2a.client import ClientConfig, create_client
from a2a.helpers import new_text_message
from a2a.types import Role, SendMessageRequest


async def main():
    async with httpx.AsyncClient(
        headers={"Authorization": "Bearer " + os.environ["AUTH_BEARER_TOKEN"]},
        timeout=120,
    ) as http:
        client = await create_client(
            "http://localhost:8100",
            client_config=ClientConfig(httpx_client=http, streaming=True),
        )
        try:
            request = SendMessageRequest(
                message=new_text_message("What is on my calendar tomorrow?", role=Role.ROLE_USER),
            )
            async for event in client.send_message(request):
                print(event)
        finally:
            await client.close()


asyncio.run(main())
```

Pass the previous task's `context_id` for a new question in the same conversation. To reply to `TASK_STATE_INPUT_REQUIRED`, also pass its `task_id` and a new `message_id`. Show the operation arguments in `status.message.parts[].data` to the owner before sending a decision. A Data Part accepts `{"action":"approve","confirmation_id":"…"}` or the corresponding `reject` action. A text part accepts `/approve …` or `/reject …`. A clarification accepts ordinary text. Reuse the original `message_id` after a network failure so the service can return the original task ID for `GetTask`.

Configure outbound peers with `A2A_PEERS='{"research":{"url":"https://research.example.org/a2a","bearer_token":""}}'`. The secretary contacts a configured peer after the owner requests and approves the text. Outbound calls use JSON-RPC 1.0 and each peer can have its own Bearer token.

## OpenCode

The project includes `opencode.json` for OpenCode 2.x. It starts a local MCP process that calls the secretary with the Bearer token in the project's `.env`.

1. Run `uv run secretary serve` in the project directory.
2. Run `opencode --standalone mcp list` in the same directory. Once `dionisiu-secretary` appears as connected, start `opencode --standalone`.
3. Enter `/secretary Show my open Google Tasks`. The command uses `dionisiu-secretary_ask_secretary`. The separate `a2a.list` gateway does not participate in this flow.

To register the MCP process globally, replace the path with the project's absolute path.

```bash
opencode mcp add dionisiu-secretary --global -- uv --directory /absolute/path/to/dionisiu-secretary run --locked --with mcp==2.3.0 secretary mcp
```

uv installs the MCP SDK in a separate environment on first use. OpenCode shows the operation and its arguments in a confirmation form. If the form was closed, use `/secretary Continue the task ID` with the original task ID. Results returned to OpenCode are available to the model configured in OpenCode. [OpenCode MCP setup](https://opencode.ai/docs/mcp-servers/)

## Permissions, audit, and maintenance

`secretary setup` generates the static Bearer token. Rotate it in `.env` and recreate the container to revoke the old value. For a PIN on a trusted network or VPN, run `uv run secretary auth pin-hash`, set the resulting hash, and set `AUTH_ALLOW_PIN=true`. The exchange endpoint accepts `{"pin":"…"}`. The global rate limit persists across restarts. Revoke a temporary token at `POST /auth/revoke`, or revoke all temporary tokens with `uv run secretary auth revoke-all`.

Explicit requests can create drafts, events, tasks, or curated memory records. The service requests approval when it has read untrusted data and for sending mail, invitations, or canceling meetings with guests under the default policy. Moving events, replying to invitations, and managing calendars also require confirmation. Cancellation stops further tool calls. An HTTP write already sent to Google may finish.

`GET /audit?limit=50` reads authoritative operation records from the control database. The separate audit database catches up after failures. An equivalent write with an unresolved result is blocked, even in a new task. For Calendar event creation the service checks the event using the ID saved before the insert. For other operations, verify the external object before recording the result. With the service stopped and the result independently verified, use `uv run secretary operations resolve OPERATION_ID applied --confirm VERIFIED` or substitute `not-applied`. Neither command retries the external write.

The `data/` directory holds SQLite files and encrypted Google credentials. Keep the encryption key separate from backups. Use a trusted model provider because it receives selected excerpts from connected services. External telemetry is off by default. Protect the host, databases, and backups.

```bash
uv run secretary memory export > memory.json
podman compose stop
./scripts/backup.sh
./scripts/restore.sh backups/BACKUP_NAME --confirm RESTORE
podman compose up -d
```

Run `uv run secretary memory clear --confirm CLEAR` with the service stopped to erase long-term memory. To clear inactive conversation history, run `uv run secretary history prune --older-than-days 90 --confirm PRUNE` with the service stopped. This removes A2A task history and LangGraph checkpoints only for contexts whose tasks are all terminal and older than the cutoff. Pending contexts, memory, audit records, operation guards, and backups remain available.

Restoring a backup also rolls back the operation ledger. Reconcile external writes committed since the snapshot before resending requests. Back up the editable `config/` profile separately from SQLite and keep the encryption key in protected storage.

For rootless systemd, run `./scripts/init-config.sh`, configure paths and ports in `deploy/dionisiu-secretary.container`, and build with `./scripts/compose.sh build`. Copy the Quadlet to `~/.config/containers/systemd/`, run `systemctl --user daemon-reload`, then `systemctl --user start dionisiu-secretary.service`. Use one running instance per data directory.

## Checks and boundaries

```bash
uv sync --locked
uv run pytest -q
./scripts/smoke-container.sh
```

- The test suite uses mocks for external integrations. The container smoke check covers the image defaults, read-only profile mount, persistent SQLite mount, Agent Card, and authorization.
- A prior live doctor check confirmed tool calling for `knorina/deep` and returned HTTP 404 for `knorina/fast`. Use a model ID your server actually lists.
- SSE streams task progress and sends the checked answer in artifact chunks.
- FreeBusy covers the selected calendars and interval. A recurring creation checks the first occurrence. Check the relevant intervals separately for the rest of the series. Google restricts moves of special event types.
- Gmail forwarding includes text and headers. Retrieve attachments as separate artifacts up to 10 MiB.
- Manage historical snapshots and user configuration separately from the live databases.

## Platform documentation

- [A2A Python SDK](https://a2a-protocol.org/latest/sdk/python/)
- [LangChain create_agent](https://reference.langchain.com/python/langchain/agents/factory/create_agent)
- [Google OAuth for installed applications](https://developers.google.com/identity/protocols/oauth2/native-app)
- [Gmail scopes](https://developers.google.com/workspace/gmail/api/auth/scopes)
- [Google Calendar Events](https://developers.google.com/workspace/calendar/api/v3/reference/events)
