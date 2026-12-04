import os
import tarfile
import io
from pathlib import Path

import docker
from docker.errors import DockerException, NotFound

NETWORK_NAME = os.environ.get("DOCKER_NETWORK", "bg-visualizer-net")
APP_IMAGE = os.environ.get("APP_INSTANCE_IMAGE", "bg-app-instance:latest")
DEPLOYMENTS_DIR = Path(os.environ.get("DEPLOYMENTS_DIR", "/app/deployments"))


class DockerManager:
    def __init__(self) -> None:
        self.client = docker.from_env()

    def ensure_network(self) -> None:
        try:
            self.client.networks.get(NETWORK_NAME)
        except NotFound:
            self.client.networks.create(NETWORK_NAME, driver="bridge")

    def ensure_image(self, build_context: str) -> None:
        try:
            self.client.images.get(APP_IMAGE)
        except NotFound:
            self.client.images.build(path=build_context, tag=APP_IMAGE, rm=True)

    def create_instance_container(
        self,
        instance_id: str,
        environment: str,
        version: str,
        snapshot_dir: Path,
    ) -> str:
        main_py = snapshot_dir / "main.py"
        if not main_py.exists():
            raise FileNotFoundError(f"Missing snapshot: {main_py}")

        container_name = f"bg-{instance_id}"
        self.stop_and_remove(instance_id)
        payload = _tar_instance_snapshot(snapshot_dir)
        container = self.client.containers.create(
            image=APP_IMAGE,
            name=container_name,
            hostname=container_name,
            environment={
                "INSTANCE_ID": instance_id,
                "ENVIRONMENT": environment,
                "VERSION": version,
                "CONTROLLER_URL": os.environ.get("CONTROLLER_URL", "http://controller:8080"),
            },
            network_mode=NETWORK_NAME,
            mem_limit="256m",
            nano_cpus=int(0.5 * 1e9),
            privileged=False,
            read_only=False,
            security_opt=["no-new-privileges:true"],
            labels={"bg.role": "application", "bg.instance_id": instance_id},
        )
        try:
            container.put_archive("/app", payload)
            container.start()
        except Exception:
            container.remove(force=True)
            raise
        return container_name

    def stop_and_remove(self, instance_id: str) -> None:
        container_name = f"bg-{instance_id}"
        try:
            container = self.client.containers.get(container_name)
        except NotFound:
            return
        container.stop(timeout=10)
        container.remove(force=True)

    def container_status(self, instance_id: str) -> str:
        container_name = f"bg-{instance_id}"
        try:
            container = self.client.containers.get(container_name)
        except NotFound:
            return "terminated"
        container.reload()
        return container.status

    def get_container(self, instance_id: str):
        return self.client.containers.get(f"bg-{instance_id}")

    def remove_all_application_containers(self) -> None:
        containers = self.client.containers.list(all=True, filters={"label": "bg.role=application"})
        for container in containers:
            try:
                container.stop(timeout=10)
            except DockerException:
                pass
            try:
                container.remove(force=True)
            except DockerException:
                pass


def _tar_instance_snapshot(snapshot_dir: Path) -> bytes:
    stream = io.BytesIO()
    main_py = snapshot_dir / "main.py"
    with tarfile.open(fileobj=stream, mode="w") as tar:
        tar.add(main_py, arcname="instance/main.py")
    stream.seek(0)
    return stream.read()