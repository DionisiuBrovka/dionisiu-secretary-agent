from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from cryptography.fernet import Fernet
from google.oauth2.credentials import Credentials

from secretary.google_oauth import ROOT, Google, scopes
from secretary.policy import explicitly_requested, plan
from secretary.tasks import GoogleTasks


def test_tasks_list_update_create_and_reopen():
    google = Mock()
    api = google.service.return_value.tasks.return_value
    tasks = GoogleTasks(google, "personal")
    tasks.tasks_list_tasks(
        include_completed=True,
        due_from="2026-12-01",
        due_to="2026-12-03",
        page_token="next",
    )
    api.list.assert_called_once_with(
        tasklist="personal",
        maxResults=30,
        showCompleted=True,
        showHidden=True,
        showDeleted=False,
        showAssigned=False,
        dueMin="2026-12-01T00:00:00Z",
        dueMax="2026-12-03T23:59:59Z",
        pageToken="next",
    )
    tasks.tasks_create_task("Подготовить отчёт", due_date="2026-12-03")
    api.insert.assert_called_once_with(
        tasklist="personal",
        body={"title": "Подготовить отчёт", "notes": "", "due": "2026-12-03T00:00:00Z"},
    )
    tasks.tasks_update_task("task", due_date="")
    assert api.patch.call_args.kwargs["body"] == {"due": None}
    tasks.tasks_set_completed("task")
    assert api.patch.call_args.kwargs["body"] == {"status": "completed"}
    tasks.tasks_set_completed("task", False)
    assert api.patch.call_args.kwargs["body"] == {
        "status": "needsAction",
        "completed": None,
    }
    with pytest.raises(PermissionError):
        GoogleTasks(google, "personal", read_only=True).tasks_create_task("Запись")


def test_tasks_delete_shows_assignment_and_binds_version(settings):
    google = Mock()
    api = google.service.return_value.tasks.return_value
    api.get.return_value.execute.return_value = {
        "title": "Исходная задача",
        "etag": '"version"',
        "assignmentInfo": {"contextType": "DOCUMENT"},
    }
    api.delete.return_value.headers = {}
    tasks = GoogleTasks(google, "personal")
    cfg = settings.model_copy(update={"confirm_destructive_actions": False})
    needs, preview, call = plan(
        cfg,
        "tasks_delete_task",
        {"task_id": "id"},
        tasks.tasks_delete_task,
        None,
        None,
        tasks,
    )
    assert (
        needs
        and preview["list_id"] == "personal"
        and preview["assignment"]["contextType"] == "DOCUMENT"
    )
    api.delete.assert_not_called()
    assert call()["deleted"]
    api.delete.assert_called_once_with(tasklist="personal", task="id")
    assert api.delete.return_value.headers["If-Match"] == '"version"'
    assert explicitly_requested("Отметь задачу выполненной", "tasks_set_completed")
    assert not explicitly_requested("Покажи выполненные задачи", "tasks_set_completed")


def test_missing_tasks_grant_keeps_existing_google_services(settings):
    from pydantic import SecretStr

    cfg = settings.model_copy(
        update={
            "gmail_enabled": True,
            "calendar_enabled": True,
            "tasks_enabled": True,
            "google_token_encryption_key": SecretStr(Fernet.generate_key().decode()),
        }
    )
    google = Google(cfg)
    previous = scopes(cfg.model_copy(update={"tasks_enabled": False}))
    credentials = Credentials(
        "test-token",
        refresh_token="test-refresh",
        client_id="id",
        client_secret="secret",
        token_uri="https://oauth2.googleapis.com/token",
        scopes=previous,
        expiry=(datetime.now(UTC) + timedelta(hours=1)).replace(tzinfo=None),
    )
    google._save(credentials)
    assert google.credentials(api="gmail").valid
    assert google.credentials(api="calendar").valid
    with pytest.raises(RuntimeError, match="OAuth"):
        google.credentials(api="tasks")
    assert ROOT + "tasks" in scopes(cfg)
    assert ROOT + "tasks.readonly" in scopes(
        cfg.model_copy(update={"tasks_read_only": True})
    )


def test_tasklist_deletion_resolves_id_and_requires_approval(settings):
    google = Mock()
    api = google.service.return_value
    lists = api.tasklists.return_value
    lists.get.return_value.execute.return_value = {
        "id": "actual-id",
        "title": "Проект",
        "etag": '"version"',
    }
    api.tasks.return_value.list.return_value.execute.return_value = {"items": []}
    lists.delete.return_value.headers = {}
    tasks = GoogleTasks(google, "personal")
    cfg = settings.model_copy(update={"confirm_destructive_actions": False})
    needs, preview, call = plan(
        cfg,
        "tasks_delete_tasklist",
        {"list_id": "@default"},
        tasks.tasks_delete_tasklist,
        None,
        None,
        tasks,
    )
    assert needs and preview["current_title"] == "Проект" and preview["empty_at_check"]
    lists.delete.assert_not_called()
    assert call() == {"id": "actual-id", "deleted": True}
    lists.delete.assert_called_once_with(tasklist="actual-id")
    assert lists.delete.return_value.headers["If-Match"] == '"version"'
    assert explicitly_requested("а удали и сами списки", "tasks_delete_tasklist")
    assert explicitly_requested(
        "Удали в Google Tasks списки «Работа» и «Дом»", "tasks_delete_tasklist"
    )
    assert not explicitly_requested("Удали задачи из списка", "tasks_delete_tasklist")
    assert not explicitly_requested("Покажи список задач", "tasks_delete_tasklist")
