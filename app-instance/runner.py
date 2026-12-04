import importlib.util
import json
import os
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from starlette.responses import Response

INSTANCE_ID = os.environ.get("INSTANCE_ID", "unknown")
ENVIRONMENT = os.environ.get("ENVIRONMENT", "blue")
VERSION = os.environ.get("VERSION", "1.0")
CONTROLLER_URL = os.environ.get("CONTROLLER_URL", "http://controller:8080")

user_path = Path("/app/instance/main.py")
if user_path.exists():
    spec = importlib.util.spec_from_file_location("user_main", user_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    app = getattr(module, "app", None)
else:
    app = None

if app is None:
    app = FastAPI()

    @app.get("/health-check")
    def health_check():
        return {"status": "healthy"}

    @app.get("/api/data")
    def get_data():
        return {
            "message": "Hello from version 1",
            "version": "1.0",
            "environment": "blue",
        }


async def _emit_log(method: str, path: str, status: int, elapsed_ms: float, level: str = "ok"):
    payload = {
        "type": "request",
        "instance_id": INSTANCE_ID,
        "method": method,
        "endpoint": path,
        "status": status,
        "response_time_ms": round(elapsed_ms, 2),
        "level": level,
    }
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            await client.post(f"{CONTROLLER_URL}/internal/log", json=payload)
    except Exception:
        pass


@app.middleware("http")
async def enrich_and_log(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    elapsed = (time.perf_counter() - start) * 1000
    path = request.url.path
    status = response.status_code
    level = "ok" if 200 <= status < 400 else "warn" if status < 500 else "error"
    await _emit_log(request.method, path, status, elapsed, level)

    if path == "/api/data" and response.headers.get("content-type", "").startswith("application/json"):
        body = b""
        async for chunk in response.body_iterator:
            body += chunk
        try:
            data = json.loads(body.decode() or "{}")
        except json.JSONDecodeError:
            return Response(content=body, status_code=status, headers=dict(response.headers), media_type=response.media_type)
        data.setdefault("instance_id", INSTANCE_ID)
        data.setdefault("environment", ENVIRONMENT)
        data.setdefault("version", VERSION)
        return Response(
            content=json.dumps(data),
            status_code=status,
            media_type="application/json",
        )

    return response


@app.get("/metadata")
def metadata():
    return {
        "instance_id": INSTANCE_ID,
        "environment": ENVIRONMENT,
        "version": VERSION,
    }