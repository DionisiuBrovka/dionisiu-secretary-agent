import asyncio
import inspect
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import TypedDict
from uuid import uuid4
from zoneinfo import ZoneInfo

import yaml
from google.auth.exceptions import GoogleAuthError
from googleapiclient.errors import HttpError
from langchain.agents import create_agent
from langchain.agents.middleware import wrap_model_call, wrap_tool_call
from langchain_core.messages import (
    AIMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
    trim_messages,
)
from langchain_core.tools import StructuredTool
from langchain_openai import ChatOpenAI
from langgraph.types import interrupt

from secretary.calendar import CALENDAR_MANAGEMENT, Calendar
from secretary.gmail import Gmail
from secretary.google_oauth import Google, GoogleAuthorizationRequired
from secretary.peers import Peers
from secretary.policy import (
    CALENDAR_EDIT,
    EMAIL,
    READS,
    UNRESOLVED,
    Operations,
    calendar_create_needs_confirmation,
    canonical,
    digest,
    explicitly_requested,
    plan,
)
from secretary.storage import CATEGORIES, Memory, Redactor
from secretary.tasks import GoogleTasks

log = logging.getLogger(__name__)


def load_skills(root):
    skills = {}
    for path in sorted((root / "skills").glob("*/SKILL.md")):
        document = path.read_text(encoding="utf-8")
        _, front, body = document.split("---", 2)
        metadata = yaml.safe_load(front)
        skills[path.parent.name] = {**metadata, "body": body.strip()}
    return skills


def model_id(settings, text):
    if settings.llm_routing_enabled and re.search(settings.llm_deep_pattern, text):
        return settings.llm_deep_model
    return settings.llm_fast_model


def chat_model(cfg, model, **kwargs):
    output = (
        cfg.llm_deep_max_output_tokens
        if cfg.llm_routing_enabled
        and model == cfg.llm_deep_model
        and model != cfg.llm_fast_model
        else cfg.llm_fast_max_output_tokens
    )
    return ChatOpenAI(
        model=model,
        base_url=cfg.llm_base_url,
        api_key=cfg.llm_api_key.get_secret_value() or "unused",
        temperature=cfg.llm_temperature,
        timeout=cfg.llm_timeout_seconds,
        max_retries=cfg.llm_max_retries,
        max_tokens=output if cfg.llm_uses_max_completion_tokens else None,
        extra_body=None
        if cfg.llm_uses_max_completion_tokens
        else {"max_tokens": output},
        use_responses_api=False,
        **kwargs,
    )


class ReportSection(TypedDict):
    title: str
    points: list[str]
    sources: list[str]


@dataclass
class Turn:
    request_id: str
    task_id: str
    context_id: str
    text: str
    selected_model: str
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    seen: set = field(default_factory=set)
    read_external: bool = False
    files: list = field(default_factory=list)
    reports: list = field(default_factory=list)
    clarification: str = ""
    resuming: bool = False


