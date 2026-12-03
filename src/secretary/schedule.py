"""Internal scheduler: runs profile jobs through the local A2A endpoint."""

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import yaml

from secretary.storage import database

log = logging.getLogger(__name__)

JOB_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
CLOCK = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)\Z")
EVERY = re.compile(r"(\d{1,4})\s*([mh])\Z")


class ScheduleError(ValueError):
    pass


@dataclass(frozen=True)
class Job:
    id: str
    prompt: str
    kind: str
    hour: int = 0
    minute: int = 0
    weekday: int = 0
    interval: int = 0


def parse_schedule(value):
    """Parse `HH:MM`, `daily HH:MM`, `weekly <day> HH:MM` or `every <N>m|h`."""
    text = str(value).strip().lower()
    if text.startswith("every"):
        match = EVERY.fullmatch(text[5:].strip())
        if not match or int(match[1]) <= 0:
            raise ScheduleError(f"Некорректный интервал: {value!r}")
        amount = int(match[1])
        return {
            "kind": "every",
            "interval": amount * (3600 if match[2] == "h" else 60),
        }
    parts = text.split()
    if parts and parts[0] == "weekly":
        if len(parts) != 3 or parts[1] not in WEEKDAYS:
            raise ScheduleError(f"Некорректное расписание: {value!r}")
        _, weekday, clock = parts
        match = CLOCK.fullmatch(clock)
        if not match:
            raise ScheduleError(f"Некорректное время: {value!r}")
        return {
            "kind": "weekly",
            "weekday": WEEKDAYS.index(weekday),
            "hour": int(match[1]),
            "minute": int(match[2]),
        }
    if parts and parts[0] == "daily":
        parts = parts[1:]
    if len(parts) == 1:
        match = CLOCK.fullmatch(parts[0])
        if match:
            return {
                "kind": "daily",
                "hour": int(match[1]),
                "minute": int(match[2]),
            }
    raise ScheduleError(f"Некорректное расписание: {value!r}")


def load_jobs(path):
    path = Path(path)
    if not path.is_file():
        return []
    document = path.read_text(encoding="utf-8")
    if not document.startswith("---"):
        return []
    try:
        _, front, _ = document.split("---", 2)
        metadata = yaml.safe_load(front) or {}
    except (ValueError, yaml.YAMLError) as exc:
        log.warning(
            "schedule_invalid_file", extra={"error_type": type(exc).__name__}
        )
        return []
    jobs = []
    for item in metadata.get("jobs", []) or []:
        if not isinstance(item, dict) or not item.get("enabled", True):
            continue
        job_id = str(item.get("id", ""))
        prompt = str(item.get("prompt", "")).strip()
        if not JOB_ID.fullmatch(job_id) or not prompt:
            log.warning("schedule_invalid_job", extra={"tool": job_id})
            continue
        try:
            parsed = parse_schedule(item.get("schedule", ""))
        except ScheduleError:
            log.warning("schedule_invalid_job", extra={"tool": job_id})
            continue
        jobs.append(Job(id=job_id, prompt=prompt, **parsed))
    return jobs


def latest_slot(job, now):
    """Return the timestamp of the latest daily or weekly slot at or before now."""
    if job.kind == "daily":
        candidate = now.replace(
            hour=job.hour, minute=job.minute, second=0, microsecond=0
        )
        if candidate > now:
            candidate -= timedelta(days=1)
        return candidate.timestamp()
    days = (now.weekday() - job.weekday) % 7
    candidate = (now - timedelta(days=days)).replace(
        hour=job.hour, minute=job.minute, second=0, microsecond=0
    )
    if candidate > now:
        candidate -= timedelta(days=7)
    return candidate.timestamp()


def due(job, last_run, now):
    if last_run is None:
        return False
    if job.kind == "every":
        return now.timestamp() - last_run >= job.interval
    return latest_slot(job, now) > last_run


