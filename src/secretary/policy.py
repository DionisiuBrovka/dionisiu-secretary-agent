import hashlib
import json
import logging
import re
import sqlite3
import time
from functools import partial
from uuid import uuid4

from secretary.calendar import CALENDAR_MANAGEMENT
from secretary.storage import database, now

log = logging.getLogger(__name__)
UNRESOLVED = ("started", "uncertain")

READS = frozenset(
    """
gmail_search gmail_list_inbox gmail_list_unread gmail_get_message gmail_get_thread
gmail_list_labels gmail_get_attachment calendar_list calendar_get_events calendar_get_event
calendar_search calendar_find_free_time calendar_check_conflicts calendar_list_colors calendar_list_instances
memory_search memory_get memory_list memory_summarize
tasks_list_tasklists tasks_list_tasks tasks_get_task
load_skill request_details export_report
""".split()
)
EMAIL = {"gmail_send", "gmail_reply", "gmail_forward"}
CALENDAR_EDIT = {
    "calendar_update_event",
    "calendar_delete_event",
    "calendar_manage_attendees",
    "calendar_manage_reminders",
    "calendar_move_event",
    "calendar_respond_to_event",
}
DESTRUCTIVE = {
    "gmail_delete_draft",
    "calendar_delete_event",
    "memory_delete",
    "tasks_delete_task",
}
DOMAINS = {
    "gmail": r"письм|почт|черновик|переписк|ответ|отправ|email|draft|mail|inbox|reply|forward",
    "calendar": r"встреч|событ|календар|напоминан|пригла[шс]|карточк|meeting|event|calend|appointment|remind|schedule|invite",
    "tasks": r"задач|дело|дела|todo|to-do|\btasks?\b",
    "peer": r"агент|agent",
    "memory": r"памят|запом|предпочт|memory|remember|forget",
}
VERBS = {
    "create": r"добав|созда|созд|заплан|назнач|состав|подготов|напиш|create|add|draft|schedule|write",
    "modify": r"измен|обнов|редакт|перенес|перенос|замен|отмет|сними|пометь|заверш|закреп|откреп|перемест|приглас|покрас|перекрас|раскрас|сдела|поменя|установ|переимен|скрой|скрыть|update|edit|move|mark|pin|unpin|complete|replace|invite|recolor|colou?r|change|set|rename|hide",
    "delete": r"удал|отмен|убери|забуд|delete|cancel|trash|remove|forget",
    "archive": r"архив|archive",
    "restore": r"восстанов|restore|untrash",
    "send": r"отправ|пошли|высл|send",
    "reply": r"ответь|ответи|reply|respond",
    "forward": r"перешл|пересл|forward",
    "ask": r"попрос|спрос|поруч|передай|ask|delegate|request",
    "save": r"запом|сохран|save|remember",
    "complete": r"заверш|закро|выполни|отмет|верни|переоткро|complete|mark|reopen",
    "respond": r"ответ|прими|принять|отклони|отклонить|подтверди|rsvp|respond|accept|decline",
    "subscribe": r"подпиш|подпис|подключ|добав|subscribe|add",
    "unsubscribe": r"отпиш|отпис|отключ|убери|удали|unsubscribe|remove",
}
NONCOMMAND = re.compile(
    r"(?i)^(?:можно ли|как |почему |что |когда |кто |найди|покажи|прочитай|проверь|проанализируй|объясни|if |how |why |what |find |show |check |analy[sz]e |explain )|\b(?:не|never|don't|do not)\s+\w+"
)
COMMANDS = {
    "peer_ask": "ask",
    "gmail_send": "send",
    "gmail_reply": "reply",
    "gmail_forward": "forward",
    "gmail_archive": "archive",
    "gmail_restore": "restore",
    "gmail_trash": "delete",
    "gmail_permanent_delete": "delete",
    "calendar_delete_event": "delete",
    "calendar_delete_calendar": "delete",
    "calendar_respond_to_event": "respond",
    "calendar_subscribe": "subscribe",
    "calendar_unsubscribe": "unsubscribe",
    "gmail_delete_draft": "delete",
    "memory_delete": "delete",
    "memory_save": "save",
    "tasks_delete_task": "delete",
    "tasks_delete_tasklist": "delete",
    "tasks_set_completed": "complete",
}


