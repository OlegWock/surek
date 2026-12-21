"""Scheduled runs, the system stack, and recovery on a machine that lost everything.

Named to run last: the recovery test wipes the instance.
"""

import shutil
import time

from conftest import Instance, dexec, remove_as_root, sh, wait_for

STACK = "recover"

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
BACKUP = "backup:\n  volumes:\n    data: live\n"


def test_system_stack_backup_and_restore(instance: Instance) -> None:
    run = instance.backup("system")
    assert [v["name"] for v in run["volumes"]] == ["caddy_data"]

    sh("docker", "exec", "surek-system-caddy-1", "touch", "/data/added-after-backup")
    instance.surek("backup", "restore", "system", "--yes")

    listing = sh("docker", "exec", "surek-system-caddy-1", "ls", "-A", "/data").stdout
    assert "added-after-backup" not in listing
    names = sh("docker", "ps", "--format", "{{.Names}}").stdout.split()
    assert "surek-system-caddy-1" in names
    assert "surek-system-backup-1" in names


def test_schedule_runs_backups_and_pings_heartbeat(instance: Instance) -> None:
    instance.deploy(STACK, COMPOSE, BACKUP)
    dexec(STACK, "app", "sh", "-c", "echo kept > /data/file")
    beats = len(instance.sink.paths("GET"))

    instance.write_config(schedule="* * * * *")
    instance.surek("start", "system")
    try:
        wait_for(
            "a scheduled backup",
            lambda: any(r["trigger"] == "scheduled" for r in instance.runs(STACK)),
            timeout=150,
        )
        wait_for("the heartbeat", lambda: len(instance.sink.paths("GET")) > beats, timeout=60)
    finally:
        instance.write_config()
        instance.surek("start", "system")
    # Let a run that was in flight when the scheduler was replaced release the repository
    time.sleep(3)


def test_recovery_on_a_machine_that_lost_everything(instance: Instance) -> None:
    assert any(r["status"] == "ok" for r in instance.runs(STACK))

    survivors = {"s3"}
    doomed = [n for n in sh("docker", "ps", "-a", "--format", "{{.Names}}").stdout.split() if n not in survivors]
    sh("docker", "rm", "-fv", *doomed)
    # The S3 server's own volume is in use and stays; that failure is expected
    sh("docker", "volume", "rm", "-f", *sh("docker", "volume", "ls", "-q").stdout.split(), check=False)
    remove_as_root(instance.path / "surek-data")
    for other in (instance.path / "stacks").iterdir():
        if other.name != STACK:
            shutil.rmtree(other)

    instance.surek("start", "system")
    instance.surek("deploy", STACK)
    assert dexec(STACK, "app", "ls", "/data") == ""

    assert instance.runs(STACK), "backups taken before the loss are still listed"
    instance.surek("backup", "restore", STACK, "--yes")
    assert dexec(STACK, "app", "cat", "/data/file") == "kept"
