"""Finding and controlling a stack's containers from inside the backup runner."""

import subprocess
import time
from typing import Any

import docker

_client: Any = None


def client() -> Any:
    """Docker client, connected through the mounted socket."""
    global _client
    if _client is None:
        _client = docker.from_env()
    return _client


def stack_containers(stack: str, service: str | None = None) -> list[Any]:
    """Containers of a stack, optionally of one service, including stopped ones."""
    labels = [f"com.docker.compose.project={stack}"]
    if service is not None:
        labels.append(f"com.docker.compose.service={service}")
    containers: list[Any] = client().containers.list(all=True, filters={"label": labels})
    return containers


def service_container(stack: str, service: str) -> Any | None:
    """The container of a service, preferring a running one."""
    containers = stack_containers(stack, service)
    for container in containers:
        if container.status == "running":
            return container
    return containers[0] if containers else None


def is_running(container: Any) -> bool:
    """Whether a container is running right now."""
    container.reload()
    return bool(container.status == "running")


def exec_command(container: Any, command: list[str], user: str | None = None) -> list[str]:
    """Build the `docker exec` command line that runs `command` in a container."""
    args = ["docker", "exec", "-i"]
    if user:
        args += ["-u", user]
    return [*args, container.id, *command]


def run_in_container(
    container: Any, command: list[str], user: str | None = None, timeout: int | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a command in a container and capture its output."""
    return subprocess.run(
        exec_command(container, command, user),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def wait_until(container: Any, ready: list[str] | None, timeout: int) -> bool:
    """Wait for a freshly started container to accept work.

    Uses the given command if there is one, otherwise the container's own
    healthcheck, otherwise a short fixed pause.
    """
    deadline = time.monotonic() + timeout
    has_healthcheck = bool(container.attrs.get("Config", {}).get("Healthcheck"))

    if ready is None and not has_healthcheck:
        time.sleep(5)
        return is_running(container)

    while time.monotonic() < deadline:
        if not is_running(container):
            return False
        if ready is not None:
            if run_in_container(container, ready, timeout=30).returncode == 0:
                return True
        else:
            health = container.attrs.get("State", {}).get("Health", {}).get("Status")
            if health == "healthy":
                return True
        time.sleep(1)
    return False
