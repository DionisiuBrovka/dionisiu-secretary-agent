---
description: Send a request to the local Dionisiu Secretary
---

Call the local MCP tool `dionisiu-secretary_ask_secretary`. Pass the following request in the `text` argument.

$ARGUMENTS

If the request starts with the Russian phrase for “Continue the task” or the English equivalent and includes a task ID, pass it in `task_id` and leave `text` empty. Reply in Russian using the tool result. If the tool is unavailable, report that and give `opencode --standalone mcp list` from the project directory. Use the local MCP path for this command.
