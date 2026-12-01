import logging
import os
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.requests import Request
from starlette.responses import JSONResponse

from geenii import project_mcp
from geenii.config import APP_VERSION, MCP_AUTOLOAD, WWW_DIR, get_cors_settings
from geenii.datamodels import Problem
from geenii.g import init_global_agent_registry, init_global_skill_registry
from geenii.ibc.tools import init_builtin_ibc_tools_stubs
from geenii.logs import init_logging
from geenii.mcp_loader import get_mcp_loader, shutdown_mcp_loader
from geenii.plugins import load_plugins, plugin_tools
from geenii.server.router import app_router
from geenii.tool.registry import ToolRegistry
from geenii.tools import init_builtin_os_tools, init_builtin_webtools

# Same setup as the CLI (honours GEENII_LOGGING / GEENII_LOG_NAME). A no-op when the CLI
# already configured logging; needed when uvicorn imports this module in a fresh process (--reload).
init_logging("geenii-server")

# dotenv.load_dotenv(GEENII_DIR + "/.env", override=True, verbose=True)

# redis_listener_stop_event = asyncio.Event()

# async def initialize_supervisor():
#     print("Initializing supervisor...")
#     supervisor = Supervisor()
#     await supervisor.ensure("geenii_startup", ProcConfig(name="geenii_startup", restart=False, cmd=["/bin/bash", "-c", "echo 'Geenii API Server Started'"]))
#     await supervisor.ensure("geenii_pulse", ProcConfig(name="geenii_pulse", restart=True, cmd=["/bin/bash", "-c", "while true; do echo `date`; sleep 60; done"]))
#
#     # register a self-diagnostics proc on startup
#     cmd = shlex.split(config.GEENII_BIN)
#     cmd += ["info"]
#     await supervisor.ensure("geenii_self_diagnostics", ProcConfig(name="geenii_self_diagnostics", restart=False, cmd=cmd))
#
#     return supervisor


# async def initialize_scheduler(supervisor: Supervisor):
#     print("Initializing scheduler...")
#     scheduler = Scheduler()
#     scheduler.load_config(f"{GEENII_DIR}/scheduler.json")
#     await scheduler.start()
#
#     # async def enqueue_agent_proc(*args):
#     #     name = f"agent-test-{uuid.uuid4().hex[:6]}"
#     #     cmd = shlex.split(GEENII_BIN)
#     #     cmd += ["agents", "ask", "--name", "geenii:core", "Are you self-aware?"]
#     #     await supervisor.ensure(name, ProcConfig(name="geenii_core_awareness_check", cmd=cmd, restart=False))
#     #
#     # await scheduler.add_task(ScheduledTask(
#     #     name="geenii_agent_test_proc_task",
#     #     cron="* * * * *",  # every 5 minutes
#     #     module="",
#     #     run_fn=enqueue_agent_proc,
#     #
#     # ))
#
#     return scheduler


async def initialize_plugins():
    print("Initializing plugins...")
    plugins = load_plugins()
    for p in plugins.values():
        print(f"  plugin '{p.name}' ({p.path}): {'FAILED: ' + p.error if p.error else 'ok'}")
    return plugins


async def initialize_agent_registry():
    print("Initializing agent registry...")
    return init_global_agent_registry(projects=True)


async def initialize_tool_registry():
    print("Initializing tool registry...")
    registry = ToolRegistry()
    init_builtin_os_tools(registry)
    init_builtin_webtools(registry)
    init_builtin_ibc_tools_stubs(registry)
    for tool in plugin_tools().list_tools():
        registry.register(tool)
    # MCP servers can take long to start (e.g. pulling docker images), so their tools are discovered
    # in the background and added to the registry as each server becomes ready
    loader = get_mcp_loader()
    loader.attach(registry)
    if MCP_AUTOLOAD:
        loader.start()
    return registry


# async def initialize_app_registry():
#     print("Initializing apps...")
#     apps = AppRegistry()
#     apps.load_apps_from_directory(f"{GEENII_DIR}/apps")
#     print(f"Initialized {len(apps.apps)} apps: {list(apps.apps.keys())}")
#     return apps


