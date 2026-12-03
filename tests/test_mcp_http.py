import asyncio
import json
import socket
from pathlib import Path

import pytest

pytest.importorskip("mcp")

import httpx
import uvicorn
from langchain_core.messages import AIMessage
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from secretary.config import Settings
from secretary.main import create_app
from test_agent import models

PROFILE = Path(__file__).resolve().parents[1] / "profile"


async def test_mcp_http_end_to_end(tmp_path):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    base = f"http://127.0.0.1:{port}"
    cfg = Settings(
        _env_file=None,
        app_env="test",
        auth_bearer_token="s" * 36,
        app_content_dir=PROFILE,
        memory_db_path=tmp_path / "memory.sqlite3",
        checkpoint_db_path=tmp_path / "checkpoint.sqlite3",
        audit_db_path=tmp_path / "audit.sqlite3",
        control_db_path=tmp_path / "control.sqlite3",
        app_public_url=base,
        gmail_enabled=False,
        calendar_enabled=False,
        llm_max_tool_calls=4,
    )
    app = create_app(cfg, models=models(cfg, AIMessage(content="Ответ.")))
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        import httpx2

        client = httpx2.AsyncClient(
            headers={"X-API-Key": cfg.auth_bearer_token.get_secret_value()},
            timeout=60.0,
        )
        async with streamable_http_client(f"{base}/mcp", http_client=client) as (
            read,
            write,
        ):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                assert [tool.name for tool in tools.tools] == ["ask_secretary"]
                result = await session.call_tool("ask_secretary", {"text": "Привет"})
                payload = json.loads(result.content[0].text)
                assert payload["state"] == "TASK_STATE_COMPLETED"
                assert payload["answer"] == "Ответ."
        anon = httpx.AsyncClient(timeout=10.0)
        response = await anon.post(
            f"{base}/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "probe", "version": "1"},
                },
            },
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )
        assert response.status_code == 401
        await anon.aclose()
    finally:
        server.should_exit = True
        await task
    await client.aclose()
