"""Backup and restore of a stack with a database, plain files and a cache."""

import json
import threading
import time

import pytest
from conftest import BACKUP_PASSWORD, Instance, container, dexec, sh, wait_for

STACK = "pgapp"

COMPOSE = """
services:
  db:
    image: postgres:16-alpine
    environment:
      POSTGRES_USER: app
      POSTGRES_PASSWORD: secret
      POSTGRES_DB: appdb
    volumes:
      - pgdata:/var/lib/postgresql/data
  app:
    image: alpine:3
    command: sleep infinity
    init: true
    volumes:
      - files:/files
      - cache:/cache
volumes:
  pgdata: {}
  files: {}
  cache: {}
"""

BACKUP = """
backup:
  volumes:
    pgdata: postgres
    files: live
    cache: skip
  hooks:
    before_backup:
      - service: app
        command: [sh, -c, "echo hook > /files/.before-backup"]
    after_backup:
      - service: app
        command: [sh, -c, "rm /files/.before-backup && touch /tmp/after-backup"]
    after_restore:
      - service: app
        command: [sh, -c, "touch /tmp/after-restore"]
"""


def psql(sql: str, check: bool = True) -> str:
    return dexec(STACK, "db", "psql", "-U", "app", "-d", "appdb", "-Atc", sql, check=check)


def wait_for_postgres() -> None:
    wait_for("postgres", lambda: psql("select 1", check=False) == "1")


def row_count() -> int:
    return int(psql("select count(*) from items"))


@pytest.fixture(scope="module")
def stack(instance: Instance) -> Instance:
    instance.deploy(STACK, COMPOSE, BACKUP)
    wait_for_postgres()
    psql("create table items (id int primary key, body text)")
    psql("insert into items select g, md5(g::text) from generate_series(1, 1000) g")
    dexec(STACK, "app", "sh", "-c", "mkdir /files/sub && echo one > /files/sub/a.txt")
    dexec(STACK, "app", "sh", "-c", "echo secret > /files/owned && chown 1234:4321 /files/owned && chmod 600 /files/owned")
    dexec(STACK, "app", "sh", "-c", "echo cached > /cache/blob")
    return instance


def test_runner_received_secrets_unmodified(stack: Instance) -> None:
    env = sh("docker", "exec", "surek-system-backup-1", "printenv", "RESTIC_PASSWORD").stdout
    assert env.strip() == BACKUP_PASSWORD


def test_every_named_volume_lives_under_surek_data(stack: Instance) -> None:
    for volume in ("pgdata", "files", "cache"):
        assert stack.volume_dir(STACK, volume).is_dir()
        options = json.loads(sh("docker", "volume", "inspect", f"{STACK}_{volume}").stdout)[0][
            "Options"
        ]
        assert options["device"] == str(stack.volume_dir(STACK, volume))


def test_plan_describes_each_volume(stack: Instance) -> None:
    output = stack.surek("backup", "plan", STACK).stdout
    assert "postgres dump from db" in output
    assert "files copied while services run" in output
    assert "not backed up" in output


def test_backup_then_restore_in_place(stack: Instance) -> None:
    run = stack.backup(STACK)

    assert run["status"] == "ok"
    volumes = {v["name"]: v for v in run["volumes"]}
    assert set(volumes) == {"pgdata", "files"}
    assert volumes["pgdata"]["kind"] == "dump"
    assert volumes["files"]["kind"] == "files"
    assert dexec(STACK, "app", "ls", "/tmp/after-backup") == "/tmp/after-backup"
    assert "/beat" in stack.sink.paths("GET")

    psql("delete from items where id > 10")
    psql("create table intruder (id int)")
    dexec(STACK, "app", "sh", "-c", "rm /files/sub/a.txt && echo new > /files/added && echo changed > /files/owned")
    dexec(STACK, "app", "sh", "-c", "echo newer > /cache/blob")

    stack.surek("backup", "restore", STACK, "--yes")
    wait_for_postgres()

    assert row_count() == 1000
    assert psql("select body from items where id = 7") == "8f14e45fceea167a5a36dedd4bea2543"
    assert psql("select to_regclass('intruder') is null") == "t"
    assert dexec(STACK, "app", "cat", "/files/sub/a.txt") == "one"
    assert dexec(STACK, "app", "stat", "-c", "%u:%g %a", "/files/owned") == "1234:4321 600"
    assert dexec(STACK, "app", "cat", "/files/owned") == "secret"
    assert dexec(STACK, "app", "ls", "/files/added", check=False) == ""
    # The hook's file was in the volume while it was copied, so it comes back too
    assert dexec(STACK, "app", "cat", "/files/.before-backup") == "hook"
    assert dexec(STACK, "app", "ls", "/tmp/after-restore") == "/tmp/after-restore"
    # Volumes that are not backed up are not touched by a restore
    assert dexec(STACK, "app", "cat", "/cache/blob") == "newer"


