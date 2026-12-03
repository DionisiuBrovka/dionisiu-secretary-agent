import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager

from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks.database_task_store import DatabaseTaskStore
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
from fastapi import FastAPI, Request
from google.protobuf.json_format import ParseDict
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import BaseModel, Field
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import create_async_engine
from starlette.responses import JSONResponse, Response

from secretary.agent import Secretary, load_skills
from secretary.auth import Auth
from secretary.config import Settings
from secretary.mcp_bridge import mcp_http
from secretary.schedule import scheduler_loop
from secretary.server import Executor
from secretary.storage import database, now

PUBLIC = {
    ("GET", "/healthz"),
    ("GET", "/.well-known/agent-card.json"),
    ("POST", "/auth/token"),
}


class StructuredLog(logging.Formatter):
    def format(self, record):
        return json.dumps(
            {
                "time": now(),
                "level": record.levelname,
                "event": record.getMessage(),
                **{
                    key: getattr(record, key)
                    for key in ("tool", "request_id", "error_type")
                    if hasattr(record, key)
                },
            },
            ensure_ascii=False,
        )


def configure_logging(settings):
    handler = logging.StreamHandler()
    handler.setFormatter(StructuredLog())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(settings.log_level)
    for name in (
        "httpx",
        "httpcore",
        "openai",
        "googleapiclient",
        "oauthlib",
        "urllib3",
        "a2a",
        "uvicorn.error",
    ):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = False
        logger.addHandler(logging.NullHandler())


def create_app(settings=None, *, models=None):
    cfg = settings or Settings()
    os.umask(0o077)
    if not cfg.telemetry_enabled:
        for var in (
            "LANGSMITH_TRACING",
            "LANGCHAIN_TRACING_V2",
            "LANGSMITH_TRACING_V2",
            "OTEL_SDK_DISABLED",
        ):
            os.environ[var] = "true" if var == "OTEL_SDK_DISABLED" else "false"
    auth = Auth(cfg)
    engine = create_async_engine(
        URL.create("sqlite+aiosqlite", database=str(cfg.control_db_path.absolute()))
    )
    task_store = DatabaseTaskStore(engine, owner_resolver=lambda _: "owner")
    executor = Executor(task_store)
    skills = load_skills(cfg.app_content_dir)
    card = AgentCard(
        name="Dionisiu Secretary",
        description="dionisiu-secretary. Персональный секретарь. Русский и English.",
        version="0.1.0",
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=["text/plain", "application/json"],
        default_output_modes=[
            "text/plain",
            "application/json",
            "application/octet-stream",
        ],
        skills=[
            AgentSkill(
                id=name,
                name=skill["name"],
                description=skill["description"],
                tags=skill["tags"],
                examples=skill.get("examples", []),
            )
            for name, skill in skills.items()
        ],
        supported_interfaces=[
            AgentInterface(
                protocol_binding="JSONRPC",
                protocol_version="1.0",
                url=cfg.app_public_url.rstrip("/") + "/a2a",
            )
        ],
    )
    if cfg.auth_enabled:
        ParseDict(
            {
                "securitySchemes": {
                    "bearer": {"httpAuthSecurityScheme": {"scheme": "bearer"}}
                },
                "securityRequirements": [{"schemes": {"bearer": {"list": []}}}],
            },
            card,
        )
    handler = DefaultRequestHandler(
        agent_executor=executor, task_store=task_store, agent_card=card
    )

    @asynccontextmanager
    async def lifespan(app):
        import fcntl

        lock_path = cfg.control_db_path.with_suffix(".service.lock")
        with lock_path.open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                await task_store.initialize()
                with database(cfg.checkpoint_db_path):
                    pass
                async with AsyncSqliteSaver.from_conn_string(
                    str(cfg.checkpoint_db_path)
                ) as saver:
                    await saver.setup()
                    executor.agent = Secretary(cfg, saver, models)
                    logging.getLogger(__name__).info(
                        "Инструменты загружены. Google Calendar: %s. Gmail: %s. Google Tasks: %s.",
                        "включён"
                        if "calendar_get_events" in executor.agent.handlers
                        else "выключен",
                        "включён"
                        if "gmail_search" in executor.agent.handlers
                        else "выключен",
                        "выключен"
                        if "tasks_list_tasks" not in executor.agent.handlers
                        else "чтение"
                        if cfg.tasks_read_only
                        else "чтение и запись",
                    )
                    scheduler = None
                    stop = asyncio.Event()
                    if cfg.schedules_enabled and cfg.app_env != "test":
                        scheduler = asyncio.create_task(
                            scheduler_loop(cfg, app, stop)
                        )
                    try:
                        async with mcp_sessions.run():
                            yield
                    finally:
                        if scheduler:
                            stop.set()
                            scheduler.cancel()
                            await asyncio.gather(scheduler, return_exceptions=True)
            finally:
                await engine.dispose()

    app = FastAPI(
        title="Dionisiu Secretary",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.executor = executor
    app.router.routes.extend(
        create_agent_card_routes(card, cache_control="public, max-age=60")
    )
    app.router.routes.extend(create_jsonrpc_routes(handler, "/a2a"))
    mcp_app, mcp_sessions = mcp_http(cfg)
    app.mount("/mcp", mcp_app)

    @app.middleware("http")
    async def authorize(request, next_handler):
        if request.method == "POST":
            limit = 8192 if request.url.path == "/auth/token" else 128 * 1024
            if (
                request.headers.get("content-length", "").isdigit()
                and int(request.headers["content-length"]) > limit
            ):
                return Response(status_code=413)
        protected = (request.method, request.url.path) not in PUBLIC
        if protected and not await asyncio.to_thread(auth.valid, bearer(request)):
            return JSONResponse(
                {"error": "unauthorized"}, 401, headers={"WWW-Authenticate": "Bearer"}
            )
        response = await next_handler(request)
        if protected or request.url.path == "/auth/token":
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/healthz")
    async def health():
        ready = executor.agent is not None
        return JSONResponse(
            {"status": "ok" if ready else "starting"}, 200 if ready else 503
        )

    @app.post("/auth/token")
    async def exchange(data: Pin):
        status, result = await asyncio.to_thread(auth.exchange, data.pin)
        return JSONResponse(
            result
            or {
                "error": {
                    401: "invalid_credentials",
                    404: "pin_disabled",
                    429: "too_many_attempts",
                }[status]
            },
            status,
        )

    @app.post("/auth/revoke")
    async def revoke(request: Request):
        token = bearer(request)
        if token and token == cfg.auth_bearer_token.get_secret_value():
            return JSONResponse({"error": "rotate_static_token_in_configuration"}, 409)
        await asyncio.to_thread(auth.revoke, token)
        return Response(status_code=204)

    @app.get("/audit")
    async def audit(limit: int = 50):
        if not cfg.audit_enabled:
            return JSONResponse({"error": "audit_disabled"}, 404)
        operations = executor.agent.operations
        await asyncio.to_thread(operations.flush_audit)

        def read_audit():
            operations.flush_audit()
            return operations.recent(max(1, min(500, limit)))

        return await asyncio.to_thread(read_audit)

    return app


class Pin(BaseModel):
    pin: str = Field(min_length=1, max_length=128)


def bearer(request):
    name, _, token = request.headers.get("authorization", "").partition(" ")
    if name.casefold() == "bearer" and token:
        return token
    return request.headers.get("x-api-key", "")
