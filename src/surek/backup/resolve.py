"""Turn a stack's backup config and compose file into a backup plan."""

from dataclasses import dataclass, field
from typing import Any

from surek.backup.plan import DumpSpec, HookPlan, HooksPlan, StackPlan, VolumePlan
from surek.backup.presets import PRESETS, preset_dump_spec, suggest_strategy
from surek.exceptions import StackConfigError
from surek.models.stack import DUMP_PRESETS, BackupHook, StackBackupConfig, VolumeBackup


@dataclass
class VolumeUse:
    """Where a named volume is declared and which services mount it."""

    name: str
    managed: bool
    # (service, mount path inside the container), in compose order
    mounts: list[tuple[str, str]] = field(default_factory=list)

    @property
    def services(self) -> list[str]:
        """Services mounting the volume, without duplicates."""
        return list(dict.fromkeys(service for service, _ in self.mounts))


@dataclass
class ResolvedPlan:
    """A plan plus the warnings found while resolving it."""

    plan: StackPlan
    warnings: list[str] = field(default_factory=list)


def is_managed_volume(volume_config: Any) -> bool:
    """Whether Surek stores a volume in its own directory.

    A volume that declares its own driver or options (an NFS mount, an external
    volume) is left exactly as the compose file defines it.
    """
    return not volume_config


def find_volume_uses(spec: dict[str, Any]) -> dict[str, VolumeUse]:
    """List the named volumes of a compose spec with the services that mount them."""
    declared = spec.get("volumes") or {}
    uses = {
        name: VolumeUse(name=name, managed=is_managed_volume(config))
        for name, config in declared.items()
    }

    for service_name, service in (spec.get("services") or {}).items():
        for mount in (service or {}).get("volumes") or []:
            if isinstance(mount, str):
                parts = mount.split(":")
                if len(parts) < 2:
                    continue
                source, target = parts[0], parts[1]
            elif isinstance(mount, dict):
                if mount.get("type", "volume") != "volume":
                    continue
                source, target = str(mount.get("source", "")), mount.get("target", "")
            else:
                continue
            if source in uses:
                uses[source].mounts.append((service_name, str(target)))

    return uses


def service_image(spec: dict[str, Any], service: str) -> str | None:
    """Image of a service, or None when it is built locally."""
    image = ((spec.get("services") or {}).get(service) or {}).get("image")
    return image if isinstance(image, str) else None


def suggest_for_volume(spec: dict[str, Any], use: VolumeUse) -> str:
    """Suggest a strategy for a volume nobody assigned one to."""
    if not use.managed:
        return "skip"
    for service in use.services:
        suggestion = suggest_strategy(service_image(spec, service))
        if suggestion != "live":
            return suggestion
    return "live"


def _describe_mounts(spec: dict[str, Any], use: VolumeUse) -> str:
    if not use.services:
        return "not mounted by any service"
    parts = []
    for service in use.services:
        image = service_image(spec, service)
        parts.append(f"{service} ({image})" if image else service)
    return "mounted by " + ", ".join(parts)


def _hook_plans(hooks: list[BackupHook], services: set[str], event: str) -> list[HookPlan]:
    plans = []
    for hook in hooks:
        if hook.service not in services:
            raise StackConfigError(
                f"backup.hooks.{event}: service '{hook.service}' is not defined in the compose file"
            )
        plans.append(
            HookPlan(
                service=hook.service, command=hook.command, user=hook.user, timeout=hook.timeout
            )
        )
    return plans


def _dump_service(name: str, config: VolumeBackup, use: VolumeUse, services: set[str]) -> str:
    """Pick the service a dump runs in."""
    if config.service:
        if config.service not in services:
            raise StackConfigError(
                f"backup.volumes.{name}: service '{config.service}' is not defined "
                "in the compose file"
            )
        return config.service
    if len(use.services) == 1:
        return use.services[0]
    if not use.services:
        raise StackConfigError(
            f"backup.volumes.{name}: no service mounts this volume, so there is nothing to "
            f"dump from. Set 'service' or use another strategy."
        )
    raise StackConfigError(
        f"backup.volumes.{name}: several services mount this volume "
        f"({', '.join(use.services)}). Set 'service' to the one to dump from."
    )