def explicitly_requested(text, tool):
    domain, action = tool.split("_", 1)
    if domain not in DOMAINS or NONCOMMAND.search(text.strip()):
        return False
    verb = COMMANDS.get(tool, "create" if action.startswith("create") else "modify")
    head = re.sub(r"(?i)^\s*(?:пожалуйста[, ]+|please[, ]+)", "", text.strip())
    if tool == "tasks_delete_tasklist":
        return bool(
            re.match(
                r"(?i)^(?:(?:а|и|тогда)\s+)*(?:удали(?:те)?|убери(?:те)?|delete|remove)\s+"
                r"(?:(?:в|из|from)\s+Google\s+Tasks\s+)?"
                r"(?:(?:и|сам[иёу]?|сам[ыи]х|этот|эти|все|оба|обе|пустой|пустые|the|all|empty|task)\s+)*"
                r"(?:спис(?:ок|ки)|lists?)\b",
                head,
            )
        )
    if tool == "calendar_delete_calendar":
        return bool(
            re.match(
                r"(?i)^(?:удали(?:те)?|убери(?:те)?|delete|remove)\s+"
                r"(?:(?:весь|сам|самостоятельный|the|entire|secondary)\s+)*календарь\b"
                r"|^(?:delete|remove)\s+(?:(?:the|entire|secondary)\s+)*calendar\b(?!\s+events?\b)",
                head,
            )
        )
    actions = VERBS[verb]
    if tool in {
        "calendar_manage_attendees",
        "calendar_manage_reminders",
        "calendar_update_event",
    }:
        actions += "|" + VERBS["create"]
    return bool(
        re.match(actions, head, re.IGNORECASE)
        and re.search(DOMAINS[domain], text, re.IGNORECASE)
    )


def calendar_create_needs_confirmation(text):
    """Recognize a dated command with an implied calendar destination."""
    head = re.sub(r"(?i)^\s*(?:пожалуйста[, ]+|please[, ]+)", "", text.strip())
    return bool(
        not NONCOMMAND.search(head)
        and re.match(
            r"(?i)^(?:добавь|запиши|внеси|забронируй|запланируй|add|book|schedule)\b",
            head,
        )
        and re.search(
            r"(?i)\b(?:числ[аое]|сегодня|завтра|послезавтра|понедельник|вторник|среду|четверг|"
            r"пятницу|субботу|воскресенье|today|tomorrow)\b|\b\d{1,2}:\d{2}\b|\b\d{4}-\d{2}-\d{2}\b",
            head,
        )
        and not re.search(r"замет|чек.?лист|\bnote\b|checklist", head, re.IGNORECASE)
        and not any(
            re.search(DOMAINS[domain], head, re.IGNORECASE)
            for domain in ("gmail", "memory", "peer", "tasks")
        )
    )