class ScheduleState:
    def __init__(self, path):
        self.path = path
        with database(path) as db:
            db.executescript(
                "CREATE TABLE IF NOT EXISTS schedule_state("
                "job TEXT PRIMARY KEY, last_run REAL NOT NULL);"
            )

    def seed(self, jobs, at):
        with database(self.path) as db:
            db.executemany(
                "INSERT OR IGNORE INTO schedule_state(job, last_run) VALUES (?, ?)",
                [(job.id, at) for job in jobs],
            )

    def last_run(self, job_id):
        with database(self.path) as db:
            row = db.execute(
                "SELECT last_run FROM schedule_state WHERE job=?", (job_id,)
            ).fetchone()
        return row["last_run"] if row else None

    def mark(self, job_id, at):
        with database(self.path) as db:
            db.execute(
                "INSERT INTO schedule_state(job, last_run) VALUES (?, ?) "
                "ON CONFLICT(job) DO UPDATE SET last_run=excluded.last_run",
                (job_id, at),
            )


async def run_job(cfg, app, job):
    """Send one scheduled request through the in-process A2A endpoint."""
    payload = {
        "jsonrpc": "2.0",
        "id": uuid4().hex,
        "method": "SendMessage",
        "params": {
            "message": {
                "role": "ROLE_USER",
                "messageId": uuid4().hex,
                "parts": [{"text": job.prompt}],
            }
        },
    }
    headers = {
        "Authorization": f"Bearer {cfg.auth_bearer_token.get_secret_value()}",
        "A2A-Version": "1.0",
        "Content-Type": "application/json",
    }
    timeout = max(60.0, cfg.llm_timeout_seconds * (cfg.llm_max_retries + 1) + 60.0)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://scheduler", timeout=timeout
    ) as client:
        response = await client.post("/a2a", json=payload, headers=headers)
        response.raise_for_status()
        data = response.json()
    if "error" in data:
        raise RuntimeError(str(data["error"].get("message") or data["error"]))
    task = (data.get("result") or {}).get("task") or {}
    status = task.get("status") or {}
    state = str(status.get("state", ""))
    answer = "".join(
        part.get("text", "")
        for artifact in task.get("artifacts", [])
        if artifact.get("name") == "answer"
        for part in artifact.get("parts", [])
    ).strip()
    if not answer and status.get("message"):
        answer = "".join(
            part.get("text", "")
            for part in status["message"].get("parts", [])
            if "text" in part
        ).strip()
    return state, answer


def record(cfg, job, state, text):
    folder = Path(cfg.memory_db_path).parent / "scheduled"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = folder / f"{job.id}-{stamp}.md"
    path.write_text(
        f"# {job.id}\n\n{job.prompt}\n\n---\n\n{text or '(пусто)'}\n\n"
        f"Состояние: {state}\n",
        encoding="utf-8",
    )
    return path


async def run_and_record(cfg, app, job):
    try:
        state, answer = await run_job(cfg, app, job)
        if state != "TASK_STATE_COMPLETED":
            log.warning("schedule_incomplete", extra={"tool": job.id})
        record(cfg, job, state, answer)
        log.info("schedule_ran", extra={"tool": job.id})
    except Exception as exc:
        log.warning(
            "schedule_failed", extra={"tool": job.id, "error_type": type(exc).__name__}
        )
        record(cfg, job, "failed", f"Ошибка: {type(exc).__name__}")


async def scheduler_loop(cfg, app, stop):
    path = Path(cfg.schedule_path or cfg.app_content_dir / "HEARTBEAT.md")
    jobs = load_jobs(path)
    if not jobs:
        log.info("schedule_empty")
        return
    state = ScheduleState(cfg.control_db_path)
    state.seed(jobs, time.time())
    zone = ZoneInfo(cfg.app_timezone)
    log.info("schedule_loaded", extra={"tool": ",".join(job.id for job in jobs)})
    while not stop.is_set():
        now = datetime.now(zone)
        for job in jobs:
            if due(job, state.last_run(job.id), now):
                await run_and_record(cfg, app, job)
                state.mark(job.id, time.time())
        try:
            await asyncio.wait_for(stop.wait(), timeout=cfg.schedule_poll_seconds)
        except asyncio.TimeoutError:
            pass
