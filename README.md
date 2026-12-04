# Blue-Green Deployment Visualizer

Interactive learning tool that runs **real** blue-green deployments with FastAPI application instances in Docker, traffic switching through Nginx, and a live dashboard (WebSockets, health checks, rollback, and monitoring).

## How blue-green works here

1. **Blue** is the first live environment. All public traffic goes to the active instance through Nginx.
2. You edit FastAPI source in the UI and click **Deploy Changes**.
3. The controller validates code, saves an immutable snapshot, starts a new container on the **inactive** color (Green, then Blue, alternating).
4. The controller runs HTTP health checks against `GET /health-check` on the new container.
5. If healthy, Nginx upstream is updated and reloaded so `GET /api/data` hits the new instance.
6. The previous instance stays **standby** during a monitor window (default 30s) so you can **Rollback**.
7. After the monitor window, the standby instance is terminated automatically unless you rolled back.

Failed health checks never switch Nginx; production stays on the last healthy instance.

## Video Demo

https://github.com/user-attachments/assets/1267034c-a5c3-48fa-9a19-dd9f73a64460



## Prerequisites

- Docker Desktop (or Docker Engine) with Compose v2
- Ports **8081** (UI + API via Nginx) and **8080** (controller direct, optional)

## Run

From the project root:

```bash
docker compose up --build
```

Open the dashboard:

- **Recommended:** [http://localhost:8081](http://localhost:8081) — UI, WebSocket, and client simulator all use the same Nginx entrypoint.
- Direct controller only: [http://localhost:8080](http://localhost:8080) — client simulator still calls Nginx on port 8081.

On first start the controller builds the `bg-app-instance` image, creates **Blue** `inst-blue-001`, health-checks it, and points Nginx at that container.

## Test scenarios

### Successful deploy

1. Open the UI and click **Send Request** (or enable **Auto**).
2. Change `/api/data` message or version in the editor.
3. **Deploy Changes** — watch stages in the header, new Green (or Blue) instance card, traffic chip animation.
4. Confirm JSON includes `instance_id`, `environment`, and updated `version`.

### Failed health check (required)

Replace the health endpoint with HTTP 400:

```python
@app.get("/health-check")
def health_check():
    return JSONResponse(content={"status": "unhealthy"}, status_code=400)
```

Deploy. After **3** failed checks (~10s), the new instance is terminated, Nginx stays on Blue, and deployment shows failure.

### Rollback

After a successful deploy, during the monitor countdown click **Rollback** and confirm. Traffic returns to the standby instance; the failed/new active instance is cleaned up when safe.

### Monitor auto-cleanup

Let the monitor timer reach zero after a good deploy. The standby instance is terminated automatically; snapshots remain under `deployments/` for recreation.

## Architecture

| Component | Role |
|-----------|------|
| `controller` | FastAPI deployment API, WebSocket hub, Docker orchestration |
| `nginx` | Public reverse proxy; `active-upstream.conf` selects the live container |
| `bg-*` containers | Dynamic FastAPI apps from saved snapshots (not in Compose) |

Application code never runs inside the controller process. Each deployment mounts a snapshot into an isolated app container (`mem_limit`, `no-new-privileges`, single bridge network).

### Docker socket security

The controller mounts `/var/run/docker.sock` so it can create and destroy app containers. This grants significant control over the host Docker daemon. Use only on a trusted development machine; do not expose the controller or the socket to untrusted networks or expose the Docker API over TCP.

## Project layout

```text
backend/           Deployment controller
frontend/          Dashboard (HTML, CSS, vanilla JS, CodeMirror)
nginx/             Nginx config and mutable upstream file
app-instance/      Base image + runner that loads snapshot code
deployments/       Immutable per-deploy source snapshots
docker-compose.yml Controller + Nginx
```

## Configuration (environment)

| Variable | Default | Meaning |
|----------|---------|---------|
| `MONITOR_SECONDS` | `30` | Standby window before auto-terminate |
| `HEALTH_INTERVAL_SEC` | `5` | Delay between health retries |
| `HEALTH_MAX_ATTEMPTS` | `3` | Max consecutive health attempts before deploy fails and the new instance is terminated |
| `HEALTH_TIMEOUT_SEC` | `3` | Per health-check timeout |

## API surface (instances)

Each running instance serves:

- `GET /health-check` — from your edited code (200 = healthy)
- `GET /api/data` — from your edited code; response JSON is enriched with `instance_id` and environment metadata
- `GET /metadata` — instance id, version, environment

Public traffic through Nginx uses `/api/data` and `/health-check` on the active upstream only.
