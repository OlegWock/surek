"""Parsing of the `backup` section of surek.yml."""

import pytest
from pydantic import ValidationError

from surek.models.config import BackupConfig

BASE = {
    "password": "secret",
    "s3_endpoint": "s3.example.com",
    "s3_bucket": "bucket",
    "s3_access_key": "key",
    "s3_secret_key": "secret-key",
}


def test_defaults() -> None:
    config = BackupConfig.model_validate(BASE)

    assert config.schedule == "0 2 * * *"
    assert (config.retention.last, config.retention.daily) == (3, 7)
    assert (config.retention.weekly, config.retention.monthly) == (8, 24)
    assert config.notify.on_failure is None


def test_password_is_required() -> None:
    without = {k: v for k, v in BASE.items() if k != "password"}
    with pytest.raises(ValidationError):
        BackupConfig.model_validate(without)
    with pytest.raises(ValidationError):
        BackupConfig.model_validate({**BASE, "password": ""})


def test_endpoint_defaults_to_https() -> None:
    assert BackupConfig.model_validate(BASE).s3_url == "https://s3.example.com"
    plain = BackupConfig.model_validate({**BASE, "s3_endpoint": "http://10.0.0.5:9000"})
    assert plain.s3_url == "http://10.0.0.5:9000"


@pytest.mark.parametrize("schedule", ["daily", "0 2 * *", "61 2 * * *", "0 2 * * mon"])
def test_schedule_must_be_five_numeric_cron_fields(schedule: str) -> None:
    with pytest.raises(ValidationError):
        BackupConfig.model_validate({**BASE, "schedule": schedule})


def test_unknown_keys_are_rejected() -> None:
    with pytest.raises(ValidationError):
        BackupConfig.model_validate({**BASE, "retention": {"yearly": 2}})
