"""Turning a stack's backup settings and compose file into a backup plan."""

from typing import Any

import pytest

from surek.backup.resolve import resolve_plan
from surek.exceptions import StackConfigError
from surek.models.stack import StackBackupConfig

SPEC: dict[str, Any] = {
    "services": {
        "app": {"image": "ghcr.io/example/app:1", "volumes": ["uploads:/uploads", "./conf:/conf"]},
        "worker": {
            "image": "ghcr.io/example/app:1",
            "volumes": [{"type": "volume", "source": "uploads", "target": "/uploads"}],
        },
        "db": {"image": "postgres:16-alpine", "volumes": ["pgdata:/var/lib/postgresql/data"]},
        "cache": {"image": "redis:7", "volumes": ["redis:/data"]},
    },
    "volumes": {"uploads": {}, "pgdata": None, "redis": {}},
}


def backup(**volumes: Any) -> StackBackupConfig:
    return StackBackupConfig.model_validate({"volumes": volumes})


def test_complete_assignment_resolves() -> None:
    resolved = resolve_plan(
        "s", backup(uploads="offline", pgdata="postgres", redis="skip"), SPEC
    )
    plan = resolved.plan

    assert resolved.warnings == []
    assert {v.name: v.mode for v in plan.volumes} == {
        "uploads": "offline",
        "pgdata": "dump",
        "redis": "skip",
    }
    assert plan.volume("uploads").services == ["app", "worker"]  # type: ignore[union-attr]
    dump = plan.volume("pgdata").dump  # type: ignore[union-attr]
    assert dump is not None and dump.service == "db"
    assert dump.dump[:2] == ["sh", "-c"] and "pg_dumpall" in dump.dump[2]
    assert [v.name for v in plan.backed_up_volumes] == ["uploads", "pgdata"]


def test_missing_assignments_are_listed_with_suggestions() -> None:
    with pytest.raises(StackConfigError) as error:
        resolve_plan("s", backup(uploads="live"), SPEC)

    message = str(error.value)
    assert "pgdata" in message and "postgres" in message
    assert "redis" in message and "skip" in message
    assert "backup: false" in message


def test_no_backup_section_fails_only_when_there_are_volumes() -> None:
    with pytest.raises(StackConfigError):
        resolve_plan("s", None, SPEC)

    plan = resolve_plan("s", None, {"services": {"web": {"image": "nginx"}}}).plan
    assert plan.volumes == []


def test_backup_false_skips_everything() -> None:
    plan = resolve_plan("s", False, SPEC).plan

    assert {v.mode for v in plan.volumes} == {"skip"}
    assert plan.backed_up_volumes == []


def test_unknown_volume_is_rejected() -> None:
    with pytest.raises(StackConfigError, match="pgdta"):
        resolve_plan("s", backup(uploads="live", pgdata="postgres", redis="skip", pgdta="live"), SPEC)


def test_live_copy_of_a_database_directory_warns() -> None:
    resolved = resolve_plan("s", backup(uploads="live", pgdata="live", redis="skip"), SPEC)

    assert len(resolved.warnings) == 1
    assert "pgdata" in resolved.warnings[0]


def test_dump_service_must_be_named_when_several_mount_the_volume() -> None:
    with pytest.raises(StackConfigError, match="service"):
        resolve_plan("s", backup(uploads="postgres", pgdata="postgres", redis="skip"), SPEC)

    plan = resolve_plan(
        "s",
        backup(uploads={"strategy": "postgres", "service": "worker"}, pgdata="postgres", redis="skip"),
        SPEC,
    ).plan
    assert plan.volume("uploads").dump.service == "worker"  # type: ignore[union-attr]


def test_volume_with_its_own_driver_must_be_skipped() -> None:
    spec = {
        "services": {"app": {"image": "x", "volumes": ["nfs:/data"]}},
        "volumes": {"nfs": {"driver": "local", "driver_opts": {"type": "nfs"}}},
    }

    with pytest.raises(StackConfigError, match="nfs"):
        resolve_plan("s", backup(nfs="live"), spec)
    assert resolve_plan("s", backup(nfs="skip"), spec).plan.volume("nfs").mode == "skip"  # type: ignore[union-attr]


def test_hooks_must_name_existing_services() -> None:
    config = StackBackupConfig.model_validate(
        {
            "volumes": {"uploads": "live", "pgdata": "postgres", "redis": "skip"},
            "hooks": {"before_backup": [{"service": "nope", "command": ["true"]}]},
        }
    )
    with pytest.raises(StackConfigError, match="nope"):
        resolve_plan("s", config, SPEC)
