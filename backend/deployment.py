import asyncio
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable

import httpx

from code_validator import CodeValidationError, validate_source
from default_source import DEFAULT_SOURCE
from docker_manager import DEPLOYMENTS_DIR, DockerManager
from nginx_manager import NginxManager

HEALTH_INTERVAL = float(__import__("os").environ.get("HEALTH_INTERVAL_SEC", "5"))
HEALTH_MAX_ATTEMPTS = int(__import__("os").environ.get("HEALTH_MAX_ATTEMPTS", "3"))
HEALTH_TIMEOUT = float(__import__("os").environ.get("HEALTH_TIMEOUT_SEC", "3"))
MONITOR_SECONDS = int(__import__("os").environ.get("MONITOR_SECONDS", "30"))


class InstancePhase(str, Enum):
    PROVISIONING = "provisioning"
    ACTIVE = "active"
    STANDBY = "standby"
    UNHEALTHY = "unhealthy"
    TERMINATING = "terminating"
    TERMINATED = "terminated"


@dataclass
class InstanceRecord:
    instance_id: str
    environment: str
    version: str
    snapshot_id: str
    container_host: str
    phase: InstancePhase
    health: str = "unknown"
    traffic: bool = False
    request_count: int = 0
    created_at: str = field(default_factory=lambda: _now())
    docker_status: str = "creating"


@dataclass
class DeploymentState:
    instances: dict[str, InstanceRecord] = field(default_factory=dict)
    active_instance_id: str | None = None
    previous_instance_id: str | None = None
    standby_instance_id: str | None = None
    next_color: str = "green"
    deployment_busy: bool = False
    traffic_switching: bool = False
    rollback_busy: bool = False
    monitor_task: asyncio.Task | None = None
    monitor_remaining: int = 0
    last_deployment_status: str | None = None
    snapshots: dict[str, str] = field(default_factory=dict)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S")


