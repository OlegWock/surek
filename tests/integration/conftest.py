"""Fixtures for the integration tests.

They drive the real `surek` CLI against a real Docker daemon and an S3 server, and
must run through `tests/integration/run.sh`, which provides a daemon nothing else
is using. Everything on that daemon is wiped at the start of a session.
"""

import json
import os
import subprocess
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import boto3
import pytest

WORK_DIR = Path("/work")
INSTANCE_DIR = WORK_DIR / "instance"
BUCKET = "backups"
S3_ACCESS_KEY = "surek"
S3_SECRET_KEY = "surek-secret-key"
# Contains `$` to prove secrets survive Compose's interpolation untouched
BACKUP_PASSWORD = "s3cret$pa$$word"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if os.environ.get("SUREK_INTEGRATION"):
        return
    skip = pytest.mark.skip(reason="integration tests run through tests/integration/run.sh")
    for item in items:
        item.add_marker(skip)


def sh(
    *args: str,
    cwd: Path | None = None,
    input: str | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a command, failing the test with its output if it exits non-zero."""
    result = subprocess.run(args, cwd=cwd, input=input, capture_output=True, text=True)
    if check and result.returncode != 0:
        raise AssertionError(
            f"{' '.join(args)} exited with {result.returncode}\n"
            f"--- stdout\n{result.stdout}\n--- stderr\n{result.stderr}"
        )
    return result


@dataclass
class Sink:
    """Records the HTTP requests the backup runner sends as notifications."""

    url: str
    requests: list[tuple[str, str, str]] = field(default_factory=list)

    def paths(self, method: str) -> list[str]:
        return [path for m, path, _ in self.requests if m == method]

    def bodies(self, path: str) -> list[str]:
        return [body for _, p, body in self.requests if p == path]


@dataclass
class Instance:
    """A Surek instance directory with its system stack running."""

    path: Path
    s3_endpoint: str
    sink: Sink

    def surek(
        self, *args: str, input: str | None = None, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        env_width = {"COLUMNS": "250"}
        result = subprocess.run(
            ["surek", *args],
            cwd=self.path,
            input=input,
            capture_output=True,
            text=True,
            env={**os.environ, **env_width},
        )
        if check and result.returncode != 0:
            raise AssertionError(
                f"surek {' '.join(args)} exited with {result.returncode}\n"
                f"--- stdout\n{result.stdout}\n--- stderr\n{result.stderr}"
            )
        return result

    def write_config(self, schedule: str = "0 2 * * *", extra_backup: str = "") -> None:
        (self.path / "surek.yml").write_text(
            f"""
root_domain: test.local
default_auth: admin:admin-password
system_services:
  portainer: false
  netdata: false
backup:
  password: '{BACKUP_PASSWORD}'
  s3_endpoint: {self.s3_endpoint}
  s3_bucket: {BUCKET}
  s3_access_key: {S3_ACCESS_KEY}
  s3_secret_key: {S3_SECRET_KEY}
  schedule: "{schedule}"
  notify:
    on_failure: {self.sink.url}/fail
    heartbeat: {self.sink.url}/beat
{extra_backup}
"""
        )

    def write_stack(self, name: str, compose: str, backup: str = "") -> None:
        stack_dir = self.path / "stacks" / name
        stack_dir.mkdir(parents=True, exist_ok=True)
        (stack_dir / "docker-compose.yml").write_text(compose)
        (stack_dir / "surek.stack.yml").write_text(
            f"name: {name}\nsource:\n  type: local\ncompose_file_path: ./docker-compose.yml\n{backup}"
        )

    def deploy(self, name: str, compose: str, backup: str = "") -> None:
        self.write_stack(name, compose, backup)
        self.surek("deploy", name)

    def runs(self, stack: str) -> list[dict]:
        return json.loads(self.surek("backup", "list", stack, "--json").stdout)

    def backup(self, stack: str) -> dict:
        """Back up a stack and return the run it produced."""
        # Run ids have one-second resolution
        time.sleep(1.1)
        self.surek("backup", "run", stack)
        return self.runs(stack)[0]

    def volume_dir(self, stack: str, volume: str) -> Path:
        return self.path / "surek-data" / "volumes" / stack / volume

    def s3(self):  # type: ignore[no-untyped-def]
        return boto3.client(
            "s3",
            endpoint_url=self.s3_endpoint,
            aws_access_key_id=S3_ACCESS_KEY,
            aws_secret_access_key=S3_SECRET_KEY,
        )


def container(stack: str, service: str) -> str:
    return f"{stack}-{service}-1"


def dexec(stack: str, service: str, *command: str, check: bool = True) -> str:
    """Run a command in a stack's service container and return its stdout."""
    return sh("docker", "exec", container(stack, service), *command, check=check).stdout.strip()


def wait_for(description: str, probe, timeout: float = 90) -> None:  # type: ignore[no-untyped-def]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if probe():
                return
        except Exception:
            pass
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {description}")


def _start_sink(host: str) -> Sink:
    sink = Sink(url="")

    class Handler(BaseHTTPRequestHandler):
        def _record(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode() if length else ""
            sink.requests.append((self.command, self.path, body))
            self.send_response(200)
            self.end_headers()

        do_GET = _record  # noqa: N815
        do_POST = _record  # noqa: N815

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("0.0.0.0", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    sink.url = f"http://{host}:{server.server_port}"
    return sink


def remove_as_root(*paths: Path) -> None:
    """Delete paths under the work directory that may hold files owned by containers."""
    if paths:
        sh(
            "docker", "run", "--rm", "-v", f"{WORK_DIR}:{WORK_DIR}", "alpine:3",
            "rm", "-rf", *(str(p) for p in paths),
        )  # fmt: skip


def _wipe_daemon() -> None:
    containers = sh("docker", "ps", "-aq").stdout.split()
    if containers:
        sh("docker", "rm", "-fv", *containers)
    volumes = sh("docker", "volume", "ls", "-q").stdout.split()
    if volumes:
        sh("docker", "volume", "rm", "-f", *volumes)
    sh("docker", "network", "rm", "surek", check=False)
    remove_as_root(*WORK_DIR.iterdir())


@pytest.fixture(scope="session")
def instance() -> Iterator[Instance]:
    _wipe_daemon()
    INSTANCE_DIR.mkdir(parents=True)

    sh("docker", "network", "create", "surek")
    sh(
        "docker", "run", "-d", "--name", "s3", "--network", "surek",
        "-e", f"RUSTFS_ACCESS_KEY={S3_ACCESS_KEY}",
        "-e", f"RUSTFS_SECRET_KEY={S3_SECRET_KEY}",
        "rustfs/rustfs:latest", "/data",
    )  # fmt: skip
    network = json.loads(sh("docker", "network", "inspect", "surek").stdout)[0]
    gateway = network["IPAM"]["Config"][0]["Gateway"]
    s3_ip = json.loads(sh("docker", "inspect", "s3").stdout)[0]["NetworkSettings"][
        "Networks"
    ]["surek"]["IPAddress"]

    inst = Instance(
        path=INSTANCE_DIR, s3_endpoint=f"http://{s3_ip}:9000", sink=_start_sink(gateway)
    )
    wait_for("the S3 server", lambda: inst.s3().list_buckets() is not None)
    inst.s3().create_bucket(Bucket=BUCKET)

    inst.write_config()
    (INSTANCE_DIR / "stacks").mkdir()
    inst.surek("start", "system")
    yield inst
