"""The custom dump strategy, and what happens when a dump or a load fails."""

import pytest
from conftest import Instance, dexec, sh

STACK = "custom"

COMPOSE = """
services:
  store:
    image: alpine:3
    command: sleep infinity
    init: true
    volumes:
      - state:/state
      - notes:/notes
volumes:
  state: {}
  notes: {}
"""

BACKUP = """
backup:
  volumes:
    notes: live
    state:
      strategy: custom
      service: store
      dump: [sh, -c, "test ! -e /tmp/fail-dump && cat /state/data"]
      restore: [sh, -c, "cat > /state/data && test ! -e /tmp/fail-restore"]
      ready: [test, -d, /state]
"""


@pytest.fixture(scope="module")
def stack(instance: Instance) -> Instance:
    instance.deploy(STACK, COMPOSE, BACKUP)
    dexec(STACK, "store", "sh", "-c", "echo original > /state/data && echo note > /notes/n")
    return instance


def state() -> str:
    return dexec(STACK, "store", "cat", "/state/data")


def test_custom_dump_round_trip(stack: Instance) -> None:
    run = stack.backup(STACK)
    assert {v["name"]: v["kind"] for v in run["volumes"]} == {"state": "dump", "notes": "files"}

    dexec(STACK, "store", "sh", "-c", "echo broken > /state/data && echo junk > /state/extra")
    stack.surek("backup", "restore", STACK, "--yes")

    assert state() == "original"
    # A dump is loaded into an empty volume, so nothing else survives in it
    assert dexec(STACK, "store", "ls", "/state") == "data"


def test_failed_dump_is_reported_and_never_restored_by_default(stack: Instance) -> None:
    good = stack.backup(STACK)
    dexec(STACK, "store", "touch", "/tmp/fail-dump")
    try:
        result = stack.surek("backup", "run", STACK, check=False)
    finally:
        dexec(STACK, "store", "rm", "/tmp/fail-dump")

    assert result.returncode == 1
    assert "state: dump failed" in result.stdout

    failed = stack.runs(STACK)[0]
    assert failed["status"] == "failed"
    # The volumes that could be captured still were
    assert [v["name"] for v in failed["volumes"]] == ["notes"]
    assert any(f"{STACK}: state: dump failed" in body for body in stack.sink.bodies("/fail"))

    status = stack.surek("status").stdout
    assert "failed" in status

    # "latest" means the latest backup that succeeded
    dexec(STACK, "store", "sh", "-c", "echo broken > /state/data")
    restore = stack.surek("backup", "restore", STACK, "--yes")
    assert good["run"].replace("T", " ")[:8] in restore.stdout.replace("-", "")
    assert state() == "original"


def test_failed_load_puts_the_previous_data_back(stack: Instance) -> None:
    stack.backup(STACK)
    dexec(STACK, "store", "sh", "-c", "echo current > /state/data && touch /tmp/fail-restore")
    try:
        result = stack.surek("backup", "restore", STACK, "--yes", check=False)
    finally:
        sh("docker", "start", f"{STACK}-store-1")
        dexec(STACK, "store", "rm", "/tmp/fail-restore")

    assert result.returncode != 0
    assert "Restore failed" in result.stdout
    assert state() == "current"
    assert not list(stack.volume_dir(STACK, "state").parent.glob(".*surek-previous"))
    stack.surek("start", STACK)
