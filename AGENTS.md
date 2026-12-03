# Developing Dionisiu Secretary

The project runs one FastAPI/Uvicorn process. The official SDK routes A2A 1.0, LangGraph persists conversations, and tools call service adapters. SQLite separates long-term memory with FTS5, checkpoints, A2A and authentication state, and audit records.

- Install dependencies with uv and run tests with `uv run pytest`.
- Build the system context exclusively from the profile files in `profile/` (IDENTITY.md, SOUL.md, USER.md, TOOLS.md, MEMORY.md) and skill metadata.
- Add every new read tool to the explicit READS set. For new writes, define authorization and confirmation rules and cover them with mocks.
- Test integrations with mocks. Keep personal data, tokens, and full Google responses out of logs and fixtures.
- For a write with an uncertain result, check the remote object before attempting it again. Avoid automatic retries.
- Add each skill in its own folder under `profile/skills/` with a SKILL.md and YAML metadata. The metadata is public in the Agent Card.
- Write the agent's Markdown instructions and skill metadata in English. The secretary responds to the owner in Russian.
- In OpenCode, send owner requests for Dionisiu Secretary through the local MCP tool `dionisiu-secretary_ask_secretary`. If it is unavailable, report that and give the command `opencode --standalone mcp list` from the project directory. Keep these requests on the local MCP path.
- Scheduled jobs are declared in the profile `HEARTBEAT.md` and run through the local A2A endpoint. Keep them read-only; unattended runs cannot approve writes.
