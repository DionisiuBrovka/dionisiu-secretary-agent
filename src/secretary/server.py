import asyncio
import logging
import re
from contextlib import aclosing
from uuid import uuid4

from a2a.helpers import new_data_part, new_raw_part, new_task, new_text_part
from a2a.server.agent_execution import AgentExecutor
from a2a.server.tasks import TaskUpdater
from a2a.types import Part, Role, TaskState
from google.protobuf.json_format import MessageToDict
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage
from langgraph.types import Command

from secretary.agent import Turn, model_id
from secretary.gmail import decode

log = logging.getLogger(__name__)
IDENTIFIER = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")


def decision_from(parts, pending):
    data = [MessageToDict(p.data) for p in parts if p.HasField("data")]
    if len(data) == 1 and isinstance(data[0], dict):
        decision = data[0]
    else:
        text = "\n".join(p.text for p in parts if p.HasField("text")).strip()
        match = re.fullmatch(r"/(approve|reject) ([a-f0-9]{32})", text)
        decision = {"action": match[1], "confirmation_id": match[2]} if match else {}
    if (
        decision.get("action") in {"approve", "reject"}
        and decision.get("confirmation_id") == pending["confirmation_id"]
    ):
        return {
            "action": decision["action"],
            "confirmation_id": pending["confirmation_id"],
        }
    return None