def canonical(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


class Operations:
    def __init__(self, cfg):
        self.cfg = cfg
        self.path = cfg.control_db_path
        with database(self.path) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS operations (
                    id TEXT PRIMARY KEY, request_id TEXT NOT NULL, tool TEXT NOT NULL, target TEXT,
                    confirmed INTEGER NOT NULL, status TEXT NOT NULL, error TEXT, at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS turns (id TEXT PRIMARY KEY, task TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS approvals (
                    id TEXT PRIMARY KEY, signature TEXT NOT NULL, token TEXT NOT NULL, expires REAL NOT NULL
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            columns = {
                row["name"] for row in db.execute("PRAGMA table_info(operations)")
            }
            for name in ("fingerprint", "calendar_id", "external_id"):
                if name not in columns:
                    db.execute(f"ALTER TABLE operations ADD COLUMN {name} TEXT")
            db.execute(
                "CREATE INDEX IF NOT EXISTS operations_fingerprint ON operations(fingerprint, status)"
            )
            db.execute("CREATE TABLE IF NOT EXISTS audit_pending (id TEXT PRIMARY KEY)")
            if cfg.audit_enabled and "fingerprint" not in columns:
                db.execute(
                    "INSERT OR IGNORE INTO audit_pending SELECT id FROM operations"
                )
        self.flush_audit()

    def register_turn(self, message_id, task_id, on_accept=None):
        with database(self.path) as db:
            row = db.execute(
                "INSERT OR IGNORE INTO turns VALUES (?,?)", (message_id, task_id)
            )
            if row.rowcount:
                if on_accept:
                    on_accept()
                return None
            return db.execute(
                "SELECT task FROM turns WHERE id=?", (message_id,)
            ).fetchone()[0]

    def approval(self, key, payload):
        signature = digest(payload)
        clock = time.time()
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT signature,token,expires FROM approvals WHERE id=?", (key,)
            ).fetchone()
            if row and row["signature"] == signature:
                return row["token"], row["expires"]
            token, expires = uuid4().hex, clock + self.cfg.confirmation_ttl_seconds
            db.execute(
                "INSERT OR REPLACE INTO approvals VALUES (?,?,?,?)",
                (key, signature, token, expires),
            )
            return token, expires

    def reserve(
        self,
        key,
        request_id,
        tool,
        target,
        confirmed,
        max_unconfirmed,
        *,
        fingerprint=None,
        calendar_id=None,
        external_id=None,
    ):
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT status FROM operations WHERE id=?", (key,)
            ).fetchone()
            if previous:
                return previous["status"]
            if (
                fingerprint
                and db.execute(
                    "SELECT 1 FROM operations WHERE fingerprint=? AND status IN (?,?)",
                    (fingerprint, *UNRESOLVED),
                ).fetchone()
            ):
                return "uncertain"
            if (
                not confirmed
                and max_unconfirmed
                and db.execute(
                    "SELECT 1 FROM operations WHERE request_id=? AND confirmed=0",
                    (request_id,),
                ).fetchone()
            ):
                return "requires_confirmation"
            db.execute(
                """INSERT INTO operations
                   (id, request_id, tool, target, confirmed, status, at, fingerprint, calendar_id, external_id)
                   VALUES (?,?,?,?,?,'started',?,?,?,?)""",
                (
                    key,
                    request_id,
                    tool,
                    target,
                    int(confirmed),
                    now(),
                    fingerprint,
                    calendar_id,
                    external_id,
                ),
            )
            self._queue_audit(db, key)
        self.flush_audit(key)
        return None

    def _queue_audit(self, db, key):
        if self.cfg.audit_enabled:
            db.execute("INSERT OR IGNORE INTO audit_pending VALUES (?)", (key,))

    def flush_audit(self, key=None):
        if not self.cfg.audit_enabled:
            return
        try:
            with database(self.path) as source:
                source.execute("BEGIN IMMEDIATE")
                where = "WHERE o.id=?" if key else ""
                rows = source.execute(
                    f"""SELECT o.id, request_id, tool, target, confirmed, status, error, at
                        FROM audit_pending p JOIN operations o ON o.id=p.id {where}""",
                    (key,) if key else (),
                ).fetchall()
                with database(self.cfg.audit_db_path) as dest:
                    dest.execute("""
                        CREATE TABLE IF NOT EXISTS audit (id TEXT PRIMARY KEY, request_id TEXT NOT NULL,
                            tool TEXT NOT NULL, target TEXT, confirmed INTEGER NOT NULL,
                            status TEXT NOT NULL, error TEXT, at TEXT NOT NULL)
                    """)
                    dest.executemany(
                        "INSERT OR REPLACE INTO audit VALUES (?,?,?,?,?,?,?,?)", rows
                    )
                source.executemany(
                    "DELETE FROM audit_pending WHERE id=?",
                    ((row["id"],) for row in rows),
                )
        except (sqlite3.Error, OSError) as exc:
            log.warning("audit_sync_failed", extra={"error_type": type(exc).__name__})

    def recent(self, limit):
        with database(self.path) as db:
            return [
                dict(row)
                for row in db.execute(
                    """SELECT id, request_id, tool, target, confirmed, status, error, at
                   FROM operations ORDER BY at DESC LIMIT ?""",
                    (limit,),
                )
            ]

    def unresolved(self, key=None, fingerprint=None):
        with database(self.path) as db:
            return db.execute(
                """SELECT id, tool, calendar_id, external_id FROM operations
                   WHERE (id=? OR fingerprint=?) AND status IN (?,?)
                   ORDER BY at DESC LIMIT 1""",
                (key, fingerprint, *UNRESOLVED),
            ).fetchone()

    def finish(self, key, status, target="", error=None):
        with database(self.path) as db:
            updated = db.execute(
                """UPDATE operations SET status=?, error=?, target=coalesce(nullif(?,''),target)
                   WHERE id=? AND status IN (?,?)""",
                (status, error, target, key, *UNRESOLVED),
            )
            if updated.rowcount:
                self._queue_audit(db, key)
        if updated.rowcount:
            self.flush_audit(key)
        return bool(updated.rowcount)


def plan(
    settings, name, args, handler, gmail, calendar, tasks=None, *, operation_id=None
):
    preview = dict(args)
    invoke = partial(handler, **args)
    confirms = (
        name == "peer_ask"
        or name in CALENDAR_MANAGEMENT
        or name in {"calendar_move_event", "calendar_respond_to_event"}
        or (name in EMAIL and settings.confirm_email_send)
        or (name in DESTRUCTIVE and settings.confirm_destructive_actions)
        or (
            name == "gmail_manage_labels" and args.get("action") in {"delete", "rename"}
        )
        or (name == "calendar_create_event" and bool(args.get("allow_conflicts")))
        or (
            name in {"calendar_create_event", "calendar_update_event"}
            and args.get("visibility") == "public"
        )
        or (
            name == "calendar_create_event"
            and bool(args.get("attendees"))
            and settings.confirm_external_invitations
        )
    )
    if name == "calendar_create_event" and operation_id:
        calendar_id = args.get("calendar_id") or calendar.default_id
        preview["calendar_id"] = calendar_id
        invoke = partial(
            calendar.create_event,
            **{**args, "calendar_id": calendar_id},
            event_id=operation_id,
        )
    if name == "peer_ask":
        peer = settings.a2a_peers.get(args["peer_id"])
        if peer is None:
            raise PermissionError("Адресат отсутствует в списке A2A_PEERS.")
        preview["endpoint"] = peer.url
    if name == "tasks_delete_task":
        task_id = args["task_id"]
        list_id = args.get("list_id") or tasks.default_list
        current = tasks.tasks_get_task(task_id, list_id)
        etag = current.get("etag", "")
        preview.update(list_id=list_id, current_title=current.get("title"), etag=etag)
        assignment = current.get("assignmentInfo")
        if assignment:
            preview["assignment"] = assignment
            preview["effect"] = "Google удалит также исходную задачу в Docs или Chat."
            confirms = True
        invoke = partial(tasks.delete, task_id, list_id, etag)
    if name == "tasks_delete_tasklist":
        target = tasks.prepare_tasklist_deletion(args["list_id"])
        preview = {
            **target,
            "effect": (
                "Google удалит список и все его задачи. Для назначенных задач будут "
                "удалены и исходные задачи в Docs или Chat."
            ),
        }
        confirms = True
        invoke = partial(tasks.delete_tasklist, target["list_id"], target["etag"])
    if name == "gmail_permanent_delete":
        if not settings.allow_permanent_delete:
            raise PermissionError("Безвозвратное удаление отключено.")
        confirms = True
    if name == "gmail_reply":
        recipients, subject, body, thread, headers = gmail.prepare_reply(**args)
        preview = {
            **args,
            "to": recipients,
            "subject": subject,
            "thread_id": thread,
            "reference": headers,
        }
        invoke = partial(gmail.send_reply, recipients, subject, body, thread, headers)
    elif name == "gmail_forward":
        recipients, subject, body = gmail.prepare_forward(**args)
        preview = {**args, "to": recipients, "subject": subject, "body": body}
        invoke = partial(gmail.gmail_send, recipients, subject, body)
    if name in CALENDAR_EDIT:
        event_id, calendar_id = args["event_id"], args.get("calendar_id", "")
        event = calendar.calendar_get_event(event_id, calendar_id)
        preview.update(
            current_title=event.get("summary"),
            etag=event.get("etag"),
            current_attendees=[a.get("email") for a in event.get("attendees", [])],
            current_start=event.get("start"),
        )
        if "color_id" in args:
            preview["current_color_id"] = event.get("colorId", "default")
        if settings.confirm_external_invitations and (
            event.get("attendees") or args.get("attendees")
        ):
            confirms = True
        action = "delete" if name == "calendar_delete_event" else "patch"
        body = None
        if name == "calendar_update_event":
            body = calendar.event_patch(
                request_id=operation_id,
                **{
                    k: v
                    for k, v in args.items()
                    if k not in {"event_id", "calendar_id"}
                },
            )
        elif name == "calendar_manage_attendees":
            body = calendar.attendee_body(event, args["attendees"])
        elif name == "calendar_manage_reminders":
            body = {
                "reminders": {"useDefault": True}
                if args.get("use_default")
                else calendar._reminders(args.get("reminders") or [])
            }
        elif name == "calendar_respond_to_event":
            body = calendar.response_body(event, args["response"], args.get("comment"))
            preview["attendee"] = body["attendees"][0]["email"]
        if name == "calendar_move_event":
            destination = args["destination_calendar_id"]
            calendar.validate_move(event, calendar_id, destination)
            invoke = partial(
                calendar.mutate,
                "move",
                event_id,
                calendar_id,
                event,
                destination=destination,
            )
        else:
            invoke = partial(
                calendar.mutate, action, event_id, calendar_id, event, body
            )
    if name in CALENDAR_MANAGEMENT and not settings.calendar_management_enabled:
        raise PermissionError("Calendar management is disabled.")
    if name in {
        "calendar_update_calendar",
        "calendar_delete_calendar",
        "calendar_unsubscribe",
        "calendar_update_subscription",
    }:
        current = calendar.get_calendar_entry(args["calendar_id"])
        etag = current.get("etag", "")
        preview.update(
            calendar_id=current["id"], current_title=current.get("summary"), etag=etag
        )
        fields = {key: value for key, value in args.items() if key != "calendar_id"}
        if name in {"calendar_update_calendar", "calendar_delete_calendar"}:
            etag = (
                calendar.management_api()
                .calendars()
                .get(calendarId=current["id"])
                .execute()
                .get("etag", "")
            )
            preview["calendar_etag"] = etag
        if name == "calendar_update_calendar":
            action, body = "update", calendar.calendar_details_body(**fields)
        elif name == "calendar_update_subscription":
            action, body = "settings", calendar.subscription_fields(**fields)
        elif name == "calendar_unsubscribe":
            action, body = "unsubscribe", None
        else:
            action, body = "delete", None
            preview["effect"] = (
                "Google will permanently delete the calendar and its events."
            )
        invoke = partial(calendar.change_calendar, action, current, body, etag)
    return confirms, preview, invoke
