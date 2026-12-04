import asyncio
import os
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from default_source import DEFAULT_SOURCE
from deployment import DeploymentService

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
APP_BUILD_CONTEXT = os.environ.get("APP_BUILD_CONTEXT", "/app/app-instance")
NGINX_INTERNAL_URL = os.environ.get("NGINX_INTERNAL_URL", "http://nginx/api/data")

app = FastAPI(title="Blue-Green Deployment Controller")
deployment: DeploymentService | None = None
ws_clients: set[WebSocket] = set()


class DeployBody(BaseModel):
    source: str


class TerminateBody(BaseModel):
    instance_id: str


async def broadcast(message: dict) -> None:
    dead: list[WebSocket] = []
    for socket in ws_clients:
        try:
            await socket.send_json(message)
        except Exception:
            dead.append(socket)
    for socket in dead:
        ws_clients.discard(socket)


@app.on_event("startup")
async def on_startup() -> None:
    global deployment
    deployment = DeploymentService(emit=broadcast)
    asyncio.create_task(deployment.startup(APP_BUILD_CONTEXT))
    asyncio.create_task(_status_poller())


async def _status_poller() -> None:
    while True:
        await asyncio.sleep(3)
        if deployment:
            for inst in deployment.state.instances.values():
                inst.docker_status = deployment.docker.container_status(inst.instance_id)
            await deployment._emit_state()


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(FRONTEND_DIR / "index.html")


app.mount("/assets", StaticFiles(directory=FRONTEND_DIR), name="assets")


@app.get("/api/state")
async def api_state():
    return deployment.get_public_state() if deployment else {}


@app.get("/api/default-source")
async def api_default_source():
    return {"source": DEFAULT_SOURCE}


@app.get("/client/api/data")
async def client_through_nginx():
    start = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            upstream = await client.get(NGINX_INTERNAL_URL)
    except httpx.HTTPError as exc:
        return JSONResponse(status_code=502, content={"error": str(exc)})
    elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type", "application/json"),
        headers={"X-Simulator-Latency-Ms": str(elapsed_ms), "X-Routed-Via": "nginx"},
    )


@app.post("/api/deploy")
async def api_deploy(body: DeployBody):
    if not deployment:
        return {"ok": False, "error": "Controller not ready"}
    return await deployment.deploy(body.source)


@app.post("/api/rollback")
async def api_rollback():
    if not deployment:
        return {"ok": False, "error": "Controller not ready"}
    return await deployment.rollback()


@app.post("/api/restart")
async def api_restart():
    if not deployment:
        return {"ok": False, "error": "Controller not ready"}
    return await deployment.restart_to_default(APP_BUILD_CONTEXT)


@app.post("/api/terminate")
async def api_terminate(body: TerminateBody):
    if not deployment:
        return {"ok": False, "error": "Controller not ready"}
    return await deployment.terminate(body.instance_id)


@app.post("/internal/log")
async def internal_log(payload: dict):
    if deployment:
        await deployment.record_request_log(payload)
    return {"ok": True}


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    ws_clients.add(websocket)
    if deployment:
        await websocket.send_json({"type": "state", "state": deployment.get_public_state()})
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        ws_clients.discard(websocket)