class Executor(AgentExecutor):
    def __init__(self, store):
        self.store = store
        self.agent = None
        self.locks = [asyncio.Lock() for _ in range(64)]
        self.running = {}

    async def execute(self, context, event_queue):
        task_id, context_id = context.task_id, context.context_id
        updater = TaskUpdater(event_queue, task_id, context_id)
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task(task_id, context_id, TaskState.TASK_STATE_SUBMITTED)
            )
        try:
            async with self.locks[hash(context_id) % len(self.locks)]:
                await updater.start_work()
                await self._execute(context, updater)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error(
                "execution_failed",
                extra={
                    "request_id": context.message.message_id if context.message else "",
                    "error_type": type(exc).__name__,
                },
            )
            await updater.failed(
                updater.new_agent_message(
                    [
                        new_text_part(
                            "Не удалось выполнить задачу. Проверьте подключения командой secretary doctor."
                        )
                    ]
                )
            )
        finally:
            self.running.pop(task_id, None)

    async def _execute(self, context, updater):
        agent = self.agent
        msg = context.message
        task_id, context_id = context.task_id, context.context_id

        def response(text, data=None):
            return updater.new_agent_message(
                [new_text_part(text), *([new_data_part(data)] if data else [])]
            )

        if (
            msg.role != Role.ROLE_USER
            or not all(
                IDENTIFIER.fullmatch(value or "")
                for value in (msg.message_id, context_id, task_id)
            )
            or any(not (p.HasField("text") or p.HasField("data")) for p in msg.parts)
        ):
            await updater.reject(
                response(
                    "Требуется сообщение роли USER с текстом или данными подтверждения и допустимыми идентификаторами."
                )
            )
            return
        text = agent.redact(context.get_user_input()).strip()
        if len(text.encode()) > 32000:
            await updater.reject(response("Сообщение превышает 32 КиБ."))
            return
        config = {
            "configurable": {"thread_id": context_id},
            "recursion_limit": agent.cfg.llm_max_tool_calls * 3 + 16,
        }
        graph = agent.graph
        snapshot = await graph.aget_state(config)
        pending = snapshot.interrupts[0].value if snapshot.interrupts else None
        if pending and pending.get("task_id") != task_id:
            former = await self.store.get(pending["task_id"], context.call_context)
            if former and former.status.state == TaskState.TASK_STATE_INPUT_REQUIRED:
                await updater.reject(
                    response(
                        "Сначала продолжите или отмените ожидающую задачу.",
                        {"task_id": pending["task_id"]},
                    )
                )
                return
            messages = snapshot.values.get("messages", [])
            boundary = next(
                (
                    i
                    for i in range(len(messages) - 1, -1, -1)
                    if isinstance(messages[i], HumanMessage)
                ),
                len(messages),
            )
            removals = [RemoveMessage(id=m.id) for m in messages[boundary:] if m.id]
            if removals:
                await graph.aupdate_state(
                    config, {"messages": removals}, as_node="model"
                )
            pending = None
        if pending:
            if pending["type"] == "confirmation":
                decision = decision_from(msg.parts, pending)
                if decision is None:
                    await self._input(updater, pending)
                    return
            else:
                if not text:
                    await self._input(updater, pending)
                    return
                decision = text
            input_value = Command(resume=decision)
        elif text and not text.startswith(("/approve ", "/reject ")):
            input_value = {"messages": [HumanMessage(content=text, id=msg.message_id)]}
        else:
            await updater.reject(response("Начните задачу текстовым сообщением."))
            return

        def remember():
            if (
                agent.memory
                and text
                and (not pending or pending["type"] == "clarification")
            ):
                agent.memory.remember_request(msg.message_id, task_id, text)

        repeat = await asyncio.to_thread(
            agent.operations.register_turn, msg.message_id, task_id, remember
        )
        if repeat:
            if pending and repeat == task_id:
                await self._input(updater, pending)
            else:
                await updater.reject(
                    response(
                        "Сообщение уже принято. Получите исходную задачу через GetTask.",
                        {"task_id": repeat},
                    )
                )
            return
        routing_text = text
        if pending:
            previous = next(
                (
                    m.content
                    for m in reversed(snapshot.values.get("messages", []))
                    if isinstance(m, HumanMessage) and isinstance(m.content, str)
                ),
                "",
            )
            routing_text = previous or text
        turn = Turn(
            msg.message_id,
            task_id,
            context_id,
            text,
            model_id(agent.cfg, routing_text),
            resuming=bool(pending),
        )
        self.running[task_id] = turn
        waiting = None
        stream = graph.astream(
            input_value, config, context=turn, stream_mode="updates", durability="sync"
        )
        async with aclosing(stream):
            async for event in stream:
                if "__interrupt__" in event:
                    waiting = event["__interrupt__"][0].value
                elif "tools" in event:
                    await updater.start_work()
        if waiting:
            await self._input(updater, waiting)
            return
        result = await graph.aget_state(config)
        messages = result.values.get("messages", [])
        if not messages or not isinstance(messages[-1], AIMessage):
            raise RuntimeError("Graph did not return an answer")
        final = messages[-1]
        answer = (
            final.content
            if isinstance(final.content, str)
            else "\n".join(
                b.get("text", "")
                for b in final.content
                if isinstance(b, dict) and b.get("type") == "text"
            )
        )
        answer = (
            str(agent.redact(answer)).strip() or "Модель не вернула текстовый ответ."
        )
        for metadata, encoded in turn.files:
            filename = str(agent.redact(metadata.get("filename") or "attachment"))
            await updater.add_artifact(
                [new_raw_part(decode(encoded), metadata.get("mime_type"), filename)],
                name=filename,
                last_chunk=True,
            )
        for start in range(0, len(answer), 2048):
            await updater.add_artifact(
                [new_text_part(answer[start : start + 2048])],
                artifact_id=msg.message_id,
                name="answer",
                append=start > 0,
                last_chunk=start + 2048 >= len(answer),
            )
        for report in turn.reports:
            await updater.add_artifact(
                [new_data_part(report)], name="report", last_chunk=True
            )
        await updater.add_artifact(
            [
                new_data_part(
                    {
                        "request_id": msg.message_id,
                        "tool_calls": len(turn.seen),
                        "model": turn.selected_model,
                    }
                )
            ],
            artifact_id=uuid4().hex,
            name="execution",
            last_chunk=True,
        )
        await agent.compact(config, messages, answer)
        await updater.complete()

    @staticmethod
    async def _input(updater, pending):
        data = {k: v for k, v in pending.items() if k != "task_id"}
        if data["type"] == "confirmation":
            text = (
                f"Подтвердите {data['operation']}. Проверьте аргументы в приложенных данных.\n"
                f"/approve {data['confirmation_id']} или /reject {data['confirmation_id']}"
            )
        else:
            text = data["question"]
        await updater.requires_input(
            updater.new_agent_message([new_text_part(text), new_data_part(data)])
        )

    async def cancel(self, context, event_queue):
        turn = self.running.get(context.task_id)
        if turn:
            turn.cancel.set()
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.cancel(
            updater.new_agent_message(
                [
                    Part(
                        text="Задача остановлена. Уже переданные внешнему API операции могут завершиться."
                    )
                ]
            )
        )