def test_restore_a_chosen_backup_and_a_single_volume(stack: Instance) -> None:
    first = stack.backup(STACK)
    psql("insert into items select g, 'later' from generate_series(1001, 1500) g")
    dexec(STACK, "app", "sh", "-c", "echo two > /files/sub/a.txt")
    second = stack.backup(STACK)
    assert second["run"] != first["run"]

    stack.surek("backup", "restore", STACK, "--at", first["run"], "--yes")
    wait_for_postgres()
    assert row_count() == 1000
    assert dexec(STACK, "app", "cat", "/files/sub/a.txt") == "one"

    stack.surek("backup", "restore", STACK, "--volume", "files", "--yes")
    wait_for_postgres()
    assert dexec(STACK, "app", "cat", "/files/sub/a.txt") == "two"
    assert row_count() == 1000

    today = time.strftime("%Y-%m-%d")
    stack.surek("backup", "restore", STACK, "--at", today, "--volume", "pgdata", "--yes")
    wait_for_postgres()
    assert row_count() == 1500


def test_stopped_stack_is_backed_up_as_files(stack: Instance) -> None:
    stack.surek("stop", STACK)
    run = stack.backup(STACK)
    stack.surek("start", STACK)
    wait_for_postgres()

    volumes = {v["name"]: v for v in run["volumes"]}
    assert run["status"] == "ok"
    assert volumes["pgdata"]["kind"] == "files"

    before = row_count()
    psql("delete from items")
    stack.surek("backup", "restore", STACK, "--at", run["run"], "--yes")
    wait_for_postgres()
    assert row_count() == before


def test_export_writes_files_and_dumps(stack: Instance) -> None:
    run = stack.backup(STACK)
    target = stack.path.parent / "exported"
    stack.surek("backup", "export", STACK, "--at", run["run"], "--to", str(target))

    # Readable by the user who exported, without sudo
    assert (target / "volumes" / "files" / "sub" / "a.txt").read_text() == "two\n"
    assert "name: pgapp" in (target / "definition" / "surek.stack.yml").read_text()
    assert (target / "definition" / "docker-compose.yml").exists()
    assert "CREATE TABLE public.items" in (target / "dumps" / "pgdata.dump").read_text()


def test_status_shows_last_backup(stack: Instance) -> None:
    status = json.loads(stack.surek("status", "--json").stdout)
    entry = next(s for s in status if s["name"] == STACK)
    assert entry["last_backup"]["status"] == "ok"


def test_repository_check_passes(stack: Instance) -> None:
    assert "Repository is intact" in stack.surek("backup", "check").stdout


def test_containers_keep_running_through_a_live_backup(stack: Instance) -> None:
    started = sh("docker", "inspect", "-f", "{{.State.StartedAt}}", container(STACK, "app")).stdout
    stack.backup(STACK)
    assert sh("docker", "inspect", "-f", "{{.State.StartedAt}}", container(STACK, "app")).stdout == started


def test_listing_backups_does_not_disturb_a_running_backup(stack: Instance) -> None:
    stop = threading.Event()
    listings: list[int] = []

    def keep_listing() -> None:
        while not stop.is_set():
            listings.append(stack.surek("backup", "list", STACK, check=False).returncode)

    thread = threading.Thread(target=keep_listing)
    thread.start()
    try:
        # Enough runs that each one also has to remove an expired backup
        results = []
        for _ in range(3):
            time.sleep(1.1)
            results.append(stack.surek("backup", "run", STACK, check=False))
    finally:
        stop.set()
        thread.join()

    assert [r.returncode for r in results] == [0, 0, 0], results[-1].stdout
    assert listings and set(listings) == {0}
