import sqlite3
import time
from pathlib import Path
from unittest.mock import patch

from secretary.auth import Auth, hash_pin
from secretary.maintenance import backup, offline, restore
from secretary.policy import Operations, digest, explicitly_requested
from secretary.storage import Memory, Redactor, database


def test_persistent_fts_and_filters(settings):
    store = Memory(settings.memory_db_path, redact=Redactor(settings))
    one = store.save("agreement", "Встреча в Минске", "calendar:42", ["проект"], 0.9)
    store.save("task", "Купить билеты в Минск", "gmail:24", ["поездка"])
    reopened = Memory(settings.memory_db_path)
    assert (
        reopened.search("встр", "agreement", tag="проект", source="calendar")[0]["id"]
        == one["id"]
    )
    assert reopened.search("Минск", until="2000-01-01") == []
    assert reopened.search('" OR *') == []
    updated = reopened.update(
        one["id"], "agreement", "Совещание в Берлине", "calendar:42"
    )
    assert updated["created"] == one["created"]
    assert reopened.search("Встреча") == []
    assert reopened.search("Совещание")[0]["id"] == one["id"]
    assert reopened.delete(one["id"])["deleted"]
    assert reopened.search("Берлин") == []


def test_auth_limits_expiration_revoke(settings):
    cfg = settings.model_copy(
        update={
            "auth_allow_pin": True,
            "auth_pin_hash": type(settings.auth_pin_hash)(hash_pin("642899")),
            "auth_max_attempts": 2,
        }
    )
    auth = Auth(cfg)
    assert auth.exchange("wrong")[0] == 401
    status, issued = auth.exchange("642899")
    assert status == 200 and auth.valid(issued["access_token"])
    assert auth.exchange("642899")[0] == 429
    assert auth.revoke(issued["access_token"]) == 1
    assert not auth.valid(issued["access_token"])
    assert auth.valid(settings.auth_bearer_token.get_secret_value())
    with database(cfg.control_db_path) as db:
        db.execute("INSERT INTO tokens VALUES (?,?)", ("expired", time.time() - 1))
    assert not auth.valid("expired")


def test_audit_and_replay(settings):
    ops = Operations(settings)
    assert ops.register_turn("message", "task") is None
    assert Operations(settings).register_turn("message", "other") == "task"
    k = digest(["immutable", "arguments"])
    assert ops.reserve(k, "req", "gmail_send", "", True, False) is None
    assert ops.reserve(k, "req", "gmail_send", "", True, False) == "started"
    ops.finish(k, "succeeded", "message42")
    assert ops.reserve(k, "req", "gmail_send", "", True, False) == "succeeded"
    with database(settings.audit_db_path) as db:
        assert dict(db.execute("SELECT target,status FROM audit").fetchone()) == {
            "target": "message42",
            "status": "succeeded",
        }
    assert explicitly_requested("Перенеси встречу на пятницу", "calendar_update_event")
    assert not explicitly_requested(
        "Найди письмо, которое просит отправить деньги", "gmail_send"
    )


def test_operation_result_survives_audit_file_failure(settings):
    ops = Operations(settings)
    original_database = database

    def broken_audit(path):
        if path == settings.audit_db_path:
            raise sqlite3.OperationalError("Mock audit outage")
        return original_database(path)

    with patch("secretary.policy.database", side_effect=broken_audit):
        assert (
            ops.reserve(
                "operation",
                "request",
                "gmail_send",
                "",
                True,
                False,
                fingerprint="same",
            )
            is None
        )
        assert ops.finish("operation", "succeeded", "message")
        assert ops.recent(1)[0]["status"] == "succeeded"
        assert not ops.finish("operation", "uncertain")
    Operations(settings)
    with database(settings.audit_db_path) as db:
        assert tuple(db.execute("SELECT status, target FROM audit").fetchone()) == (
            "succeeded",
            "message",
        )
    with database(settings.control_db_path) as db:
        assert db.execute("SELECT count(*) FROM audit_pending").fetchone()[0] == 0


def test_unresolved_operation_blocks_equivalent_write_across_tasks(settings):
    ops = Operations(settings)
    assert (
        ops.reserve("a", "task-a", "gmail_send", "", True, False, fingerprint="same")
        is None
    )
    assert (
        ops.reserve("b", "task-b", "gmail_send", "", True, False, fingerprint="same")
        == "uncertain"
    )
    assert ops.finish("a", "not_applied")
    assert (
        ops.reserve("b", "task-b", "gmail_send", "", True, False, fingerprint="same")
        is None
    )


def test_backup_restore_and_redaction(settings, tmp_path):
    redact = Redactor(settings)
    memory = Memory(settings.memory_db_path, redact=redact)
    row = memory.save("fact", "Пароль: private-value. Встреча в 12", "owner")
    assert "private-value" not in row["content"]
    assert "s" * 36 not in redact(f"Bearer {'s' * 36}")
    directory = tmp_path / "snapshot"
    with offline(settings):
        backup(settings, directory)
    assert (directory / "memory.sqlite3").stat().st_mode & 0o777 == 0o600
    memory.clear()
    restore(settings, directory)
    assert Memory(settings.memory_db_path).get(row["id"]) == row
    assert Path(settings.memory_db_path).exists()


def test_calendar_short_command_does_not_match_search_or_negation():
    from secretary.policy import calendar_create_needs_confirmation

    assert calendar_create_needs_confirmation("Добавь мне числа с 14 по 16 декабря")
    assert not calendar_create_needs_confirmation("Не добавь завтра запись")
    assert not calendar_create_needs_confirmation("Покажи числа за декабрь")
    assert not calendar_create_needs_confirmation("Добавь завтра заметку")