def resolve_plan(
    stack: str,
    backup: StackBackupConfig | bool | None,
    spec: dict[str, Any],
) -> ResolvedPlan:
    """Resolve a stack's backup plan, requiring a strategy for every named volume.

    Args:
        stack: Stack name.
        backup: The stack's backup config; False disables backups for the stack.
        spec: The stack's compose specification.

    Raises:
        StackConfigError: If a volume has no strategy, a strategy cannot apply to its
            volume, or the config names volumes or services that do not exist.
    """
    uses = find_volume_uses(spec)

    if backup is False:
        return ResolvedPlan(
            StackPlan(
                stack=stack,
                volumes=[
                    VolumePlan(name=u.name, mode="skip", strategy="skip", services=u.services)
                    for u in uses.values()
                ],
            )
        )

    config = backup if isinstance(backup, StackBackupConfig) else StackBackupConfig()
    services = set((spec.get("services") or {}).keys())

    unknown = [name for name in config.volumes if name not in uses]
    if unknown:
        raise StackConfigError(
            f"stack '{stack}': backup.volumes names volumes the compose file does not "
            f"declare: {', '.join(sorted(unknown))}"
        )

    missing = [use for name, use in uses.items() if name not in config.volumes]
    if missing:
        width = max(len(u.name) for u in missing)
        lines = [
            f"  {u.name:<{width}}  {_describe_mounts(spec, u)}; "
            f"suggested: {suggest_for_volume(spec, u)}"
            for u in missing
        ]
        raise StackConfigError(
            f"stack '{stack}' has volumes with no backup strategy:\n"
            + "\n".join(lines)
            + "\nAdd them under backup.volumes in surek.stack.yml, or set `backup: false` "
            "to disable backups for this stack."
        )

    warnings: list[str] = []
    volumes: list[VolumePlan] = []

    for name, use in uses.items():
        volume_config = config.volumes[name]
        strategy = volume_config.strategy

        if not use.managed and strategy != "skip":
            raise StackConfigError(
                f"backup.volumes.{name}: this volume has its own driver or options in the "
                f"compose file, so Surek does not manage it and cannot back it up. Assign 'skip'."
            )

        dump: DumpSpec | None = None
        if strategy in DUMP_PRESETS:
            service = _dump_service(name, volume_config, use, services)
            dump = preset_dump_spec(strategy, service, volume_config.user)
            mode = "dump"
        elif strategy == "custom":
            service = _dump_service(name, volume_config, use, services)
            dump = DumpSpec(
                service=service,
                dump=volume_config.dump or [],
                restore=volume_config.restore or [],
                ready=volume_config.ready,
            )
            mode = "dump"
        else:
            mode = strategy

        if strategy == "live":
            for service, target in use.mounts:
                suggestion = suggest_strategy(service_image(spec, service))
                preset = PRESETS.get(suggestion)
                if preset and any(target.startswith(d) for d in preset.data_dirs):
                    warnings.append(
                        f"volume '{name}' looks like the data directory of a {suggestion} "
                        f"database (service '{service}') but is backed up with 'live', which "
                        f"copies its files while they change. Consider '{suggestion}' or 'offline'."
                    )
                    break

        volumes.append(
            VolumePlan(name=name, mode=mode, strategy=strategy, services=use.services, dump=dump)  # type: ignore[arg-type]
        )

    hooks = HooksPlan(
        before_backup=_hook_plans(config.hooks.before_backup, services, "before_backup"),
        after_backup=_hook_plans(config.hooks.after_backup, services, "after_backup"),
        after_restore=_hook_plans(config.hooks.after_restore, services, "after_restore"),
    )

    return ResolvedPlan(StackPlan(stack=stack, volumes=volumes, hooks=hooks), warnings)
