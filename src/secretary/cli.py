import argparse
import getpass
import json
import os
import secrets
import sys
from pathlib import Path
from uuid import uuid4

import httpx
from pydantic import ValidationError

from secretary.auth import Auth, hash_pin
from secretary.config import Settings
from secretary.storage import Memory, Redactor


def setup(path):
    from cryptography.fernet import Fernet

    path = Path(path)
    if path.exists():
        path.chmod(0o600)
        print(f"{path} существует. Права 0600 установлены.")
        return
    example = Path(".env.example").read_text()
    content = example.replace(
        "AUTH_BEARER_TOKEN=\n", f"AUTH_BEARER_TOKEN={secrets.token_urlsafe(48)}\n"
    )
    content = content.replace(
        "GOOGLE_TOKEN_ENCRYPTION_KEY=\n",
        f"GOOGLE_TOKEN_ENCRYPTION_KEY={Fernet.generate_key().decode()}\n",
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as file:
        file.write(content)
    Path("data").mkdir(mode=0o700, exist_ok=True)
    print(f"Создан {path}. Запустите сервер: uv run secretary serve")


def api_client(cfg):
    token = cfg.auth_bearer_token.get_secret_value()
    if not token and cfg.auth_enabled:
        token = getpass.getpass("Bearer token: ")
    return httpx.Client(
        base_url=cfg.app_public_url,
        headers={"Authorization": f"Bearer {token}", "A2A-Version": "1.0"},
        timeout=max(60, cfg.llm_timeout_seconds * (cfg.llm_max_retries + 1)),
    )


def rpc(client, method, params):
    result = client.post(
        "/a2a",
        json={"jsonrpc": "2.0", "id": uuid4().hex, "method": method, "params": params},
    )
    result.raise_for_status()
    payload = result.json()
    if "error" in payload:
        raise RuntimeError(
            f"A2A {payload['error'].get('code')}: {payload['error'].get('message')}"
        )
    return payload["result"]


def print_task_message(task):
    for part in task["status"].get("message", {}).get("parts", []):
        if "text" in part:
            print(part["text"])
        if "data" in part:
            print(json.dumps(part["data"], ensure_ascii=False, indent=2))


def chat(cfg, task_id=None):
    context_id = None
    with api_client(cfg) as client:
        client.get("/healthz", timeout=5).raise_for_status()
        if task_id:
            task = rpc(client, "GetTask", {"id": task_id, "historyLength": 0})
            context_id = task["contextId"]
            if task["status"]["state"] != "TASK_STATE_INPUT_REQUIRED":
                raise ValueError("Эта задача не ожидает ответа владельца.")
            print_task_message(task)
        for line in iter(lambda: input("Вы › ").strip(), "/exit"):
            if not line:
                continue
            message = {
                "role": "ROLE_USER",
                "messageId": uuid4().hex,
                "parts": [{"text": line}],
            }
            if context_id:
                message["contextId"] = context_id
            if task_id:
                message["taskId"] = task_id
            response = rpc(client, "SendMessage", {"message": message})
            task = response.get("task")
            if not task:
                print(response)
                continue
            context_id = task["contextId"]
            status = task["status"]
            task_id = (
                task["id"] if status["state"] == "TASK_STATE_INPUT_REQUIRED" else None
            )
            if task_id or status.get("message"):
                print_task_message(task)
            else:
                for artifact in task.get("artifacts", []):
                    if artifact.get("name") == "answer":
                        print(
                            "".join(part.get("text", "") for part in artifact["parts"])
                        )
                    elif any("raw" in part for part in artifact["parts"]):
                        print(
                            f"Вложение {artifact['name']} в задаче {task['id']}. Получите его через GetTask."
                        )


def ask(cfg, text):
    with api_client(cfg) as client:
        client.get("/healthz", timeout=5).raise_for_status()
        response = rpc(
            client,
            "SendMessage",
            {
                "message": {
                    "role": "ROLE_USER",
                    "messageId": uuid4().hex,
                    "parts": [{"text": text}],
                }
            },
        )
        task = response.get("task")
        if not task:
            print(response)
            return 0
        status = task["status"]
        state = status.get("state", "")
        if state != "TASK_STATE_COMPLETED":
            print_task_message(task)
            print(f"Задача не завершена: {state}", file=sys.stderr)
            return 1
        for artifact in task.get("artifacts", []):
            if artifact.get("name") == "answer":
                print("".join(part.get("text", "") for part in artifact["parts"]))
    return 0


def doctor(cfg):
    from openai import OpenAI

    from secretary.google_oauth import Google
    from secretary.maintenance import check_database

    checks = []

    def check(label, probe):
        try:
            probe()
            print(f"OK   {label}")
            checks.append(True)
        except Exception as exc:
            code = getattr(exc, "status_code", None) or getattr(
                getattr(exc, "resp", None), "status", None
            )
            print(
                f"FAIL {label} ({type(exc).__name__}{f', HTTP {code}' if code else ''})"
            )
            checks.append(False)

    def verify_config():
        if cfg.auth_enabled and not (
            cfg.auth_bearer_token.get_secret_value()
            or cfg.auth_allow_pin
            and cfg.auth_pin_hash.get_secret_value()
        ):
            raise ValueError("No authentication configured")
        if cfg.gmail_enabled or cfg.calendar_enabled or cfg.tasks_enabled:
            Google(cfg).cipher()

    check("Конфигурация", verify_config)
    check("SQLite и FTS5", lambda: check_database(cfg))
    models = list(
        dict.fromkeys(
            [
                cfg.llm_fast_model,
                *([cfg.llm_deep_model] if cfg.llm_routing_enabled else []),
            ]
        )
    )
    tool = {
        "type": "function",
        "function": {
            "name": "echo_probe",
            "description": "Return the probe value",
            "parameters": {
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
            },
        },
    }
    with OpenAI(
        base_url=cfg.llm_base_url,
        api_key=cfg.llm_api_key.get_secret_value() or "unused",
        timeout=min(cfg.llm_timeout_seconds, 30),
        max_retries=0,
    ) as client:
        listed = set()

        def catalog():
            listed.update(model.id for model in client.models.list())

        def tool_probe(model):
            messages = [
                {
                    "role": "user",
                    "content": "Call echo_probe exactly once with value secretary-probe. Do not write a plain text answer.",
                }
            ]
            output = {
                "max_completion_tokens"
                if cfg.llm_uses_max_completion_tokens
                else "max_tokens": 1024
            }
            first = client.chat.completions.create(
                model=model,
                messages=messages,
                tools=[tool],
                temperature=cfg.llm_temperature,
                **output,
            )
            calls = first.choices[0].message.tool_calls
            if not calls or len(calls) != 1 or calls[0].function.name != "echo_probe":
                raise ValueError("No valid tool call")
            if (
                json.loads(calls[0].function.arguments).get("value")
                != "secretary-probe"
            ):
                raise ValueError("Invalid tool arguments")
            reply = first.choices[0].message
            messages.extend(
                [
                    {
                        "role": "assistant",
                        "content": reply.content,
                        "tool_calls": [
                            call.model_dump(exclude_none=True) for call in calls
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": calls[0].id,
                        "content": "secretary-probe",
                    },
                ]
            )
            client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=cfg.llm_temperature,
                **output,
            )

        check("Сервер моделей /models", catalog)
        for model in models:
            if model in listed:
                print(f"OK   Модель {model} в каталоге")
            else:
                print(
                    f"INFO Модель {model} отсутствует в каталоге. Проверяется прямым вызовом."
                )
            check(f"Tool calling {model}", lambda m=model: tool_probe(m))
    google = Google(cfg)
    if cfg.gmail_enabled or cfg.calendar_enabled or cfg.tasks_enabled:
        check("Google OAuth", google.credentials)
    if cfg.gmail_enabled:
        check(
            "Gmail",
            lambda: (
                google.service("gmail", "v1").users().getProfile(userId="me").execute()
            ),
        )
    if cfg.calendar_enabled:
        check(
            "Calendar",
            lambda: (
                google.service("calendar", "v3")
                .calendarList()
                .list(maxResults=1)
                .execute()
            ),
        )
    if cfg.tasks_enabled:
        check(
            "Google Tasks",
            lambda: (
                google.service("tasks", "v1").tasklists().list(maxResults=1).execute()
            ),
        )
    with httpx.Client(base_url=cfg.app_public_url, timeout=5) as local:
        check("A2A /healthz", lambda: local.get("/healthz").raise_for_status())
        check(
            "Agent Card",
            lambda: local.get("/.well-known/agent-card.json").raise_for_status(),
        )
    return 0 if all(checks) else 1


def main():
    parser = argparse.ArgumentParser(prog="secretary")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("serve", "setup", "doctor", "status", "mcp"):
        sub.add_parser(name)
    sub.add_parser("chat").add_argument(
        "--task-id", help="Продолжить ожидающую задачу A2A."
    )
    ask_parser = sub.add_parser("ask", help="Одноразовый запрос без чата.")
    ask_parser.add_argument("text", help="Текст запроса владельца.")
    auth = sub.add_parser("auth").add_subparsers(dest="action", required=True)
    for name in ("google", "pin-hash", "revoke-all"):
        auth.add_parser(name)
    memory = sub.add_parser("memory").add_subparsers(dest="action", required=True)
    memory.add_parser("export")
    memory.add_parser("clear").add_argument("--confirm", choices=["CLEAR"])
    history = sub.add_parser("history").add_subparsers(dest="action", required=True)
    prune = history.add_parser("prune")
    prune.add_argument("--older-than-days", type=int, default=90)
    prune.add_argument("--confirm", choices=["PRUNE"], required=True)
    operations = sub.add_parser("operations").add_subparsers(
        dest="action", required=True
    )
    resolve = operations.add_parser("resolve")
    resolve.add_argument("operation_id")
    resolve.add_argument("outcome", choices=["applied", "not-applied"])
    resolve.add_argument("--confirm", choices=["VERIFIED"], required=True)
    for name in ("backup", "restore"):
        command = sub.add_parser(name)
        command.add_argument("directory", type=Path)
        if name == "restore":
            command.add_argument("--confirm", choices=["RESTORE"], required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        return run(args)
    except (EOFError, KeyboardInterrupt):
        return 0
    except httpx.ConnectError:
        print(
            "Сервер секретаря недоступен. Запустите `uv run secretary serve` в другом терминале "
            "или проверьте контейнер и APP_PUBLIC_URL.",
            file=sys.stderr,
        )
        return 1
    except ValidationError as exc:
        for error in exc.errors(include_input=False, include_context=False):
            print(
                f"{'.'.join(map(str, error['loc']))}: {error['msg']}", file=sys.stderr
            )
        return 1
    except Exception as exc:
        # External SDK exceptions may contain credentials, URLs or personal data.
        if (
            isinstance(exc, (ValueError, RuntimeError))
            and exc.__class__.__module__ == "builtins"
        ):
            message = Redactor(Settings())(str(exc))
        else:
            message = type(exc).__name__
        print(message, file=sys.stderr)
        return 1


def run(args):
    from secretary.maintenance import backup, offline, prune_history, restore

    if args.command == "setup":
        setup(".env")
        return 0
    cfg = Settings()
    if args.command == "serve":
        import uvicorn

        from secretary.main import configure_logging, create_app

        configure_logging(cfg)
        uvicorn.run(
            create_app(cfg),
            host=cfg.app_host,
            port=cfg.app_port,
            workers=1,
            access_log=False,
            log_config=None,
            proxy_headers=False,
        )
    elif args.command == "status":
        with httpx.Client(base_url=cfg.app_public_url, timeout=5) as client:
            print(client.get("/healthz").raise_for_status().json())
    elif args.command == "doctor":
        return doctor(cfg)
    elif args.command == "chat":
        chat(cfg, args.task_id)
    elif args.command == "ask":
        return ask(cfg, args.text)
    elif args.command == "mcp":
        from secretary.mcp_bridge import serve_mcp

        serve_mcp(cfg)
    elif args.command == "auth":
        from secretary.google_oauth import Google

        if args.action == "pin-hash":
            value = getpass.getpass("Новый PIN или секрет: ")
            if not 6 <= len(value) <= 128 or value != getpass.getpass("Повтор: "):
                raise ValueError(
                    "Секрет должен содержать 6–128 символов и совпадать при повторе."
                )
            print(f"AUTH_PIN_HASH='{hash_pin(value)}'")
        elif args.action == "revoke-all":
            print(f"Отозвано временных токенов: {Auth(cfg).revoke()}")
        elif args.action == "google":
            Google(cfg).authorize()
            print("Google OAuth сохранён и проверен.")
    elif args.command == "memory":
        memory = Memory(cfg.memory_db_path, cfg.memory_search_limit, Redactor(cfg))
        if args.action == "export":
            print(json.dumps(memory.export(), ensure_ascii=False, indent=2))
        elif args.confirm == "CLEAR":
            with offline(cfg):
                print(f"Удалено записей долгосрочной памяти: {memory.clear()}")
        else:
            raise ValueError("Для очистки укажите --confirm CLEAR.")
    elif args.command == "backup":
        with offline(cfg):
            backup(cfg, args.directory)
    elif args.command == "restore":
        restore(cfg, args.directory)
    elif args.command == "history":
        print(f"Удалено контекстов: {prune_history(cfg, args.older_than_days)}")
    elif args.command == "operations":
        from secretary.policy import Operations

        with offline(cfg):
            status = "succeeded" if args.outcome == "applied" else "not_applied"
            if not Operations(cfg).finish(args.operation_id, status):
                raise ValueError("Операция с неопределённым исходом не найдена.")
        print("Проверенный исход операции сохранён.")
    return 0
