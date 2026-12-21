"""Upgrading an instance that was set up with Surek 2.

Runs after everything else because it replaces the system stack with the old one.
"""

import json
import subprocess

from conftest import (
    BACKUP_PASSWORD,
    BUCKET,
    S3_ACCESS_KEY,
    S3_SECRET_KEY,
    Instance,
    dexec,
    remove_as_root,
    sh,
)

STACK = "upgraded"

COMPOSE = """
services:
  app:
    image: alpine:3
    init: true
    command: sleep infinity
    volumes:
      - data:/data
      - scratch:/scratch
volumes:
  data: {}
  scratch: {}
"""


def surek2(instance: Instance, *args: str) -> None:
    result = subprocess.run(
        ["uv", "tool", "run", "--quiet", "--from", "surek==2.1.0", "surek", *args],
        cwd=instance.path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def is_docker_managed(volume: str) -> bool:
    options = json.loads(sh("docker", "volume", "inspect", volume).stdout)[0]["Options"] or {}
    return "device" not in options


def test_instance_set_up_with_surek_2_is_taken_over(instance: Instance) -> None:
    doomed = [n for n in sh("docker", "ps", "-a", "--format", "{{.Names}}").stdout.split() if n != "s3"]
    sh("docker", "rm", "-fv", *doomed)
    sh("docker", "volume", "rm", "-f", *sh("docker", "volume", "ls", "-q").stdout.split(), check=False)
    remove_as_root(instance.path / "surek-data", instance.path / "stacks")

    # --- the instance as Surek 2 left it
    (instance.path / "surek.yml").write_text(
        f"""
root_domain: test.local
default_auth: admin:admin-password
system_services:
  portainer: false
  netdata: false
backup:
  password: '{BACKUP_PASSWORD}'
  s3_endpoint: {instance.s3_endpoint}
  s3_bucket: {BUCKET}
  s3_access_key: {S3_ACCESS_KEY}
  s3_secret_key: {S3_SECRET_KEY}
"""
    )
    old_backup_section = "backup:\n  exclude_volumes:\n    - scratch\n"
    instance.write_stack(STACK, COMPOSE, old_backup_section)
    surek2(instance, "start", "system")
    surek2(instance, "deploy", STACK)
    dexec(STACK, "app", "sh", "-c", "echo kept > /data/file && echo also-kept > /scratch/file")
    assert is_docker_managed(f"{STACK}_scratch")
    assert not is_docker_managed(f"{STACK}_data")

    # --- the same directory, now with the current version
    stale = instance.surek("backup", "list", check=False)
    assert stale.returncode != 0
    assert "surek start system" in stale.stdout

    refused = instance.surek("deploy", STACK, check=False)
    assert refused.returncode != 0
    assert "data" in refused.stdout
    # A refused deploy leaves the running stack alone
    assert dexec(STACK, "app", "cat", "/data/file") == "kept"

    instance.write_config()
    instance.write_stack(STACK, COMPOSE, "backup:\n  volumes:\n    data: live\n    scratch: skip\n")
    instance.surek("start", "system")
    instance.surek("deploy", STACK)

    assert not is_docker_managed(f"{STACK}_scratch")
    assert dexec(STACK, "app", "cat", "/data/file") == "kept"
    assert dexec(STACK, "app", "cat", "/scratch/file") == "also-kept"

    run = instance.backup(STACK)
    assert run["status"] == "ok"
    assert [v["name"] for v in run["volumes"]] == ["data"]
