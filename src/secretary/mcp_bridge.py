import asyncio
import json
from uuid import uuid4

import httpx
from pydantic import BaseModel, Field

from secretary.cli import api_client, rpc


def pending_input(task):
    return next(
        (
            part["data"]
            for part in task["status"].get("message", {}).get("parts", [])
            if isinstance(part.get("data"), dict)
        ),
        {},
    )


def summarize_task(task):
    state = task["status"]["state"]
    result = {"task_id": task["id"], "context_id": task["contextId"], "state": state}
    if state == "TASK_STATE_INPUT_REQUIRED":
        pending = pending_input(task)
        if pending.get("type") == "clarification":
            return {**result, "question": pending["question"]}
        return {
            **result,
            "instructions": "Задача ожидает подтверждения. Открой форму повторно, передав task_id.",
        }
    if state != "TASK_STATE_COMPLETED":
        parts = task["status"].get("message", {}).get("parts", [])
        return {**result, "answer": "\n".join(p.get("text", "") for p in parts)}
    answer, reports, attachments = [], [], []
    for artifact in task.get("artifacts", []):
        name = artifact.get("name")
        parts = artifact.get("parts", [])
        if name == "answer":
            answer.extend(p["text"] for p in parts if "text" in p)
        elif name == "report":
            reports.extend(p["data"] for p in parts if "data" in p)
        elif any("raw" in p for p in parts):
            attachments.append(name)
    return {
        **result,
        "answer": "".join(answer),
        "reports": reports,
        "attachments": attachments,
    }


class ApprovalForm(BaseModel):
    approve: bool = Field(
        default=False, title="Подтверждаю указанную операцию", strict=True
    )


async def confirm_in_opencode(ctx, operation, arguments):
    formatted = json.dumps(arguments, ensure_ascii=False, indent=2)
    result = await ctx.elicit(
        message=f"Подтвердите операцию секретаря {operation}\n\n{formatted}",
        schema=ApprovalForm,
    )
    if result.action == "cancel":
        return None
    if result.action == "accept" and result.data.approve:
        return "approve"
    return "reject"


async def send_parts(client, parts, context_id="", task_id=""):
    message = {"role": "ROLE_USER", "messageId": uuid4().hex, "parts": parts}
    if context_id:
        message["contextId"] = context_id
    if task_id:
        message["taskId"] = task_id
    return await asyncio.to_thread(rpc, client, "SendMessage", {"message": message})


async def delegate(
    client, text="", context_id="", task_id="", *, confirm=None, max_confirmations=20
):
    text = text.strip()
    if text.startswith(("/approve", "/reject")) or not (text or task_id):
        raise ValueError(
            "Укажите запрос или ID ожидающей задачи. Подтверждение выполняется через форму."
        )
    if task_id:
        previous = await asyncio.to_thread(
            rpc, client, "GetTask", {"id": task_id, "historyLength": 0}
        )
        if previous["status"]["state"] != "TASK_STATE_INPUT_REQUIRED":
            raise ValueError(
                "Задача не ожидает ответа. Для нового запроса передайте только context_id."
            )
        if context_id and context_id != previous["contextId"]:
            raise ValueError("Контекст не совпадает с задачей.")
        context_id = previous["contextId"]
        if pending_input(previous).get("type") == "confirmation" or not text:
            result = {"task": previous}
        else:
            result = await send_parts(client, [{"text": text}], context_id, task_id)
    else:
        result = await send_parts(client, [{"text": text}], context_id)
    for _ in range(max_confirmations):
        task = result.get("task")
        if not task or task["status"]["state"] != "TASK_STATE_INPUT_REQUIRED":
            break
        pending = pending_input(task)
        if confirm is None or pending.get("type") != "confirmation":
            break
        decision = await confirm(pending["operation"], pending["arguments"])
        if decision not in ("approve", "reject"):
            break
        result = await send_parts(
            client,
            [
                {
                    "mediaType": "application/json",
                    "data": {
                        "action": decision,
                        "confirmation_id": pending["confirmation_id"],
                    },
                }
            ],
            task["contextId"],
            task["id"],
        )
    if "task" in result:
        return summarize_task(result["task"])
    return {
        "answer": "\n".join(
            p.get("text", "") for p in result["message"].get("parts", [])
        )
    }


def build_server(cfg):
    from mcp.server.mcpserver import Context, MCPServer

    if cfg.auth_enabled and not cfg.auth_bearer_token.get_secret_value():
        raise ValueError("Для MCP-подключения нужен AUTH_BEARER_TOKEN в .env.")

    server = MCPServer("dionisiu-secretary")

    @server.tool()
    async def ask_secretary(
        ctx: Context, text: str = "", context_id: str = "", task_id: str = ""
    ) -> dict:
        """Delegate an explicit owner request about Gmail, Calendar, Google Tasks, or memory.

        Pass context_id to continue a conversation. For a clarification, get the owner's answer
        and pass it with task_id. OpenCode shows approvals in a confirmation form.
        Pass just task_id to reopen a pending confirmation.
        """

        async def confirm(operation, arguments):
            return await confirm_in_opencode(ctx, operation, arguments)

        with api_client(cfg) as client:
            try:
                return await delegate(
                    client,
                    text,
                    context_id,
                    task_id,
                    confirm=confirm,
                    max_confirmations=cfg.llm_max_tool_calls,
                )
            except httpx.ConnectError:
                raise ValueError(
                    "Сервер секретаря недоступен по APP_PUBLIC_URL."
                ) from None
            except httpx.HTTPStatusError as exc:
                code = exc.response.status_code
                if code == 401:
                    raise ValueError("Сервер отклонил Bearer-токен из .env.") from None
                raise ValueError(f"Сервер секретаря вернул HTTP {code}.") from None

    return server


def serve_mcp(cfg):
    build_server(cfg).run(transport="stdio")


def mcp_http(cfg):
    """Return the streamable-HTTP MCP app and its session manager for the lifespan."""
    from mcp.server.transport_security import TransportSecuritySettings

    server = build_server(cfg)
    app = server.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        ),
        host="0.0.0.0",
    )
    return app, server.session_manager