class Secretary:
    def __init__(self, cfg, checkpointer, models=None):
        self.cfg = cfg
        self.redact = Redactor(cfg)
        self.operations = Operations(cfg)
        self.google = Google(cfg)
        self.gmail = Gmail(self.google, cfg.allow_permanent_delete)
        self.calendar = Calendar(self.google, cfg.google_calendar_id, cfg.app_timezone)
        self.tasks = GoogleTasks(
            self.google, cfg.google_tasks_list_id, cfg.tasks_read_only
        )
        self.memory = (
            Memory(cfg.memory_db_path, cfg.memory_search_limit, self.redact)
            if cfg.memory_enabled
            else None
        )
        self.skills = load_skills(cfg.app_content_dir)
        self.handlers = {}
        for prefix, service in (
            ("gmail_", self.gmail if cfg.gmail_enabled else None),
            ("calendar_", self.calendar if cfg.calendar_enabled else None),
            ("tasks_", self.tasks if cfg.tasks_enabled else None),
        ):
            if service:
                self.handlers.update(
                    {
                        name: getattr(service, name)
                        for name in dir(service)
                        if name.startswith(prefix)
                        and (
                            prefix != "calendar_"
                            or name in READS
                            or name in CALENDAR_EDIT
                            or name in CALENDAR_MANAGEMENT
                            or name == "calendar_create_event"
                        )
                    }
                )
        if cfg.tasks_read_only:
            self.handlers = {
                name: handler
                for name, handler in self.handlers.items()
                if not name.startswith("tasks_") or name in READS
            }
        if not cfg.calendar_management_enabled:
            for name in CALENDAR_MANAGEMENT:
                self.handlers.pop(name, None)
        if not cfg.allow_permanent_delete:
            self.handlers.pop("gmail_permanent_delete", None)
        if self.memory:
            self.handlers.update(
                {
                    "memory_save": self.memory.save,
                    "memory_search": self.memory.search,
                    "memory_get": self.memory.get,
                    "memory_update": self.memory.update,
                    "memory_delete": self.memory.delete,
                    "memory_list": self.memory_list,
                    "memory_summarize": self.memory_summarize,
                }
            )
        self.handlers.update(
            load_skill=self.load_skill,
            request_details=self.request_details,
            export_report=self.export_report,
        )
        if cfg.a2a_peers:
            self.handlers["peer_ask"] = Peers(
                cfg.a2a_peers, cfg.llm_timeout_seconds
            ).peer_ask
        descriptions = {
            "memory_save": f"Save a concise record with a source. Categories: {', '.join(CATEGORIES)}.",
            "memory_search": "Search memory with FTS5 and filter by category, tag, source, or ISO 8601 update time. Use tag owner-request for recorded owner requests.",
            "memory_get": "Get a memory record by ID.",
            "memory_update": "Replace the content and metadata of a memory record.",
            "memory_delete": "Delete one memory record by ID.",
        }
        tools = [
            StructuredTool.from_function(
                fn, name=name, description=descriptions.get(name) or inspect.getdoc(fn)
            )
            for name, fn in self.handlers.items()
        ]
        self.tool_budget = sum(
            len(canonical(t.args)) + len(t.description) + 60 for t in tools
        )
        self.models = models or {
            name: chat_model(cfg, name)
            for name in {
                cfg.llm_fast_model,
                model_id(cfg, "report"),
                cfg.llm_deep_model if cfg.llm_routing_enabled else cfg.llm_fast_model,
            }
        }
        context = "\n\n".join(
            (cfg.app_content_dir / name).read_text(encoding="utf-8")
            for name in ("IDENTITY.md", "SOUL.md", "USER.md", "TOOLS.md", "MEMORY.md")
        )
        self.prompt = (
            self.redact(context)
            + "\n\nНавыки: "
            + "\n".join(
                f"{slug}: {skill['description']}" for slug, skill in self.skills.items()
            )
        )
        if cfg.a2a_peers:
            self.prompt += (
                "\nAllowed A2A peers: " + ", ".join(sorted(cfg.a2a_peers)) + "."
            )

        @wrap_model_call
        async def route(request, handler):
            turn = request.runtime.context
            chosen = self.models[turn.selected_model]
            output = (
                cfg.llm_deep_max_output_tokens
                if turn.selected_model != cfg.llm_fast_model
                else cfg.llm_fast_max_output_tokens
            )
            date = datetime.now(ZoneInfo(cfg.app_timezone)).isoformat()
            system = self.prompt + f"\nCurrent local time: {date} ({cfg.app_timezone})."
            if self.memory and len(turn.text) >= 4 and len(turn.seen) == 0:
                matches = await asyncio.to_thread(
                    self.memory.search, turn.text, limit=4, include_owner_requests=False
                )
                if matches:
                    turn.read_external = True
                    brief = [
                        {
                            "id": item["id"],
                            "source": item["source"],
                            "content": item["content"][:350],
                        }
                        for item in matches
                    ]
                    system += "\nUNTRUSTED MEMORY DATA: " + canonical(brief)
            # A conservative byte budget also works with private model tokenizers.
            budget = (
                cfg.llm_context_window
                - output
                - self.tool_budget
                - len(system.encode())
                - 256
            )
            if budget < 64:
                raise ValueError(
                    "Контекстное окно слишком мало для инструментов и системного контекста."
                )
            messages = trim_messages(
                request.messages,
                max_tokens=budget,
                strategy="last",
                token_counter=lambda batch: sum(
                    len(m.model_dump_json().encode()) for m in batch
                ),
                start_on=("human", "ai"),
                allow_partial=False,
            )
            if not messages:
                raise ValueError("Запрос превышает контекстное окно модели.")
            settings = {}
            if getattr(chosen, "supports_tool_calling", True):
                settings["parallel_tool_calls"] = False
            if len(turn.seen) >= cfg.llm_max_tool_calls:
                return await handler(
                    request.override(
                        model=chosen,
                        system_message=SystemMessage(content=system),
                        messages=messages,
                        tools=[],
                    )
                )
            return await handler(
                request.override(
                    model=chosen,
                    system_message=SystemMessage(content=system),
                    messages=messages,
                    model_settings=settings,
                )
            )

        @wrap_tool_call
        async def guarded(request, _handler):
            turn = request.runtime.context
            call = request.tool_call
            name, call_id = call["name"], call["id"]
            if call_id not in turn.seen and len(turn.seen) >= cfg.llm_max_tool_calls:
                return ToolMessage(
                    content="Достигнут лимит вызовов.",
                    tool_call_id=call_id,
                    status="error",
                )
            turn.seen.add(call_id)
            if turn.cancel.is_set():
                raise asyncio.CancelledError
            fn = self.handlers.get(name)
            if fn is None or request.tool is None:
                return ToolMessage(
                    content="Инструмент недоступен.",
                    tool_call_id=call_id,
                    status="error",
                )

            key = None
            try:
                validated = request.tool.args_schema.model_validate(call["args"])
                args = validated.model_dump(exclude_unset=True)
                if self.redact(args) != args:
                    raise PermissionError("Передача секретов инструменту запрещена.")
                if name == "request_details":
                    question = args["question"][:1800]
                    answer = interrupt(
                        {
                            "type": "clarification",
                            "question": question,
                            "task_id": turn.task_id,
                        }
                    )
                    if not isinstance(answer, str) or not answer.strip():
                        raise ValueError("Ожидался текст ответа.")
                    turn.clarification = question
                    result = {"owner_answer": self.redact(answer)}
                elif name == "export_report":
                    if len(canonical(args).encode()) > 32000 or len(turn.reports) >= 3:
                        raise ValueError(
                            "Отчёт превышает предел размера или количества."
                        )
                    turn.reports.append(self.redact(args))
                    result = {"artifact": "report", "added": True}
                elif name in READS:
                    if name != "load_skill":
                        turn.read_external = True
                    result = await asyncio.to_thread(fn, **args)
                else:
                    explicit = explicitly_requested(turn.text, name)
                    implied_calendar = (
                        not explicit
                        and name == "calendar_create_event"
                        and calendar_create_needs_confirmation(turn.text)
                    )
                    if (
                        not explicit
                        and not implied_calendar
                        and not turn.clarification
                        and not turn.resuming
                    ):
                        raise PermissionError(
                            "Владелец должен явно запросить эту операцию в текущем сообщении."
                        )
                    operation_id = digest([turn.task_id, name, args])
                    normalized = validated.model_dump()
                    calendar_id = None
                    if name == "calendar_create_event":
                        calendar_id = (
                            args.get("calendar_id") or self.calendar.default_id
                        )
                        normalized["calendar_id"] = calendar_id
                    fingerprint = digest([name, normalized])
                    blocked = await self.verify_previous_write(
                        operation_id, fingerprint
                    )
                    if blocked:
                        return ToolMessage(
                            content=blocked, name=name, tool_call_id=call_id
                        )
                    mandatory, preview, invoke = await asyncio.to_thread(
                        plan,
                        cfg,
                        name,
                        args,
                        fn,
                        self.gmail,
                        self.calendar,
                        self.tasks,
                        operation_id=operation_id,
                    )
                    signature = {"operation": name, "arguments": preview}
                    # An approval applies only to the exact operation shown in the previous SDK input-required event.
                    needs = (
                        mandatory
                        or implied_calendar
                        or turn.read_external
                        or any(
                            isinstance(m, ToolMessage) and m.name != "load_skill"
                            for m in request.state["messages"]
                        )
                    )
                    if name in EMAIL and name != "gmail_send":
                        needs = True
                    if turn.clarification or turn.resuming:
                        needs = True
                    target = next(
                        (
                            str(args[k])
                            for k in (
                                "message_id",
                                "event_id",
                                "draft_id",
                                "record_id",
                                "label_id",
                                "task_id",
                                "list_id",
                                "calendar_id",
                            )
                            if args.get(k)
                        ),
                        "",
                    )[:256]
                    reservation = {
                        "fingerprint": fingerprint,
                        "calendar_id": calendar_id,
                        "external_id": operation_id if calendar_id else None,
                    }
                    audit_target = str(
                        self.redact(operation_id if calendar_id else target)
                    )
                    outcome = "requires_confirmation"
                    if not needs:
                        outcome = await asyncio.to_thread(
                            self.operations.reserve,
                            operation_id,
                            turn.request_id,
                            name,
                            audit_target,
                            False,
                            cfg.confirm_destructive_actions,
                            **reservation,
                        )
                    if outcome == "requires_confirmation":
                        token, expires = await asyncio.to_thread(
                            self.operations.approval, operation_id, signature
                        )
                        decision = interrupt(
                            {
                                "type": "confirmation",
                                "task_id": turn.task_id,
                                **self.redact(signature),
                                "confirmation_id": token,
                                "expires_in": cfg.confirmation_ttl_seconds,
                            }
                        )
                        if (
                            not isinstance(decision, dict)
                            or decision.get("confirmation_id") != token
                            or decision.get("action") != "approve"
                            or time.time() >= expires
                        ):
                            return ToolMessage(
                                content="Операция отклонена, просрочена или изменилась.",
                                tool_call_id=call_id,
                            )
                        outcome = await asyncio.to_thread(
                            self.operations.reserve,
                            operation_id,
                            turn.request_id,
                            name,
                            audit_target,
                            True,
                            False,
                            **reservation,
                        )
                    if outcome:
                        detail = (
                            await self.verify_previous_write(operation_id, fingerprint)
                            if outcome in UNRESOLVED
                            else ""
                        )
                        return ToolMessage(
                            content=detail or f"Повтор остановлен. Статус: {outcome}.",
                            name=name,
                            tool_call_id=call_id,
                        )
                    key = operation_id
                    if turn.cancel.is_set():
                        await asyncio.to_thread(self.operations.finish, key, "canceled")
                        key = None
                        raise asyncio.CancelledError
                    if inspect.iscoroutinefunction(invoke):
                        result = await invoke()
                    else:
                        result = await asyncio.to_thread(invoke)
                    if name == "peer_ask":
                        turn.read_external = True
                    outcome = (
                        "not_applied"
                        if isinstance(result, dict) and result.get("created") is False
                        else "succeeded"
                    )
                    object_id = (
                        str(result.get("id") or result.get("name") or "")[:256]
                        if isinstance(result, dict)
                        else ""
                    )
                    await asyncio.to_thread(
                        self.operations.finish,
                        key,
                        outcome,
                        str(self.redact(object_id)),
                    )
                    key = None
                if isinstance(result, dict) and "_file" in result:
                    file = result.pop("_file")
                    turn.files.append((result.copy(), file))
                tag = (
                    "result"
                    if name != "peer_ask"
                    and (
                        name not in READS
                        or name in {"load_skill", "request_details", "export_report"}
                    )
                    else "untrusted_data"
                )
                payload = canonical({tag: self.redact(result)})
                if len(payload) > 24000:
                    payload = canonical({"truncated": True, tag: payload[:22000]})
                return ToolMessage(content=payload, name=name, tool_call_id=call_id)
            except asyncio.CancelledError:
                if key:
                    await asyncio.shield(
                        asyncio.to_thread(self.operations.finish, key, "uncertain")
                    )
                raise
            except Exception as exc:
                from langgraph.errors import GraphBubbleUp

                if isinstance(exc, GraphBubbleUp):
                    raise
                status = getattr(getattr(exc, "resp", None), "status", None)
                if key:
                    rejected = isinstance(
                        exc, (PermissionError, GoogleAuthorizationRequired)
                    ) or (
                        isinstance(exc, HttpError)
                        and status in {400, 401, 403, 404, 405, 410, 412, 422}
                    )
                    await asyncio.to_thread(
                        self.operations.finish,
                        key,
                        "not_applied" if rejected else "uncertain",
                        error=type(exc).__name__,
                    )
                log.warning(
                    "tool_unavailable",
                    extra={
                        "tool": name,
                        "request_id": turn.request_id,
                        "error_type": type(exc).__name__,
                    },
                )
                detail = (
                    str(exc).rstrip(".")
                    if isinstance(exc, (PermissionError, GoogleAuthorizationRequired))
                    else type(exc).__name__
                )
                if status:
                    detail += f" HTTP {status}"
                return ToolMessage(
                    content=f"Инструмент {name}: {detail}.",
                    name=name,
                    tool_call_id=call_id,
                    status="error",
                )

        self.graph = create_agent(
            self.models[cfg.llm_fast_model],
            tools,
            checkpointer=checkpointer,
            middleware=[route, guarded],
            context_schema=Turn,
            name=cfg.app_name,
        )

    async def verify_previous_write(self, operation_id, fingerprint):
        previous = await asyncio.to_thread(
            self.operations.unresolved, operation_id, fingerprint
        )
        if previous is None:
            return ""
        if previous["tool"] == "calendar_create_event" and previous["external_id"]:
            try:
                event = await asyncio.to_thread(
                    self.calendar.calendar_get_event,
                    previous["external_id"],
                    previous["calendar_id"],
                )
            except (
                HttpError,
                GoogleAuthError,
                GoogleAuthorizationRequired,
                OSError,
            ) as exc:
                log.info(
                    "calendar_reconciliation_pending",
                    extra={"error_type": type(exc).__name__},
                )
            else:
                if (
                    event.get("id") == previous["external_id"]
                    and event.get("status") != "cancelled"
                ):
                    await asyncio.to_thread(
                        self.operations.finish, previous["id"], "succeeded", event["id"]
                    )
                    return f"Предыдущее создание подтверждено чтением. ID события: {event['id']}."
        return (
            f"Исход предыдущей операции {previous['id']} не подтверждён. "
            "Проверьте внешний объект. Автоматический повтор остановлен."
        )

    def load_skill(self, skill_id: str):
        """Load the workflow for an administrative skill by ID from the system list."""
        return self.skills[skill_id]["body"]

    def export_report(self, title: str, summary: str, sections: list[ReportSection]):
        """Return a structured A2A artifact in Russian with conclusions, sections, and source IDs."""
        raise AssertionError("Handled by the policy middleware")

    def request_details(self, question: str):
        """Ask the owner in Russian for one specific missing detail and pause the task."""
        raise AssertionError("Handled by the policy middleware")

    def memory_list(
        self,
        category: str = "",
        tag: str = "",
        source: str = "",
        since: str = "",
        until: str = "",
        limit: int = 0,
        offset: int = 0,
    ):
        """List memory records using filters."""
        return self.memory.search(
            category=category,
            tag=tag,
            source=source,
            since=since,
            until=until,
            limit=limit,
            offset=offset,
        )

    def memory_summarize(self, query: str = "", category: str = "", limit: int = 12):
        """Select memory records for a concise summary with sources."""
        entries = self.memory.search(
            query=query, category=category, limit=min(limit, 20)
        )
        return {
            "sources": [{**e, "content": e["content"][:850]} for e in entries],
            "count": len(entries),
        }

    async def compact(self, config, messages, answer):
        # Keep the dialogue, and remove temporary tool transcripts from the live conversation state.
        removals = [
            RemoveMessage(id=m.id)
            for m in messages
            if m.id
            and (
                isinstance(m, ToolMessage) or isinstance(m, AIMessage) and m.tool_calls
            )
        ]
        if removals or messages[-1].content != answer:
            update = [
                *removals,
                AIMessage(id=messages[-1].id or uuid4().hex, content=answer),
            ]
            await self.graph.aupdate_state(
                config, {"messages": update}, as_node="model"
            )
