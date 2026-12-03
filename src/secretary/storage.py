import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

CATEGORIES = (
    "profile",
    "preference",
    "fact",
    "conversation",
    "context",
    "agreement",
    "task",
    "decision",
    "analysis",
    "summary",
    "action",
)
REQUEST_TAG = "owner-request"


@contextmanager
def database(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    connection = sqlite3.connect(path, timeout=10)
    path.chmod(0o600)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        with connection:
            yield connection
    finally:
        connection.close()


def now():
    return datetime.now(timezone.utc).isoformat()


class Redactor:
    def __init__(self, settings):
        from pydantic import SecretStr

        secrets = [v for v in vars(settings).values() if isinstance(v, SecretStr)]
        secrets.extend(peer.bearer_token for peer in settings.a2a_peers.values())
        self.values = sorted(
            (value.get_secret_value() for value in secrets if value.get_secret_value()),
            key=len,
            reverse=True,
        )

    def __call__(self, value):
        if isinstance(value, dict):
            return {
                k: (
                    "[REDACTED]"
                    if re.fullmatch(
                        r"(?i)(password|pin|authorization|access_token|refresh_token|api_key|client_secret|master_token)",
                        k,
                    )
                    else self(v)
                )
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [self(v) for v in value]
        if not isinstance(value, str):
            return value
        for secret in self.values:
            value = value.replace(secret, "[REDACTED]")
        value = re.sub(r"(?i)\bBearer\s+[\w.~/+=-]{8,}", "Bearer [REDACTED]", value)
        value = re.sub(
            r"(?i)\b(?:password|пароль|api[ _-]?key|(?:access|refresh|master)[ _-]?token|pin)\s*[:=]\s*\S+",
            "[REDACTED]",
            value,
        )
        value = re.sub(
            r"\b(?:ya29\.|AIza|sk-(?:proj-)?)[\w-]{12,}", "[REDACTED]", value
        )
        return re.sub(
            r"-----BEGIN [^-]+PRIVATE KEY-----[\s\S]*?-----END [^-]+PRIVATE KEY-----",
            "[REDACTED]",
            value,
        )


class Memory:
    def __init__(self, path, limit=20, redact=str):
        self.path, self.limit, self.redact = path, limit, redact
        with database(path) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY, category TEXT NOT NULL, content TEXT NOT NULL,
                    source TEXT NOT NULL, tags TEXT NOT NULL, confidence REAL,
                    created TEXT NOT NULL, updated TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                    content, tags, source, tokenize='unicode61 remove_diacritics 2'
                );
                CREATE TRIGGER IF NOT EXISTS memory_insert AFTER INSERT ON memories BEGIN
                    INSERT INTO memory_fts(rowid,content,tags,source)
                    VALUES(new.rowid,new.content,new.tags,new.source);
                END;
                CREATE TRIGGER IF NOT EXISTS memory_delete AFTER DELETE ON memories BEGIN
                    DELETE FROM memory_fts WHERE rowid=old.rowid;
                END;
                CREATE TRIGGER IF NOT EXISTS memory_update AFTER UPDATE ON memories BEGIN
                    DELETE FROM memory_fts WHERE rowid=old.rowid;
                    INSERT INTO memory_fts(rowid,content,tags,source)
                    VALUES(new.rowid,new.content,new.tags,new.source);
                END;
            """)

    def save(
        self,
        category: str,
        content: str,
        source: str,
        tags: list[str] | None = None,
        confidence: float | None = None,
    ):
        return self._write(
            uuid4().hex, category, content, source, tags, confidence, create=True
        )

    def update(
        self,
        record_id: str,
        category: str,
        content: str,
        source: str,
        tags: list[str] | None = None,
        confidence: float | None = None,
    ):
        return self._write(
            record_id, category, content, source, tags, confidence, create=False
        )

    def _write(self, record_id, category, content, source, tags, confidence, *, create):
        if (
            category not in CATEGORIES
            or not content.strip()
            or not source.strip()
            or len(content) > 16000
        ):
            raise ValueError(
                "Укажите допустимую категорию, краткое содержание и источник."
            )
        if confidence is not None and not 0 <= confidence <= 1:
            raise ValueError("Достоверность задаётся числом от 0 до 1.")
        clock = now()
        fields = (
            category,
            self.redact(content),
            self.redact(source),
            json.dumps([self.redact(tag) for tag in tags or []], ensure_ascii=False),
            confidence,
        )
        with database(self.path) as db:
            if create:
                db.execute(
                    "INSERT INTO memories VALUES (?,?,?,?,?,?,?,?)",
                    (record_id, *fields, clock, clock),
                )
            else:
                result = db.execute(
                    "UPDATE memories SET category=?,content=?,source=?,tags=?,confidence=?,updated=? WHERE id=?",
                    (*fields, clock, record_id),
                )
                if not result.rowcount:
                    raise ValueError("Запись не найдена.")
        return self.get(record_id)

    @staticmethod
    def _decode(row):
        return {**dict(row), "tags": json.loads(row["tags"])}

    def get(self, record_id: str):
        with database(self.path) as db:
            row = db.execute(
                "SELECT * FROM memories WHERE id=?", (record_id,)
            ).fetchone()
        if row is None:
            raise ValueError("Запись не найдена.")
        return self._decode(row)

    def delete(self, record_id: str):
        with database(self.path) as db:
            deleted = db.execute(
                "DELETE FROM memories WHERE id=?", (record_id,)
            ).rowcount
        return {"id": record_id, "deleted": bool(deleted)}

    def remember_request(self, message_id, task_id, text):
        record_id = "request-" + hashlib.sha256(message_id.encode()).hexdigest()
        clock = now()
        with database(self.path) as db:
            db.execute(
                """INSERT INTO memories VALUES (?, 'conversation', ?, ?, ?, NULL, ?, ?)
                   ON CONFLICT(id) DO NOTHING""",
                (
                    record_id,
                    self.redact(text),
                    f"a2a:{task_id}",
                    json.dumps([REQUEST_TAG]),
                    clock,
                    clock,
                ),
            )

    def search(
        self,
        query: str = "",
        category: str = "",
        tag: str = "",
        source: str = "",
        since: str = "",
        until: str = "",
        limit: int = 0,
        offset: int = 0,
        *,
        include_owner_requests: bool = True,
    ):
        terms = re.findall(r"[^\W_]+", query, flags=re.UNICODE)[:24]
        sql = "SELECT m.* FROM memories m"
        filters, params = [], []
        if terms:
            sql += " JOIN memory_fts ON memory_fts.rowid=m.rowid"
            filters.append("memory_fts MATCH ?")
            params.append(" OR ".join(f'"{term}"*' for term in terms))
        for value, clause in (
            (category, "m.category=?"),
            (tag, "EXISTS (SELECT 1 FROM json_each(m.tags) WHERE value=?)"),
            (source, "instr(m.source,?)>0"),
            (since, "m.updated>=?"),
            (until, "m.updated<?"),
        ):
            if value:
                filters.append(clause)
                params.append(value)
        if not include_owner_requests:
            filters.append("NOT EXISTS (SELECT 1 FROM json_each(m.tags) WHERE value=?)")
            params.append(REQUEST_TAG)
        if filters:
            sql += " WHERE " + " AND ".join(filters)
        sql += (
            " ORDER BY "
            + ("bm25(memory_fts), " if terms else "")
            + "m.updated DESC,m.id LIMIT ? OFFSET ?"
        )
        with database(self.path) as db:
            return [
                self._decode(row)
                for row in db.execute(
                    sql,
                    (*params, min(max(1, limit or self.limit), 100), max(0, offset)),
                )
            ]

    def export(self):
        with database(self.path) as db:
            return [
                self._decode(row)
                for row in db.execute("SELECT * FROM memories ORDER BY created,id")
            ]

    def clear(self):
        with database(self.path) as db:
            return db.execute("DELETE FROM memories").rowcount
