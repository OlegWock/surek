"""The postgres preset on images that keep their data somewhere other than the classic path."""

from conftest import Instance, dexec, wait_for

# PostgreSQL 18 images expect the volume one level up and keep the cluster in a
# version-named subdirectory of it.
COMPOSE = """
services:
  db:
    image: pgvector/pgvector:pg18
    environment:
      POSTGRES_USER: app
      POSTGRES_PASSWORD: app-secret
      POSTGRES_DB: appdb
    volumes:
      - pgdata:/var/lib/postgresql
volumes:
  pgdata: {}
"""


def test_postgres_18_with_extension(instance: Instance) -> None:
    stack = "pg18app"

    def sql(statement: str, check: bool = True) -> str:
        return dexec(
            stack, "db", "psql", "-U", "app", "-d", "appdb", "-h", "127.0.0.1", "-tA",
            "-c", statement, check=check,
        )  # fmt: skip

    def wait_for_database() -> None:
        wait_for(f"postgres in {stack}", lambda: sql("select 1", check=False) == "1", timeout=180)

    instance.deploy(stack, COMPOSE, "backup:\n  volumes:\n    pgdata: postgres\n")
    wait_for_database()
    sql("create extension vector")
    sql("create table notes (id int primary key, body text, embedding vector(3))")
    sql("insert into notes values (1, 'one', '[1,2,3]'), (2, 'two', '[4,5,6]')")
    sql("create index on notes using hnsw (embedding vector_l2_ops)")
    sql("create role reader login password 'reader-secret'")
    sql("grant select on notes to reader")

    run = instance.backup(stack)
    assert run["status"] == "ok"
    assert run["volumes"][0]["kind"] == "dump"

    sql("drop table notes")
    sql("drop role reader")

    instance.surek("backup", "restore", stack, "--yes")
    wait_for_database()

    assert sql("select count(*) from notes") == "2"
    assert sql("select body from notes order by embedding <-> '[4,5,7]' limit 1") == "two"
    assert sql("select count(*) from pg_indexes where tablename = 'notes'") == "2"
    assert sql("select rolcanlogin from pg_roles where rolname = 'reader'") == "t"
    assert sql("select extname from pg_extension where extname = 'vector'") == "vector"