async def initialize_skill_registry():
    print("Initializing skill registry...")
    skill_registry = init_global_skill_registry()
    return skill_registry


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Plugins (before the registries, which include plugin agents and tools)
    app.state.plugins = await initialize_plugins()
    # Agent Registry
    app.state.agent_registry = await initialize_agent_registry()
    # Tool Registry
    app.state.tool_registry = await initialize_tool_registry()
    # Skill Registry
    app.state.skill_registry = await initialize_skill_registry()
    # Apps
    # app.state.app_registry = await initialize_app_registry()
    # Supervisor
    # app.state.supervisor = await initialize_supervisor()
    # Scheduler
    # app.state.scheduler = await initialize_scheduler(app.state.supervisor)
    # Redis
    # task = asyncio.create_task(redis_pubsub_listener(redis_listener_stop_event))
    # Chat Server
    # app.state.chat_server = ChatServerState(app)
    # await app.state.chat_server.startup()
    try:
        yield
    finally:
        # cancels queued MCP discoveries; running ones finish in their threads
        shutdown_mcp_loader()
        project_mcp.shutdown()
        # await app.state.chat_server.stop()
        # await app.state.scheduler.stop()
        # await app.state.supervisor.stop()
        # cleanup tool registry if needed
        # if app.state.tool_registry:
        #    del app.state.tool_registry

        # signal the Redis listener to stop
        # redis_listener_stop_event.set()
        # task.cancel()
        # with contextlib.suppress(Exception):
        #    await task
        pass


app = FastAPI(lifespan=lifespan, title="Geenii API", version=APP_VERSION)


# Catch-all for unhandled exceptions -> 500 Problem JSON.
# Implemented as a middleware instead of an Exception handler: Starlette routes Exception handlers
# to the outermost ServerErrorMiddleware, which bypasses CORS, so browsers could not read the error.
# Registered before CORSMiddleware so that it runs inside it.
@app.middleware("http")
async def unhandled_exception_middleware(request: Request, call_next):
    try:
        return await call_next(request)
    except Exception as exc:
        logging.error(f"Unhandled exception: {exc}", exc_info=True)
        problem = Problem(error="Internal Server Error", status=500, detail=str(exc))
        return JSONResponse(status_code=500, content=problem.model_dump(), media_type="application/json")


# Note: Middlewares are executed in reverse order of addition (LIFO)
# CORS is configured in the `cors` section of settings.json (read once at startup, see config.get_cors_settings)
_cors = get_cors_settings()
logging.info(f"CORS allowed origins: {_cors['allow_origins']} (regex: {_cors['allow_origin_regex']})")
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors["allow_origins"],
    allow_origin_regex=_cors["allow_origin_regex"],
    allow_credentials=_cors["allow_credentials"],
    allow_methods=_cors["allow_methods"],
    allow_headers=_cors["allow_headers"],
)
# # Request Logger Middleware
# app.add_middleware(
#     RequestLoggerMiddleware,
#     log_body=True,
#     log_headers=True,
#     max_body_size=5000,
#     exclude_paths=["/health", "/docs", "/openapi.json"],
#     sensitive_headers=["authorization", "x-api-key", "cookie"],
#     log_file="data/logs/app_requests.log"
# )
# # Proxy Middleware for OpenAI API
# app.add_middleware(
#     ProxyMiddleware,
#     target_url="https://api.openai.com/",
#     path_prefix="/openai/",
#     timeout=30.0
# )
# # Proxy Middleware for Anthropic API
# app.add_middleware(
#     ProxyMiddleware,
#     target_url="https://api.anthropic.com/",
#     path_prefix="/anthropic/",
#     timeout=30.0
# )


