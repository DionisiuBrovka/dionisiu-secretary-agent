import asyncio
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from secretary.config import Settings
from secretary.schedule import (
    Job,
    ScheduleError,
    ScheduleState,
    due,
    latest_slot,
    load_jobs,
    parse_schedule,
    scheduler_loop,
)

ZONE = ZoneInfo("UTC")


def test_parse_schedule_forms():
    assert parse_schedule("09:00") == {"kind": "daily", "hour": 9, "minute": 0}
    assert parse_schedule("daily 23:59") == {"kind": "daily", "hour": 23, "minute": 59}
    assert parse_schedule("weekly mon 18:30") == {
        "kind": "weekly",
        "weekday": 0,
        "hour": 18,
        "minute": 30,
    }
    assert parse_schedule("every 2h") == {"kind": "every", "interval": 7200}
    assert parse_schedule("every 15m") == {"kind": "every", "interval": 900}


@pytest.mark.parametrize(
    "value", ["", "25:00", "weekly mon", "weekly funday 09:00", "every 0m", "hourly"]
)
def test_parse_schedule_rejects_invalid(value):
    with pytest.raises(ScheduleError):
        parse_schedule(value)


def test_daily_due_uses_latest_slot():
    job = Job(id="a", prompt="p", **parse_schedule("daily 09:00"))
    now = datetime(2026, 3, 2, 8, 0, tzinfo=ZONE)
    yesterday = datetime(2026, 3, 1, 9, 0, tzinfo=ZONE).timestamp()
    assert latest_slot(job, now) == yesterday
    assert due(job, yesterday - 1, now)
    assert not due(job, yesterday, now)


def test_weekly_due_and_interval():
    weekly = Job(id="w", prompt="p", **parse_schedule("weekly mon 09:00"))
    now = datetime(2026, 3, 2, 10, 0, tzinfo=ZONE)  # Monday
    slot = datetime(2026, 3, 2, 9, 0, tzinfo=ZONE).timestamp()
    assert latest_slot(weekly, now) == slot
    assert not due(weekly, slot, now)
    assert due(weekly, slot - 1, now)
    every = Job(id="e", prompt="p", **parse_schedule("every 1h"))
    assert due(every, time.time() - 3600, datetime.now(ZONE))
    assert not due(every, time.time(), datetime.now(ZONE))


def test_load_jobs_reads_front_matter(tmp_path):
    path = tmp_path / "HEARTBEAT.md"
    path.write_text(
        "---\n"
        "jobs:\n"
        "  - id: morning\n"
        '    schedule: "daily 09:00"\n'
        '    prompt: "Сводка"\n'
        "  - id: off\n"
        '    schedule: "every 1h"\n'
        '    prompt: "x"\n'
        "    enabled: false\n"
        "  - id: bad id\n"
        '    schedule: "nope"\n'
        '    prompt: "x"\n'
        "---\n"
        "# Notes\n",
        encoding="utf-8",
    )
    jobs = load_jobs(path)
    assert [job.id for job in jobs] == ["morning"]
    assert jobs[0].prompt == "Сводка"


def test_load_jobs_handles_missing_and_plain_files(tmp_path):
    assert load_jobs(tmp_path / "missing.md") == []
    plain = tmp_path / "plain.md"
    plain.write_text("# no front matter\n", encoding="utf-8")
    assert load_jobs(plain) == []


async def test_scheduler_loop_runs_due_job_once(tmp_path, monkeypatch):
    cfg = Settings(
        _env_file=None,
        app_env="test",
        auth_bearer_token="s" * 36,
        app_content_dir=tmp_path,
        memory_db_path=tmp_path / "memory.sqlite3",
        checkpoint_db_path=tmp_path / "checkpoint.sqlite3",
        audit_db_path=tmp_path / "audit.sqlite3",
        control_db_path=tmp_path / "control.sqlite3",
        schedule_poll_seconds=5,
    )
    (tmp_path / "HEARTBEAT.md").write_text(
        "---\njobs:\n"
        "  - id: daily\n"
        '    schedule: "daily 09:00"\n'
        '    prompt: "p"\n'
        "---\n",
        encoding="utf-8",
    )
    state = ScheduleState(cfg.control_db_path)
    state.seed(load_jobs(tmp_path / "HEARTBEAT.md"), 0)
    calls = []

    async def fake(cfg, app, job):
        calls.append(job.id)

    monkeypatch.setattr("secretary.schedule.run_and_record", fake)
    stop = asyncio.Event()
    task = asyncio.create_task(scheduler_loop(cfg, None, stop))
    for _ in range(50):
        if calls:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await task
    assert calls == ["daily"]
