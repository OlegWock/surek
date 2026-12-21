"""Backup settings are checked before a stack is deployed."""

from conftest import Instance, sh

COMPOSE = """
services:
  db:
    image: postgres:16-alpine
    environment:
      POSTGRES_PASSWORD: secret
    volumes:
      - pgdata:/var/lib/postgresql/data
      - ./conf:/conf
volumes:
  pgdata: {}
"""


def test_deploy_refuses_a_volume_without_a_strategy(instance: Instance) -> None:
    instance.write_stack("unassigned", COMPOSE)

    result = instance.surek("deploy", "unassigned", check=False)

    assert result.returncode != 0
    assert "pgdata" in result.stdout
    assert "postgres" in result.stdout
    assert sh("docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=unassigned").stdout == ""

    validate = instance.surek("validate", "stacks/unassigned/surek.stack.yml", check=False)
    assert validate.returncode != 0
    plan = instance.surek("backup", "plan", "unassigned", check=False)
    assert plan.returncode != 0
    assert "pgdata" in plan.stdout


def test_plan_says_when_a_config_change_is_not_deployed(instance: Instance) -> None:
    compose = COMPOSE.replace("      - ./conf:/conf\n", "")
    instance.write_stack("pending", compose, "backup:\n  volumes:\n    pgdata: postgres\n")
    assert "Not deployed yet" in instance.surek("backup", "plan", "pending").stdout

    instance.surek("deploy", "pending")
    plan = instance.surek("backup", "plan", "pending").stdout
    assert "Not deployed" not in plan and "Differs" not in plan

    instance.write_stack("pending", compose, "backup:\n  volumes:\n    pgdata: offline\n")
    assert "Differs from what is deployed" in instance.surek("backup", "plan", "pending").stdout


def test_backups_can_be_turned_off_for_a_stack(instance: Instance) -> None:
    instance.deploy("optedout", COMPOSE, "backup: false\n")

    assert instance.volume_dir("optedout", "pgdata").is_dir()
    result = instance.surek("backup", "run", "optedout")
    assert "none of its volumes are backed up" in result.stdout
    assert instance.runs("optedout") == []


def test_unknown_volume_and_misplaced_options_are_rejected(instance: Instance) -> None:
    instance.write_stack("typo", COMPOSE, "backup:\n  volumes:\n    pgdata: postgres\n    pgdta: live\n")
    result = instance.surek("deploy", "typo", check=False)
    assert result.returncode != 0
    assert "pgdta" in result.stdout

    instance.write_stack(
        "typo", COMPOSE, "backup:\n  volumes:\n    pgdata:\n      strategy: live\n      service: db\n"
    )
    result = instance.surek("deploy", "typo", check=False)
    assert result.returncode != 0
    (instance.path / "stacks" / "typo" / "surek.stack.yml").unlink()
    (instance.path / "stacks" / "typo" / "docker-compose.yml").unlink()
    (instance.path / "stacks" / "typo").rmdir()
