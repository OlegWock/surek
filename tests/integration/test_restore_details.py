"""Properties of an in-place restore that are easy to get wrong."""

from conftest import Instance, dexec

STACK = "details"

COMPOSE = """
services:
  app:
    image: alpine:3
    init: true
    command: sleep infinity
    volumes:
      - empty:/empty
      - owned:/owned
volumes:
  empty: {}
  owned: {}
"""
BACKUP = "backup:\n  volumes:\n    empty: live\n    owned: live\n"


def test_restore_empties_a_volume_and_resets_its_own_ownership(instance: Instance) -> None:
    instance.deploy(STACK, COMPOSE, BACKUP)
    dexec(STACK, "app", "sh", "-c", "chown 4000:4001 /owned && chmod 750 /owned && echo x > /owned/f")
    instance.backup(STACK)

    dexec(STACK, "app", "sh", "-c", "echo late > /empty/late && mkdir /empty/dir")
    dexec(STACK, "app", "sh", "-c", "chown 0:0 /owned && chmod 777 /owned")
    instance.surek("backup", "restore", STACK, "--yes")

    assert dexec(STACK, "app", "ls", "-A", "/empty") == ""
    assert dexec(STACK, "app", "stat", "-c", "%u:%g %a", "/owned") == "4000:4001 750"
    assert dexec(STACK, "app", "cat", "/owned/f") == "x"
