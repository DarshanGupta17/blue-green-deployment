import os
from pathlib import Path

import docker

NGINX_CONTAINER = os.environ.get("NGINX_CONTAINER", "bg-nginx")
UPSTREAM_HOST_PATH = Path(os.environ.get("NGINX_UPSTREAM_PATH", "/nginx/active-upstream.conf"))


class NginxManager:
    def __init__(self) -> None:
        self.client = docker.from_env()

    def get_active_target(self) -> str | None:
        if not UPSTREAM_HOST_PATH.exists():
            return None
        text = UPSTREAM_HOST_PATH.read_text(encoding="utf-8")
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("server ") and "down" not in line:
                return line.split()[1].rstrip(";")
        return None

    def switch_upstream(self, container_host: str, port: int = 8000) -> None:
        upstream = (
            "upstream application {\n"
            f"    server {container_host}:{port};\n"
            "}\n"
        )
        backup = UPSTREAM_HOST_PATH.with_suffix(".bak")
        previous = UPSTREAM_HOST_PATH.read_text(encoding="utf-8") if UPSTREAM_HOST_PATH.exists() else ""
        if previous:
            backup.write_text(previous, encoding="utf-8")
        temp = UPSTREAM_HOST_PATH.with_suffix(".tmp")
        temp.write_text(upstream, encoding="utf-8")
        temp.replace(UPSTREAM_HOST_PATH)
        container = self.client.containers.get(NGINX_CONTAINER)
        test = container.exec_run(["nginx", "-t"])
        if test.exit_code != 0:
            if previous:
                UPSTREAM_HOST_PATH.write_text(previous, encoding="utf-8")
            detail = test.output.decode(errors="replace")
            raise RuntimeError(detail)
        reload = container.exec_run(["nginx", "-s", "reload"])
        if reload.exit_code != 0:
            if previous and backup.exists():
                UPSTREAM_HOST_PATH.write_text(backup.read_text(encoding="utf-8"), encoding="utf-8")
                container.exec_run(["nginx", "-s", "reload"])
            raise RuntimeError(reload.output.decode(errors="replace"))