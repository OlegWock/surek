"""Compose transformations that the backup design relies on."""

from pathlib import Path
from typing import Any

import pytest
import yaml

from surek import __version__
from surek.core.compose import (
    RUNNER_VERSION_LABEL,
    backup_runner_environment,
    configure_backup_runner,
    transform_compose_file,
    transform_system_compose,
)
from surek.models.config import SurekConfig
from surek.models.stack import StackConfig
from surek.utils.paths import get_system_dir

BACKUP = {
    "password": "pa$$word",
    "s3_endpoint": "s3.example.com",
    "s3_bucket": "bucket",
    "s3_access_key": "key",
    "s3_secret_key": "se$cret",
}


def surek_config(**extra: Any) -> SurekConfig:
    return SurekConfig.model_validate(
        {"root_domain": "example.com", "default_auth": "admin:password", **extra}
    )


@pytest.fixture(autouse=True)
def in_tmp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def test_every_plain_named_volume_is_bound_under_surek_data(tmp_path: Path) -> None:
    spec = {
        "services": {"app": {"image": "x", "volumes": ["data:/data", "cache:/cache", "nfs:/nfs"]}},
        "volumes": {
            "data": {},
            "cache": None,
            "nfs": {"driver": "local", "driver_opts": {"type": "nfs", "device": ":/export"}},
        },
    }
    stack = StackConfig.model_validate(
        {
            "name": "s",
            "source": {"type": "local"},
            "backup": {"volumes": {"data": "live", "cache": "skip", "nfs": "skip"}},
        }
    )

    result = transform_compose_file(spec, stack, surek_config(backup=BACKUP))

    for name in ("data", "cache"):
        device = result["volumes"][name]["driver_opts"]["device"]
        assert device == str(tmp_path / "surek-data" / "volumes" / "s" / name)
        assert Path(device).is_dir()
    assert result["volumes"]["nfs"]["driver_opts"] == {"type": "nfs", "device": ":/export"}


def system_spec() -> dict[str, Any]:
    spec: dict[str, Any] = yaml.safe_load((get_system_dir() / "docker-compose.yml").read_text())
    return spec


def test_backup_service_is_dropped_without_backup_config() -> None:
    spec = transform_system_compose(system_spec(), surek_config())

    assert "backup" not in spec["services"]
    assert "caddy" in spec["services"]


def test_disabled_system_services_take_their_volumes_with_them() -> None:
    config = surek_config(backup=BACKUP, system_services={"portainer": False, "netdata": False})

    spec = transform_system_compose(system_spec(), config)

    assert set(spec["services"]) == {"caddy", "backup"}
    assert set(spec["volumes"]) == {"caddy_data"}


def test_runner_environment_points_at_a_prefix_of_the_bucket() -> None:
    env = backup_runner_environment(surek_config(backup=BACKUP))

    assert env["RESTIC_REPOSITORY"] == "s3:https://s3.example.com/bucket/surek-repository"
    assert env["RESTIC_PASSWORD"] == "pa$$word"
    assert env["SUREK_BACKUP_SCHEDULE"] == "0 2 * * *"
    assert "SUREK_BACKUP_HEARTBEAT_URL" not in env


def test_dollar_signs_in_secrets_are_escaped_for_compose() -> None:
    spec = transform_system_compose(system_spec(), surek_config(backup=BACKUP))

    configure_backup_runner(spec, surek_config(backup=BACKUP))

    environment = spec["services"]["backup"]["environment"]
    assert environment["RESTIC_PASSWORD"] == "pa$$$$word"
    assert environment["AWS_SECRET_ACCESS_KEY"] == "se$$cret"


def test_backup_container_is_labelled_with_the_version_that_built_it() -> None:
    spec = transform_system_compose(system_spec(), surek_config(backup=BACKUP))

    configure_backup_runner(spec, surek_config(backup=BACKUP))

    assert spec["services"]["backup"]["labels"][RUNNER_VERSION_LABEL] == __version__
