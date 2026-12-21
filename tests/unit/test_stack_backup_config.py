"""Parsing of the `backup` section of a stack config."""

import pytest
from pydantic import ValidationError

from surek.models.stack import StackBackupConfig, StackConfig


def stack(backup: object) -> StackConfig:
    return StackConfig.model_validate(
        {"name": "s", "source": {"type": "local"}, "backup": backup}
    )


def test_strategy_can_be_given_as_a_bare_word() -> None:
    config = stack({"volumes": {"data": "live", "db": {"strategy": "postgres", "user": "app"}}})

    assert isinstance(config.backup, StackBackupConfig)
    assert config.backup.volumes["data"].strategy == "live"
    assert config.backup.volumes["db"].user == "app"


def test_backup_can_be_disabled_or_left_out() -> None:
    assert stack(False).backup is False
    assert StackConfig.model_validate({"name": "s", "source": {"type": "local"}}).backup is None


def test_true_is_not_a_backup_setting() -> None:
    with pytest.raises(ValidationError):
        stack(True)


def test_exclude_volumes_from_older_configs_means_skip() -> None:
    config = stack({"exclude_volumes": ["cache"], "volumes": {"data": "live"}})

    assert isinstance(config.backup, StackBackupConfig)
    assert config.backup.volumes["cache"].strategy == "skip"
    assert config.backup.volumes["data"].strategy == "live"


def test_custom_needs_both_commands() -> None:
    with pytest.raises(ValidationError, match="restore"):
        stack({"volumes": {"db": {"strategy": "custom", "dump": ["dump"]}}})

    config = stack(
        {"volumes": {"db": {"strategy": "custom", "dump": ["dump"], "restore": ["load"]}}}
    )
    assert isinstance(config.backup, StackBackupConfig)
    assert config.backup.volumes["db"].dump == ["dump"]


@pytest.mark.parametrize(
    "volume",
    [
        {"strategy": "live", "service": "app"},
        {"strategy": "offline", "user": "app"},
        {"strategy": "postgres", "dump": ["pg_dump"]},
        {"strategy": "postgres", "restore": ["psql"]},
        {"strategy": "custom", "dump": ["d"], "restore": ["r"], "user": "app"},
        {"strategy": "nonsense"},
        {"strategy": "live", "unknown_option": 1},
    ],
)
def test_options_that_do_not_apply_to_a_strategy_are_rejected(volume: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        stack({"volumes": {"v": volume}})


def test_hooks_need_a_service_and_a_command() -> None:
    config = stack({"hooks": {"before_backup": [{"service": "app", "command": ["sync"]}]}})
    assert isinstance(config.backup, StackBackupConfig)
    assert config.backup.hooks.before_backup[0].timeout == 600

    with pytest.raises(ValidationError):
        stack({"hooks": {"before_backup": [{"service": "app", "command": []}]}})
