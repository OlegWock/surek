"""Volumes that Docker manages are moved under surek-data when a stack is deployed."""

import json

from conftest import WORK_DIR, Instance, dexec, sh

STACK = "adopted"

COMPOSE = """
services:
  app:
    image: alpine:3
    init: true
    command: sleep infinity
    volumes:
      - data:/data
volumes:
  data: {}
"""


def test_docker_managed_volume_is_adopted_with_its_data(instance: Instance) -> None:
    # Bring the stack up the way an earlier version did for a volume excluded from
    # backups: with the volume left in Docker's own storage.
    plain = WORK_DIR / "plain" / STACK
    plain.mkdir(parents=True)
    (plain / "docker-compose.yml").write_text(COMPOSE)
    sh("docker", "compose", "up", "-d", cwd=plain)
    dexec(STACK, "app", "sh", "-c", "echo precious > /data/file && chown 1500:1500 /data/file")
    assert "device" not in (
        json.loads(sh("docker", "volume", "inspect", f"{STACK}_data").stdout)[0]["Options"] or {}
    )

    instance.deploy(STACK, COMPOSE, "backup:\n  volumes:\n    data: live\n")

    volume = json.loads(sh("docker", "volume", "inspect", f"{STACK}_data").stdout)[0]
    assert volume["Options"]["device"] == str(instance.volume_dir(STACK, "data"))
    assert dexec(STACK, "app", "cat", "/data/file") == "precious"
    assert dexec(STACK, "app", "stat", "-c", "%u:%g", "/data/file") == "1500:1500"

    # Deploying again finds nothing left to move
    output = instance.surek("deploy", STACK).stdout
    assert "Docker-managed" not in output
    assert dexec(STACK, "app", "cat", "/data/file") == "precious"
