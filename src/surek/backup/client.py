"""Talking to the backup runner from the Surek CLI."""

import json
import subprocess
from pathlib import Path
from typing import Any

from surek import __version__
from surek.core.compose import RUNNER_VERSION_LABEL
from surek.core.docker import get_docker_client
from surek.core.stacks import SYSTEM_STACK_NAME
from surek.exceptions import BackupError

RUNNER_SERVICE = "backup"
RUNNER_COMMAND = ["python", "-m", "surek.backup.runner"]

# Exit code the runner uses when another backup operation holds the lock
EXIT_BUSY = 2


def find_runner() -> str:
    """Return the id of the running backup container.

    Raises:
        BackupError: If the backup container is not running.
    """
    containers = get_docker_client().containers.list(
        filters={
            "label": [
                f"com.docker.compose.project={SYSTEM_STACK_NAME}",
                f"com.docker.compose.service={RUNNER_SERVICE}",
            ]
        }
    )
    if not containers:
        raise BackupError(
            "The backup service is not running. Start the system stack with "
            "`surek start system`."
        )
    container = containers[0]
    if container.labels.get(RUNNER_VERSION_LABEL) != __version__:
        raise BackupError(
            "The backup service was started by a different version of Surek. "
            "Run `surek start system` to update it."
        )
    return str(container.id)


def run_in_runner(args: list[str]) -> int:
    """Run a runner command with its output streamed to the terminal.

    Returns:
        The runner's exit code.
    """
    result = subprocess.run(["docker", "exec", find_runner(), *RUNNER_COMMAND, *args])
    return result.returncode


def query_runner(args: list[str]) -> Any:
    """Run a runner command that answers with JSON and return the parsed answer.

    Raises:
        BackupError: If the command fails.
    """
    result = subprocess.run(
        ["docker", "exec", find_runner(), *RUNNER_COMMAND, *args],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        message = (result.stderr or result.stdout).strip().removeprefix("Error: ")
        raise BackupError(message or f"backup runner exited with code {result.returncode}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as e:
        raise BackupError(f"unexpected answer from the backup runner: {e}") from e


def list_runs(stack: str | None = None) -> list[dict[str, Any]]:
    """List backups, newest first, optionally of one stack."""
    args = ["list"]
    if stack:
        args += ["--stack", stack]
    runs: list[dict[str, Any]] = query_runner(args)
    return runs


def show_run(stack: str, at: str) -> dict[str, Any]:
    """Resolve "latest", a backup id or a date to one backup of a stack."""
    run: dict[str, Any] = query_runner(["show", "--stack", stack, "--at", at])
    return run


def read_state(data_dir: Path) -> dict[str, Any]:
    """Read the runner's record of the last run per stack; empty if there is none."""
    try:
        state: dict[str, Any] = json.loads((data_dir / "backup" / "state.json").read_text())
        return state
    except (OSError, json.JSONDecodeError):
        return {}
