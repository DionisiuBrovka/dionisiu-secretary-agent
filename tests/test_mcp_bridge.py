import json

import httpx
import pytest

from secretary.mcp_bridge import ApprovalForm, confirm_in_opencode, delegate


async def test_bridge_forwards_request_and_text_artifact():
    def handle(request):
        payload = json.loads(request.content)
        assert payload["method"] == "SendMessage"
        message = payload["params"]["message"]
        assert message["role"] == "ROLE_USER"
        assert message["contextId"] == "context"
        assert message["parts"] == [{"text": "Какие у меня задачи?"}]
        return httpx.Response(
            200,
            json={
                "result": {
                    "task": {
                        "id": "test",
                        "contextId": "context",
                        "status": {"state": "TASK_STATE_COMPLETED"},
                        "artifacts": [
                            {"name": "answer", "parts": [{"text": "Одна задача."}]}
                        ],
                    }
                }
            },
        )

    with httpx.Client(
        base_url="http://test", transport=httpx.MockTransport(handle)
    ) as client:
        assert (await delegate(client, "Какие у меня задачи?", context_id="context"))[
            "answer"
        ] == "Одна задача."


async def test_bridge_holds_pending_approval_without_form():
    pending = {
        "id": "test",
        "contextId": "context",
        "status": {
            "state": "TASK_STATE_INPUT_REQUIRED",
            "message": {
                "parts": [
                    {"text": "Подтвердите /approve synthetic-secret"},
                    {
                        "data": {
                            "type": "confirmation",
                            "confirmation_id": "synthetic-secret",
                        }
                    },
                ]
            },
        },
    }

    def handle(request):
        payload = json.loads(request.content)
        assert payload["method"] == "GetTask"
        return httpx.Response(200, json={"result": pending})

    with httpx.Client(
        base_url="http://test", transport=httpx.MockTransport(handle)
    ) as client:
        result = await delegate(client, "Подтверждаю", task_id="test")
        assert result["state"] == "TASK_STATE_INPUT_REQUIRED"
        assert "synthetic-secret" not in json.dumps(result)
        with pytest.raises(ValueError, match="через форму"):
            await delegate(client, "/approve synthetic-secret", task_id="test")


@pytest.mark.parametrize(
    ("ui_action", "checked", "decision"),
    [
        ("accept", True, "approve"),
        ("accept", False, "reject"),
        ("decline", False, "reject"),
        ("cancel", False, None),
    ],
)
async def test_bridge_processes_only_native_form_decision(ui_action, checked, decision):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    preview = {"current_title": "Тестовый список", "empty_at_check": True}
    pending = {
        "id": "test",
        "contextId": "context",
        "status": {
            "state": "TASK_STATE_INPUT_REQUIRED",
            "message": {
                "parts": [
                    {
                        "data": {
                            "type": "confirmation",
                            "confirmation_id": "synthetic-secret",
                            "operation": "tasks_delete_tasklist",
                            "arguments": preview,
                        }
                    }
                ]
            },
        },
    }
    completed = {
        **pending,
        "status": {"state": "TASK_STATE_COMPLETED"},
        "artifacts": [],
    }
    requests = []

    def handle(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if payload["method"] == "GetTask":
            return httpx.Response(200, json={"result": pending})
        return httpx.Response(200, json={"result": {"task": completed}})

    ctx = SimpleNamespace(
        elicit=AsyncMock(
            return_value=SimpleNamespace(
                action=ui_action,
                data=ApprovalForm(approve=checked),
            )
        )
    )

    async def confirm(operation, arguments):
        return await confirm_in_opencode(ctx, operation, arguments)

    with httpx.Client(
        base_url="http://test", transport=httpx.MockTransport(handle)
    ) as client:
        result = await delegate(client, task_id="test", confirm=confirm)

    shown = ctx.elicit.call_args.kwargs["message"]
    assert "Тестовый список" in shown
    assert "synthetic-secret" not in shown and "synthetic-secret" not in json.dumps(
        result
    )
    if decision is None:
        assert [x["method"] for x in requests] == ["GetTask"]
        assert result["state"] == "TASK_STATE_INPUT_REQUIRED"
    else:
        assert [x["method"] for x in requests] == ["GetTask", "SendMessage"]
        message = requests[1]["params"]["message"]
        assert message["taskId"] == "test" and message["contextId"] == "context"
        assert message["parts"] == [
            {
                "data": {"action": decision, "confirmation_id": "synthetic-secret"},
                "mediaType": "application/json",
            }
        ]
        assert result["state"] == "TASK_STATE_COMPLETED"
