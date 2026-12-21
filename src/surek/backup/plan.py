"""The resolved backup plan of a stack.

A plan is written at deploy time and read by the backup runner, which has no access
to stack configs or compose files. Everything the runner needs is spelled out here,
including the exact dump commands, so a plan also records how a backup was taken.
"""

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

PLAN_VERSION = 1

# How a volume is captured, after presets are reduced to their dump commands
CaptureMode = Literal["live", "offline", "dump", "skip"]


class DumpSpec(BaseModel):
    """Commands that export a service's data to a stream and load it back."""

    service: str
    dump: list[str]
    restore: list[str]
    ready: list[str] | None = None
    ready_timeout: int = 300


class VolumePlan(BaseModel):
    """How one volume is backed up."""

    name: str
    mode: CaptureMode
    strategy: str = Field(description="Strategy name as written in the stack config")
    services: list[str] = Field(
        default_factory=list, description="Services that mount this volume"
    )
    dump: DumpSpec | None = None


class HookPlan(BaseModel):
    """A command run inside a service's container."""

    service: str
    command: list[str]
    user: str | None = None
    timeout: int = 600


class HooksPlan(BaseModel):
    """Hooks of a stack, by event."""

    before_backup: list[HookPlan] = Field(default_factory=list)
    after_backup: list[HookPlan] = Field(default_factory=list)
    after_restore: list[HookPlan] = Field(default_factory=list)


class StackPlan(BaseModel):
    """Everything the runner needs to back up and restore one stack."""

    version: int = PLAN_VERSION
    stack: str = Field(description="Stack name, also the Compose project name")
    volumes: list[VolumePlan] = Field(default_factory=list)
    hooks: HooksPlan = Field(default_factory=HooksPlan)

    def volume(self, name: str) -> VolumePlan | None:
        """Find a volume by name."""
        for volume in self.volumes:
            if volume.name == name:
                return volume
        return None

    @property
    def backed_up_volumes(self) -> list[VolumePlan]:
        """Volumes that are captured at all."""
        return [v for v in self.volumes if v.mode != "skip"]


def plans_dir(data_dir: Path) -> Path:
    """Directory holding one plan per deployed stack."""
    return data_dir / "backup" / "plans"


def plan_path(data_dir: Path, stack: str) -> Path:
    """Path of a stack's plan file."""
    return plans_dir(data_dir) / f"{stack}.json"


def definition_dir(data_dir: Path, stack: str) -> Path:
    """Directory holding a copy of a stack's definition, stored with each backup."""
    return data_dir / "backup" / "definitions" / stack


def write_plan(data_dir: Path, plan: StackPlan) -> Path:
    """Write a stack's plan, replacing any previous one."""
    path = plan_path(data_dir, plan.stack)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(plan.model_dump_json(indent=2))
    return path


def read_plan(data_dir: Path, stack: str) -> StackPlan | None:
    """Read a stack's plan, or None if the stack has none."""
    path = plan_path(data_dir, stack)
    if not path.exists():
        return None
    return StackPlan.model_validate_json(path.read_text())


def read_all_plans(data_dir: Path) -> list[StackPlan]:
    """Read the plans of all deployed stacks, sorted by stack name."""
    directory = plans_dir(data_dir)
    if not directory.exists():
        return []
    plans = [StackPlan.model_validate_json(p.read_text()) for p in directory.glob("*.json")]
    return sorted(plans, key=lambda p: p.stack)
