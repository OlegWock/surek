"""Dump and reload through the MySQL and MariaDB presets."""

import pytest
from conftest import Instance, dexec, wait_for

COMPOSE = """
services:
  db:
    image: {image}
    environment:
      {prefix}_ROOT_PASSWORD: root-secret
      {prefix}_DATABASE: appdb
      {prefix}_USER: app
      {prefix}_PASSWORD: app-secret
    volumes:
      - dbdata:/var/lib/mysql
volumes:
  dbdata: {{}}
"""

CASES = [
    ("mysqlapp", "mysql:8", "MYSQL", "mysql", "mysql"),
    ("mariaapp", "mariadb:11", "MARIADB", "mariadb", "mariadb"),
]


@pytest.mark.parametrize(("stack", "image", "prefix", "strategy", "client"), CASES)
def test_dump_and_reload(
    instance: Instance, stack: str, image: str, prefix: str, strategy: str, client: str
) -> None:
    def sql(statement: str, user: str = "root", password: str = "root-secret", check: bool = True) -> str:
        return dexec(
            stack, "db", client, f"-u{user}", f"-p{password}", "-h127.0.0.1", "-N", "-B",
            "-e", statement, "appdb", check=check,
        )  # fmt: skip

    def wait_for_database() -> None:
        wait_for(f"{strategy} in {stack}", lambda: sql("select 1", check=False) == "1", timeout=180)

    instance.deploy(
        stack,
        COMPOSE.format(image=image, prefix=prefix),
        f"backup:\n  volumes:\n    dbdata: {strategy}\n",
    )
    wait_for_database()
    sql("create table items (id int primary key, body varchar(64))")
    sql("insert into items values (1, 'one'), (2, 'two'), (3, 'three')")
    sql("create user 'extra'@'%' identified by 'extra-secret'")
    sql("grant select on appdb.* to 'extra'@'%'")

    run = instance.backup(stack)
    assert run["status"] == "ok"
    assert run["volumes"][0]["kind"] == "dump"

    sql("drop table items")
    sql("drop user 'extra'@'%'")

    instance.surek("backup", "restore", stack, "--yes")
    wait_for_database()

    assert sql("select count(*) from items") == "3"
    # Accounts and grants live in the system database and come back with the dump
    assert sql("select body from items where id = 2", user="extra", password="extra-secret") == "two"
    assert sql("select count(*) from items", user="app", password="app-secret") == "3"
