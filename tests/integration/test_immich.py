"""The postgres preset against a real Immich database.

Immich's schema is a demanding one to dump and reload: custom extensions (vector
search, earthdistance), functions, generated columns and indexes built on them.
The test pulls several gigabytes of images, so it only runs when asked for:

    SUREK_IT_IMMICH=1 tests/integration/run.sh test_immich.py
"""

import json
import os
import time

import httpx
import pytest
from conftest import Instance, container, dexec, sh, wait_for

pytestmark = pytest.mark.skipif(
    not os.environ.get("SUREK_IT_IMMICH"), reason="set SUREK_IT_IMMICH=1 to run"
)

STACK = "immich"

COMPOSE = """
services:
  immich-server:
    image: ghcr.io/immich-app/immich-server:v3.4.2
    # Exits if the database is not accepting connections yet
    restart: always
    environment:
      DB_HOSTNAME: database
      DB_USERNAME: postgres
      DB_PASSWORD: postgres
      DB_DATABASE_NAME: immich
      REDIS_HOSTNAME: redis
      IMMICH_MACHINE_LEARNING_ENABLED: "false"
    volumes:
      - library:/data
    depends_on:
      - redis
      - database
  redis:
    image: valkey/valkey:9
  database:
    image: ghcr.io/immich-app/postgres:14-vectorchord0.4.3-pgvectors0.2.0
    environment:
      POSTGRES_PASSWORD: postgres
      POSTGRES_USER: postgres
      POSTGRES_DB: immich
      POSTGRES_INITDB_ARGS: '--data-checksums'
    volumes:
      - pgdata:/var/lib/postgresql/data
    shm_size: 128mb
volumes:
  library: {}
  pgdata: {}
"""

BACKUP = """
backup:
  volumes:
    library: live
    pgdata: postgres
"""

ADMIN = {"email": "admin@example.com", "password": "correct-horse-battery", "name": "Admin"}

FINGERPRINT = """
select json_build_object(
  'tables', (select count(*) from information_schema.tables where table_schema = 'public'),
  'columns', (select count(*) from information_schema.columns where table_schema = 'public'),
  'indexes', (select json_agg(indexname order by indexname) from pg_indexes where schemaname = 'public'),
  'invalid_indexes', (select count(*) from pg_index where not indisvalid),
  'constraints', (select count(*) from information_schema.table_constraints where table_schema = 'public'),
  'functions', (select count(*) from pg_proc p join pg_namespace n on n.oid = p.pronamespace where n.nspname = 'public'),
  'triggers', (select count(*) from pg_trigger where not tgisinternal),
  'extensions', (select json_agg(extname || ' ' || extversion order by extname) from pg_extension),
  'migrations', (select count(*) from kysely_migrations),
  'users', (select count(*) from "user"),
  'places', (select count(*) from geodata_places)
)
"""


def psql(sql: str, check: bool = True) -> str:
    return dexec(STACK, "database", "psql", "-U", "postgres", "-d", "immich", "-Atc", sql, check=check)


def api() -> str:
    inspect = json.loads(sh("docker", "inspect", container(STACK, "immich-server")).stdout)[0]
    address = inspect["NetworkSettings"]["Networks"]["surek"]["IPAddress"]
    return f"http://{address}:2283/api"


def wait_for_immich() -> None:
    wait_for(
        "Immich to answer",
        lambda: httpx.get(f"{api()}/server/ping", timeout=5).json() == {"res": "pong"},
        timeout=600,
    )


def settled_fingerprint() -> dict[str, object]:
    """Fingerprint of the schema once Immich has stopped changing it.

    On first start Immich imports its place-name data in the background and builds
    the table's indexes at the end, so the schema keeps moving for a while.
    """
    samples: list[str] = []

    def stable() -> bool:
        time.sleep(5)
        samples.append(psql(FINGERPRINT))
        return len(samples) >= 6 and len(set(samples[-6:])) == 1

    wait_for("Immich to finish changing its schema", stable, timeout=900)
    fingerprint: dict[str, object] = json.loads(samples[-1])
    return fingerprint


def test_immich_database_survives_dump_and_reload(instance: Instance) -> None:
    instance.deploy(STACK, COMPOSE, BACKUP)
    wait_for_immich()
    assert httpx.post(f"{api()}/auth/admin-sign-up", json=ADMIN, timeout=30).status_code == 201
    wait_for(
        "the place-name import",
        lambda: psql("select to_regclass('geodata_places_pkey') is not null") == "t",
        timeout=900,
    )
    before = settled_fingerprint()
    assert before["users"] == 1 and before["tables"] > 20

    run = instance.backup(STACK)
    assert run["status"] == "ok"

    psql('delete from "user"')
    restore = instance.surek("backup", "restore", STACK, "--yes")
    print(restore.stdout)
    wait_for_immich()

    after = settled_fingerprint()
    assert after == before
    login = httpx.post(
        f"{api()}/auth/login",
        json={"email": ADMIN["email"], "password": ADMIN["password"]},
        timeout=30,
    )
    assert login.status_code == 201
