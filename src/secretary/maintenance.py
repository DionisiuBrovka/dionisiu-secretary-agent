import fcntl
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import mkdtemp

from secretary.storage import database


@contextmanager
def offline(cfg):
    path = cfg.control_db_path.with_suffix(".service.lock")
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with path.open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Остановите сервис перед обслуживанием базы.") from None
        yield


def snapshot(source, destination):
    with closing(
        sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)
    ) as db:
        with closing(sqlite3.connect(destination)) as output:
            db.backup(output)
    destination.chmod(0o600)


def backup(cfg, directory):
    directory.mkdir(mode=0o700)
    try:
        existing = [name for name, path in cfg.databases.items() if path.is_file()]
        for name in existing:
            snapshot(cfg.databases[name], directory / f"{name}.sqlite3")
        (directory / "manifest.json").write_text(
            json.dumps({"format": 1, "databases": existing}) + "\n"
        )
    except Exception:
        import shutil

        shutil.rmtree(directory)
        raise


def restore(cfg, directory):
    manifest = json.loads((directory / "manifest.json").read_text())
    names = manifest.get("databases", [])
    if (
        manifest.get("format") != 1
        or not names
        or len(set(names)) != len(names)
        or set(names) - cfg.databases.keys()
    ):
        raise ValueError("Некорректный манифест резервной копии.")
    with offline(cfg):
        staged = {}
        original = {}
        try:
            for name in names:
                target = cfg.databases[name]
                source = directory / f"{name}.sqlite3"
                with closing(
                    sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)
                ) as db:
                    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise ValueError(f"Повреждена база {name}.")
                target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                scratch = Path(mkdtemp(prefix=".restore-", dir=target.parent))
                staged[name] = scratch / "incoming"
                snapshot(source, staged[name])
                if target.exists():
                    original[name] = scratch / "original"
                    snapshot(target, original[name])
            applied = []
            try:
                for name, incoming in staged.items():
                    target = cfg.databases[name]
                    for suffix in ("-wal", "-shm"):
                        Path(str(target) + suffix).unlink(missing_ok=True)
                    os.replace(incoming, target)
                    applied.append(name)
            except Exception:
                for name in reversed(applied):
                    target = cfg.databases[name]
                    if name in original:
                        os.replace(original[name], target)
                    else:
                        target.unlink(missing_ok=True)
                raise
        finally:
            import shutil

            for scratch in staged.values():
                shutil.rmtree(scratch.parent, ignore_errors=True)


def check_database(cfg):
    with database(cfg.control_db_path) as db:
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        db.execute("CREATE VIRTUAL TABLE temp.health_fts USING fts5(content)")
        db.execute("INSERT INTO health_fts VALUES ('секретарь')")
        assert (
            db.execute(
                "SELECT COUNT(*) FROM health_fts WHERE health_fts MATCH 'секретарь'"
            ).fetchone()[0]
            == 1
        )


def prune_history(cfg, older_than_days):
    """Delete inactive terminal A2A contexts and their LangGraph checkpoints."""
    from langgraph.checkpoint.sqlite import SqliteSaver

    if older_than_days < 1:
        raise ValueError("Retention must be at least one day.")
    cutoff = datetime.now(UTC) - timedelta(days=older_than_days)
    with offline(cfg):
        if not cfg.control_db_path.is_file():
            return 0
        with database(cfg.control_db_path) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='tasks'"
            ).fetchone():
                return 0
            db.execute("PRAGMA secure_delete=ON")
            contexts = db.execute(
                """
                SELECT context_id FROM tasks
                GROUP BY context_id
                HAVING SUM(CASE WHEN json_extract(status, '$.state') IN (
                    'TASK_STATE_COMPLETED', 'TASK_STATE_CANCELED', 'TASK_STATE_FAILED', 'TASK_STATE_REJECTED'
                ) AND julianday(last_updated) < julianday(?) THEN 0 ELSE 1 END) = 0
            """,
                (cutoff.isoformat(),),
            ).fetchall()
            if contexts and cfg.checkpoint_db_path.is_file():
                with database(cfg.checkpoint_db_path) as checkpoints:
                    checkpoints.execute("PRAGMA secure_delete=ON")
                    saver = SqliteSaver(checkpoints)
                    for row in contexts:
                        saver.delete_thread(row["context_id"])
                    checkpoints.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            with db:
                db.executemany("DELETE FROM tasks WHERE context_id=?", contexts)
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return len(contexts)