# Global exception handlers that emit Problem JSON responses
@app.exception_handler(HTTPException)
async def http_exception_handler(_: Request, exc: HTTPException):
    problem = Problem(
        error=exc.detail or exc.status_code,
        status=exc.status_code,
        detail=str(exc.detail),
    )
    return JSONResponse(
        status_code=exc.status_code,
        content=problem.model_dump(),
        media_type="application/json",
    )


app.include_router(app_router, prefix="")

# Web GUI; mounted last so the API routes take precedence
if WWW_DIR is not None and os.path.isdir(WWW_DIR):
    app.mount("/", StaticFiles(directory=WWW_DIR, html=True), name="www")
else:
    logging.warning(f"Web GUI directory not found, not serving it: {WWW_DIR}")

# # WebSocket endpoint
# @app.websocket("/ws")
# async def websocket_endpoint(websocket: WebSocket, user = Security(dep_current_token_user)):
#
#     print(f"WebSocket connection request from user: {user}")
#
#     # get the request headers and query parameters
#     headers = websocket.headers
#     query_params = websocket.query_params
#     print(f"WebSocket connection request", headers, query_params)
#
#     context = {
#         "user": user,
#     }
#
#     await manager.connect(websocket)
#     # await manager.broadcast(json.dumps({
#     #     "type": "client_connected",
#     #     #"client_id": client_id,
#     #     #"message": f"Client {client_id} connected"
#     # }))
#     # await manager.send_json(websocket, {
#     #     "type": "event",
#     #     "event": "connected",
#     #     "data": {
#     #         "message": "WebSocket connection established"
#     #     }
#     # })
#     try:
#         # print number of active connections
#         print(f"Active WebSocket connections: {len(manager.active_connections)}")
#
#         while True:
#             # Receive message from client
#             data = await websocket.receive_text()
#             await process_message(websocket, data, context=context)
#
#     except WebSocketDisconnect:
#         manager.disconnect(websocket)
#         # await manager.broadcast(json.dumps({
#         #     "type": "client_disconnected",
#         #     "message": "A client disconnected"
#         # }))
#         print("WebSocket Disconnected")
#     finally:
#         # Cleanup all topics for this socket
#         async with subs_lock:
#             topics_to_remove = []
#             for topic, sockets in subscriptions.items():
#                 if websocket in sockets:
#                     sockets.remove(websocket)
#                     if not sockets:
#                         topics_to_remove.append(topic)
#             for topic in topics_to_remove:
#                 del subscriptions[topic]
#
#
# def test_websocket():
#     client = TestClient(app)
#     with client.websocket_connect("/ws") as websocket:
#         data = websocket.receive_json()
#         #assert data == {"msg": "Hello WebSocket"}
#         print("WebSocket Test Received:", data)
#
#
# if __name__ == "__main__":
#     test_websocket()

if __name__ == "__main__":
    # ensure data directories exist
    # os.makedirs(f"{GEENII_DIR}/apps", exist_ok=True)
    # os.makedirs(f"{GEENII_DIR}/cache", exist_ok=True)
    # os.makedirs(f"{GEENII_DIR}/sessions", exist_ok=True)
    # os.makedirs(f"{GEENII_DIR}/tmp", exist_ok=True)

    GEENII_SERVER_HOST = os.getenv("GEENII_SERVER_HOST", "127.0.0.1")
    GEENII_SERVER_PORT = os.getenv("GEENII_SERVER_PORT", "33311")
    uvicorn.run(
        app,
        host=GEENII_SERVER_HOST,
        port=int(GEENII_SERVER_PORT),
        workers=1,
        reload=False,
        log_level="info",
    )

# async def serve():
#     config = uvicorn.Config(app, host="127.0.0.1", port=33311, log_level="info")
#     server = uvicorn.Server(config)
#
#     # Custom shutdown on SIGTERM/SIGINT
#     loop = asyncio.get_running_loop()
#     for sig in (signal.SIGTERM, signal.SIGINT):
#         print(f"Registering signal handler for {sig}")
#         loop.add_signal_handler(sig, server.handle_exit, sig, None)
#
#     await server.serve()
#
# if __name__ == "__main__":
#     asyncio.run(serve())
