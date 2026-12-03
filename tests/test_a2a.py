import json
from uuid import uuid4

import pytest

pytest.importorskip("a2a", reason="official a2a-sdk is required for transport tests")

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from test_agent import call, models

from secretary.main import create_app
from secretary.maintenance import prune_history
from secretary.storage import Memory, database


def headers(settings):
    return {
        "Authorization": f"Bearer {settings.auth_bearer_token.get_secret_value()}",
        "A2A-Version": "1.0",
    }


def body(text, *, method="SendMessage", context_id=None, task_id=None, message_id=None):
    message = {
        "role": "ROLE_USER",
        "messageId": message_id or uuid4().hex,
        "parts": [{"text": text}],
    }
    if context_id:
        message["contextId"] = context_id
    if task_id:
        message["taskId"] = task_id
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": {"message": message}}


def task(response):
    payload = response.json()
    assert "error" not in payload, payload
    return payload["result"]["task"]


def test_discovery_authorization_message_and_replay(settings):
    app = create_app(settings, models=models(settings, AIMessage(content="Ответ.")))
    request = body("Здравствуй")
    with TestClient(app) as client:
        card = client.get("/.well-known/agent-card.json")
        assert card.status_code == 200 and card.json()["name"] == "Dionisiu Secretary"
        assert len(card.json()["skills"]) == 8
        assert settings.auth_bearer_token.get_secret_value() not in card.text
        assert client.get("/healthz").status_code == 200
        assert client.post("/a2a", json=request).status_code == 401
        result = task(client.post("/a2a", json=request, headers=headers(settings)))
        assert result["status"]["state"] == "TASK_STATE_COMPLETED"
        assert result["artifacts"][0]["parts"][0]["text"] == "Ответ."
        replay = task(client.post("/a2a", json=request, headers=headers(settings)))
        assert replay["status"]["state"] == "TASK_STATE_REJECTED"


def test_x_api_key_header_is_accepted(settings):
    app = create_app(settings, models=models(settings, AIMessage(content="Ответ.")))
    key = settings.auth_bearer_token.get_secret_value()
    with TestClient(app) as client:
        request = body("Здравствуй")
        assert (
            client.post("/a2a", json=request, headers={"A2A-Version": "1.0"}).status_code
            == 401
        )
        assert (
            client.post(
                "/a2a",
                json=request,
                headers={"X-API-Key": "wrong", "A2A-Version": "1.0"},
            ).status_code
            == 401
        )
        result = task(
            client.post(
                "/a2a", json=request, headers={"X-API-Key": key, "A2A-Version": "1.0"}
            )
        )
        assert result["status"]["state"] == "TASK_STATE_COMPLETED"


def test_stream_sends_task_status_and_artifact(settings):
    app = create_app(settings, models=models(settings, AIMessage(content="А" * 3000)))
    with TestClient(app) as client:
        response = client.post(
            "/a2a",
            json=body("Привет", method="SendStreamingMessage"),
            headers=headers(settings),
        )
        assert response.headers["content-type"].startswith("text/event-stream")
        stream = [
            json.loads(line[6:])["result"]
            for line in response.text.splitlines()
            if line.startswith("data: ")
        ]
        assert "task" in stream[0]
        chunks = [
            event["artifactUpdate"] for event in stream if "artifactUpdate" in event
        ]
        assert len(chunks) == 3 and chunks[1]["append"]
        assert stream[-1]["statusUpdate"]["status"]["state"] == "TASK_STATE_COMPLETED"


def test_restart_context_and_cancel_input_required(settings):
    original = models(settings, AIMessage(content="Ранее согласовали обед."))
    with TestClient(create_app(settings, models=original)) as client:
        first = task(
            client.post(
                "/a2a", json=body("Запланируем обед?"), headers=headers(settings)
            )
        )
    follow = models(
        settings,
        call("request_details", {"question": "В какое время?"}),
        AIMessage(content="Принято."),
    )
    app = create_app(settings, models=follow)
    with TestClient(app) as client:
        second = task(
            client.post(
                "/a2a",
                json=body("На какое время?", context_id=first["contextId"]),
                headers=headers(settings),
            )
        )
        assert second["contextId"] == first["contextId"]
        assert second["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
        canceled = client.post(
            "/a2a",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "CancelTask",
                "params": {"id": second["id"]},
            },
            headers=headers(settings),
        ).json()
        assert canceled["result"]["status"]["state"] == "TASK_STATE_CANCELED"


def test_owner_requests_are_remembered_once_with_redaction(settings):
    app = create_app(
        settings,
        models=models(
            settings,
            call("request_details", {"question": "Когда?"}),
            AIMessage(content="Готово."),
        ),
    )
    request = body("Подготовь встречу. Пароль: demo-value")
    with TestClient(app) as client:
        first = task(client.post("/a2a", json=request, headers=headers(settings)))
        assert first["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
        followup = body(
            "В десять утра",
            context_id=first["contextId"],
            task_id=first["id"],
        )
        finished = task(client.post("/a2a", json=followup, headers=headers(settings)))
        assert finished["status"]["state"] == "TASK_STATE_COMPLETED"
        client.post("/a2a", json=request, headers=headers(settings))
    records = Memory(settings.memory_db_path).search(tag="owner-request")
    assert len(records) == 2
    assert {row["content"] for row in records} == {
        "Подготовь встречу. [REDACTED]",
        "В десять утра",
    }
    assert {row["source"] for row in records} == {f"a2a:{first['id']}"}


def test_prune_preserves_pending_context_and_owner_memory(settings):
    app = create_app(
        settings,
        models=models(
            settings,
            AIMessage(content="Готово."),
            call("request_details", {"question": "Когда?"}),
        ),
    )
    with TestClient(app) as client:
        old = task(
            client.post("/a2a", json=body("Первый запрос"), headers=headers(settings))
        )
        pending = task(
            client.post("/a2a", json=body("Второй запрос"), headers=headers(settings))
        )
        assert pending["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    with database(settings.control_db_path) as db:
        db.execute("UPDATE tasks SET last_updated='2000-01-01 00:00:00'")
    assert prune_history(settings, 90) == 1
    assert prune_history(settings, 90) == 0
    with database(settings.control_db_path) as db:
        assert [row["id"] for row in db.execute("SELECT id FROM tasks")] == [
            pending["id"]
        ]
        assert db.execute("SELECT count(*) FROM turns").fetchone()[0] == 2
    with database(settings.checkpoint_db_path) as db:
        assert not db.execute(
            "SELECT 1 FROM checkpoints WHERE thread_id=?", (old["contextId"],)
        ).fetchone()
        assert db.execute(
            "SELECT 1 FROM checkpoints WHERE thread_id=?", (pending["contextId"],)
        ).fetchone()
    assert len(Memory(settings.memory_db_path).search(tag="owner-request")) == 2