class DeploymentService:
    def __init__(self, emit: Callable[[dict], Any]) -> None:
        self.emit = emit
        self.docker = DockerManager()
        self.nginx = NginxManager()
        self.state = DeploymentState()
        self._lock = asyncio.Lock()
        self.logs: list[dict] = []
        self._version_counter = 1
        self._last_health_probe: dict[str, float] = {}

    async def startup(self, app_build_context: str) -> None:
        try:
            self.docker.ensure_network()
            self.docker.ensure_image(app_build_context)
            await self._bootstrap_blue()
        except Exception as exc:
            self.state.last_deployment_status = f"Startup failed: {exc}"
            await self._emit_event("deployment", self.state.last_deployment_status, level="error", stage="failed")
            await self._emit_state()

    async def _bootstrap_blue(self) -> None:
        snapshot_id = self._save_snapshot(DEFAULT_SOURCE, "initial-blue")
        instance_id = "inst-blue-001"
        self._version_counter = 1
        version = "1.0"
        await self._emit_event("deployment", "Creating initial Blue instance")
        record = await self._provision_instance(
            instance_id=instance_id,
            environment="blue",
            version=version,
            snapshot_id=snapshot_id,
        )
        healthy = await self._wait_healthy(record)
        if not healthy:
            record.health = "unhealthy"
            self.state.last_deployment_status = "Initial Blue failed health checks"
            await self._emit_event("deployment", self.state.last_deployment_status, level="error", stage="failed")
            await self._safe_terminate(instance_id, production_guard=False)
            await self._emit_state()
            return
        record.health = "healthy"
        record.phase = InstancePhase.ACTIVE
        self.nginx.switch_upstream(record.container_host)
        record.traffic = True
        self.state.active_instance_id = instance_id
        self.state.next_color = "green"
        await self._emit_event("deployment", "Initial Blue is live")
        await self._emit_state()

    def _save_snapshot(self, source: str, label: str) -> str:
        snapshot_id = f"{label}-{uuid.uuid4().hex[:8]}"
        target = DEPLOYMENTS_DIR / snapshot_id
        target.mkdir(parents=True, exist_ok=True)
        (target / "main.py").write_text(source, encoding="utf-8")
        self.state.snapshots[snapshot_id] = source
        return snapshot_id

    async def deploy(self, source: str) -> dict:
        async with self._lock:
            if self.state.deployment_busy:
                return {"ok": False, "error": "Deployment already in progress"}
            self.state.deployment_busy = True
            self.state.last_deployment_status = None
        try:
            await self._emit_event("deploy", "Validating code", stage="validating")
            try:
                validate_source(source)
            except CodeValidationError as exc:
                self.state.last_deployment_status = f"Validation failed: {exc}"
                await self._emit_event("deploy", self.state.last_deployment_status, level="error", stage="failed")
                return {"ok": False, "error": str(exc)}

            active = self._get_instance(self.state.active_instance_id)
            if not active:
                hint = self.state.last_deployment_status or "Initial Blue did not start"
                return {"ok": False, "error": f"No active instance. {hint}"}

            environment = self.state.next_color
            self._version_counter += 1
            version = f"{self._version_counter}.0"
            instance_id = f"inst-{environment}-{self._version_counter:03d}"

            await self._emit_event("deploy", "Creating instance", stage="creating")
            snapshot_id = self._save_snapshot(source, f"deploy-{environment}")

            record = await self._provision_instance(instance_id, environment, version, snapshot_id)

            await self._emit_event("deploy", "Running health checks", stage="health")
            healthy = await self._wait_healthy(record)
            if not healthy:
                record.health = "unhealthy"
                self.state.last_deployment_status = "Deployment failed: health checks did not pass"
                await self._emit_event(
                    "deploy",
                    self.state.last_deployment_status,
                    level="error",
                    stage="failed",
                )
                await self._emit_event(
                    "instance",
                    f"Terminating unhealthy deployment {instance_id}",
                    instance_id=instance_id,
                )
                await self._safe_terminate(instance_id, production_guard=False)
                await self._emit_state()
                return {"ok": False, "error": "Health checks failed", "instance_id": instance_id}

            await self._emit_event("deploy", "Switching traffic", stage="switching")
            self.state.traffic_switching = True
            try:
                self.nginx.switch_upstream(record.container_host)
            except Exception as exc:
                self.state.traffic_switching = False
                record.phase = InstancePhase.UNHEALTHY
                self.state.last_deployment_status = f"Nginx switch failed: {exc}"
                await self._emit_event("deploy", self.state.last_deployment_status, level="error", stage="failed")
                await self._emit_state()
                return {"ok": False, "error": str(exc)}
            finally:
                self.state.traffic_switching = False

            if active.traffic:
                active.traffic = False
                active.phase = InstancePhase.STANDBY
            self.state.previous_instance_id = active.instance_id
            self.state.standby_instance_id = active.instance_id

            record.traffic = True
            record.phase = InstancePhase.ACTIVE
            record.health = "healthy"
            self.state.active_instance_id = instance_id
            self.state.next_color = "blue" if environment == "green" else "green"
            self.state.last_deployment_status = "Deployment succeeded"
            await self._emit_event("deploy", "Monitoring deployment", stage="monitoring")
            await self._emit_state()
            await self._start_monitor(active.instance_id)
            await self._emit_event("deploy", "Deployment completed", stage="completed")
            return {"ok": True, "instance_id": instance_id}
        finally:
            self.state.deployment_busy = False
            await self._emit_state()

    async def restart_to_default(self, app_build_context: str) -> dict:
        async with self._lock:
            if self.state.deployment_busy or self.state.rollback_busy or self.state.traffic_switching:
                return {"ok": False, "error": "System busy; try again shortly"}
            self.state.deployment_busy = True
        try:
            await self._emit_event("restart", "Restart to default started")
            await self._cancel_monitor()
            for instance_id in list(self.state.instances.keys()):
                inst = self._get_instance(instance_id)
                if inst and inst.phase != InstancePhase.TERMINATED:
                    await self._safe_terminate(instance_id, production_guard=False)
            self.docker.remove_all_application_containers()
            self.state.instances.clear()
            self.state.active_instance_id = None
            self.state.previous_instance_id = None
            self.state.standby_instance_id = None
            self.state.next_color = "green"
            self.state.last_deployment_status = None
            self.state.snapshots.clear()
            self._version_counter = 1
            self._last_health_probe.clear()
            self.logs.clear()
            self.docker.ensure_image(app_build_context)
            await self._bootstrap_blue()
            if not self.state.active_instance_id:
                return {"ok": False, "error": self.state.last_deployment_status or "Failed to start Blue"}
            self.state.last_deployment_status = "Restarted to default — Blue v1 is live"
            await self._emit_event("restart", self.state.last_deployment_status)
            return {"ok": True, "source": DEFAULT_SOURCE}
        except Exception as exc:
            self.state.last_deployment_status = f"Restart failed: {exc}"
            await self._emit_event("restart", self.state.last_deployment_status, level="error")
            return {"ok": False, "error": str(exc)}
        finally:
            self.state.deployment_busy = False
            await self._emit_state()

    async def rollback(self) -> dict:
        async with self._lock:
            if self.state.rollback_busy or self.state.traffic_switching:
                return {"ok": False, "error": "Rollback unavailable during traffic operation"}
            previous_id = self.state.standby_instance_id or self.state.previous_instance_id
            if not previous_id:
                return {"ok": False, "error": "No previous version"}
            self.state.rollback_busy = True
        try:
            await self._emit_event("rollback", "Rollback started", stage="rollback")
            target = self._get_instance(previous_id)
            if target is None or target.phase == InstancePhase.TERMINATED:
                snap = self._find_snapshot_for_previous(previous_id)
                if not snap:
                    return {"ok": False, "error": "No snapshot for previous version"}
                self.docker.stop_and_remove(previous_id)
                environment = "blue" if "blue" in previous_id else "green"
                target = await self._provision_instance(
                    previous_id,
                    environment,
                    self._infer_version(previous_id),
                    snap,
                )
            healthy = await self._wait_healthy(target)
            if not healthy:
                await self._emit_event("rollback", "Rollback target unhealthy", level="error")
                return {"ok": False, "error": "Previous instance not healthy"}

            current = self._get_instance(self.state.active_instance_id)
            self.state.traffic_switching = True
            try:
                self.nginx.switch_upstream(target.container_host)
            finally:
                self.state.traffic_switching = False

            if current:
                current.traffic = False
                current.phase = InstancePhase.STANDBY
            target.traffic = True
            target.phase = InstancePhase.ACTIVE
            target.health = "healthy"
            self.state.standby_instance_id = current.instance_id if current else None
            self.state.previous_instance_id = current.instance_id if current else None
            self.state.active_instance_id = target.instance_id
            await self._cancel_monitor()
            if current and current.phase != InstancePhase.TERMINATED:
                asyncio.create_task(self._safe_terminate(current.instance_id, production_guard=False))
            await self._emit_event("rollback", "Rollback completed", stage="completed")
            await self._emit_state()
            return {"ok": True, "instance_id": target.instance_id}
        finally:
            self.state.rollback_busy = False

    async def terminate(self, instance_id: str) -> dict:
        instance = self._get_instance(instance_id)
        if not instance:
            return {"ok": False, "error": "Unknown instance"}
        if self.state.traffic_switching:
            return {"ok": False, "error": "Traffic switch in progress"}
        if self.state.rollback_busy:
            return {"ok": False, "error": "Rollback in progress"}
        if instance.traffic and instance.health == "healthy":
            others = [
                i
                for i in self.state.instances.values()
                if i.instance_id != instance_id and i.health == "healthy" and i.phase != InstancePhase.TERMINATED
            ]
            if not others:
                return {"ok": False, "error": "Cannot terminate the only healthy production instance"}
        await self._safe_terminate(instance_id, production_guard=True)
        if self.state.standby_instance_id == instance_id:
            self.state.standby_instance_id = None
        if self.state.previous_instance_id == instance_id:
            self.state.previous_instance_id = None
        await self._emit_state()
        return {"ok": True}

    async def record_request_log(self, payload: dict) -> None:
        instance_id = payload.get("instance_id")
        inst = self._get_instance(instance_id)
        if inst:
            inst.request_count += 1
            inst.docker_status = self.docker.container_status(instance_id)
        entry = {
            "timestamp": _now(),
            "instance_id": instance_id,
            "endpoint": payload.get("endpoint"),
            "method": payload.get("method"),
            "status": payload.get("status"),
            "response_time_ms": payload.get("response_time_ms"),
            "level": payload.get("level", "ok"),
            "type": payload.get("type", "request"),
        }
        self.logs.append(entry)
        if len(self.logs) > 500:
            self.logs = self.logs[-400:]
        await self.emit({"type": "log", "entry": entry})

    def get_public_state(self) -> dict:
        return {
            "instances": [self._instance_view(i) for i in self.state.instances.values() if i.phase != InstancePhase.TERMINATED],
            "active_instance_id": self.state.active_instance_id,
            "standby_instance_id": self.state.standby_instance_id,
            "deployment_busy": self.state.deployment_busy,
            "traffic_switching": self.state.traffic_switching,
            "rollback_available": bool(self.state.standby_instance_id or self.state.previous_instance_id),
            "monitor_remaining": self.state.monitor_remaining,
            "last_deployment_status": self.state.last_deployment_status,
            "logs": self.logs[-120:],
            "default_source": DEFAULT_SOURCE,
        }

    def _instance_view(self, record: InstanceRecord) -> dict:
        data = asdict(record)
        data["phase"] = record.phase.value
        data["docker_status"] = self.docker.container_status(record.instance_id)
        return data

    def _get_instance(self, instance_id: str | None) -> InstanceRecord | None:
        if not instance_id:
            return None
        return self.state.instances.get(instance_id)

    async def _provision_instance(
        self,
        instance_id: str,
        environment: str,
        version: str,
        snapshot_id: str,
    ) -> InstanceRecord:
        await self._emit_event("instance", f"Instance {instance_id} provisioning", instance_id=instance_id)
        snapshot_dir = DEPLOYMENTS_DIR / snapshot_id
        container_host = self.docker.create_instance_container(instance_id, environment, version, snapshot_dir)
        record = InstanceRecord(
            instance_id=instance_id,
            environment=environment,
            version=version,
            snapshot_id=snapshot_id,
            container_host=container_host,
            phase=InstancePhase.PROVISIONING,
            docker_status="running",
        )
        self.state.instances[instance_id] = record
        await self._emit_event("instance", f"Instance {instance_id} started", instance_id=instance_id)
        await self._emit_state()
        return record

    async def _wait_healthy(self, record: InstanceRecord) -> bool:
        url = f"http://{record.container_host}:8000/health-check"
        for attempt in range(1, HEALTH_MAX_ATTEMPTS + 1):
            await self._emit_event(
                "health",
                f"Health check attempt {attempt} for {record.instance_id}",
                instance_id=record.instance_id,
            )
            self._last_health_probe[record.instance_id] = time.monotonic()
            ok, status = await self._check_health(url)
            record.health = "healthy" if ok else "unhealthy"
            await self._emit_state()
            if ok:
                await self._emit_event(
                    "health",
                    f"Health check passed for {record.instance_id}",
                    instance_id=record.instance_id,
                )
                return True
            await self._emit_event(
                "health",
                f"Health check failed ({status}) for {record.instance_id}",
                instance_id=record.instance_id,
                level="warn",
            )
            await asyncio.sleep(HEALTH_INTERVAL)
        return False

    async def _check_health(self, url: str) -> tuple[bool, int]:
        try:
            async with httpx.AsyncClient(timeout=HEALTH_TIMEOUT) as client:
                response = await client.get(url)
                return response.status_code == 200, response.status_code
        except httpx.HTTPError:
            return False, 0

    async def _quick_health(self, record: InstanceRecord, *, force: bool = False) -> bool:
        now = time.monotonic()
        last = self._last_health_probe.get(record.instance_id, 0.0)
        if not force and now - last < HEALTH_INTERVAL:
            return record.health == "healthy"
        self._last_health_probe[record.instance_id] = now
        ok, _ = await self._check_health(f"http://{record.container_host}:8000/health-check")
        record.health = "healthy" if ok else "unhealthy"
        return ok

    async def _start_monitor(self, standby_id: str) -> None:
        await self._cancel_monitor()
        self.state.monitor_remaining = MONITOR_SECONDS

        async def _run() -> None:
            loop_start = time.monotonic()
            while True:
                elapsed = int(time.monotonic() - loop_start)
                remaining = MONITOR_SECONDS - elapsed
                if remaining <= 0:
                    break
                self.state.monitor_remaining = remaining
                await self._emit_state()
                standby = self._get_instance(standby_id)
                if standby and standby.traffic:
                    break
                active = self._get_instance(self.state.active_instance_id)
                if active and active.traffic:
                    if not await self._quick_health(active):
                        await self._emit_event("rollback", "Auto-rollback during monitor", level="warn")
                        await self.rollback()
                        return
                await asyncio.sleep(1)
            self.state.monitor_remaining = 0
            standby = self._get_instance(standby_id)
            if standby and standby.phase == InstancePhase.STANDBY:
                await self._emit_event("instance", f"Auto-terminating standby {standby_id}", instance_id=standby_id)
                await self._safe_terminate(standby_id, production_guard=False)
                self.state.standby_instance_id = None
            await self._emit_state()

        self.state.monitor_task = asyncio.create_task(_run())

    async def _cancel_monitor(self) -> None:
        if self.state.monitor_task and not self.state.monitor_task.done():
            self.state.monitor_task.cancel()
            try:
                await self.state.monitor_task
            except asyncio.CancelledError:
                pass
        self.state.monitor_task = None
        self.state.monitor_remaining = 0

    async def _safe_terminate(self, instance_id: str, production_guard: bool) -> None:
        inst = self._get_instance(instance_id)
        if not inst:
            return
        if production_guard and inst.traffic and inst.health == "healthy":
            return
        inst.phase = InstancePhase.TERMINATING
        await self._emit_event("instance", f"Terminating {instance_id}", instance_id=instance_id)
        await self._emit_state()
        self.docker.stop_and_remove(instance_id)
        inst.phase = InstancePhase.TERMINATED
        inst.docker_status = "terminated"
        await self._emit_event("instance", f"Terminated {instance_id}", instance_id=instance_id)
        await self._emit_state()

    def _find_snapshot_for_previous(self, instance_id: str) -> str | None:
        for inst in self.state.instances.values():
            if inst.instance_id == instance_id:
                return inst.snapshot_id
        return None

    def _infer_version(self, instance_id: str) -> str:
        inst = self._get_instance(instance_id)
        return inst.version if inst else "1.0"

    async def _emit_event(
        self,
        kind: str,
        message: str,
        instance_id: str | None = None,
        level: str = "info",
        stage: str | None = None,
    ) -> None:
        entry = {
            "timestamp": _now(),
            "type": "event",
            "kind": kind,
            "message": message,
            "instance_id": instance_id,
            "level": level if level != "info" else "ok",
            "stage": stage,
        }
        self.logs.append(entry)
        await self.emit({"type": "log", "entry": entry})
        if stage:
            await self.emit({"type": "deployment_stage", "stage": stage, "message": message, "level": level})

    async def _emit_state(self) -> None:
        await self.emit({"type": "state", "state": self.get_public_state()})