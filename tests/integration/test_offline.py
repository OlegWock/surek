"""The offline strategy: services using the volume are stopped while it is copied."""

from conftest import Instance, container, dexec, sh

STACK = "offline"

COMPOSE = """
services:
  writer:
    image: alpine:3
    init: true
    command: sh -c 'while true; do date +%s%N >> /data/log; sleep 0.2; done'
    volumes:
      - data:/data
  reader:
    image: alpine:3
    init: true
    command: sleep infinity
    volumes:
      - data:/data:ro
  bystander:
    image: alpine:3
    init: true
    command: sleep infinity
volumes:
  data: {}
"""


def started_at(service: str) -> str:
    return sh("docker", "inspect", "-f", "{{.State.StartedAt}}", container(STACK, service)).stdout


def running(service: str) -> bool:
    return sh("docker", "inspect", "-f", "{{.State.Running}}", container(STACK, service)).stdout.strip() == "true"


def test_only_services_using_the_volume_are_restarted(instance: Instance) -> None:
    instance.deploy(STACK, COMPOSE, "backup:\n  volumes:\n    data: offline\n")
    before = {s: started_at(s) for s in ("writer", "reader", "bystander")}

    output = instance.surek("backup", "run", STACK).stdout
    assert "stopping writer" in output
    assert "starting writer" in output

    assert all(running(s) for s in before)
    assert started_at("writer") != before["writer"]
    assert started_at("reader") != before["reader"]
    assert started_at("bystander") == before["bystander"]

    lines_at_backup = int(instance.runs(STACK)[0]["volumes"][0]["bytes_total"]) // 20
    assert lines_at_backup > 0

    dexec(STACK, "reader", "true")
    sh("docker", "exec", container(STACK, "writer"), "sh", "-c", ": > /data/log")
    instance.surek("backup", "restore", STACK, "--yes")
    restored = int(dexec(STACK, "reader", "sh", "-c", "wc -l < /data/log"))
    assert restored >= lines_at_backup
