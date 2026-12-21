"""Pydantic models for stack configuration (surek.stack.yml)."""

import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class LocalSource(BaseModel):
    """Local source configuration - files already present in stack directory."""

    type: Literal["local"]

    @property
    def pretty(self) -> str:
        """Get a human-readable description of the source."""
        return "local"


class GitHubSource(BaseModel):
    """GitHub source configuration - download from GitHub repository."""

    type: Literal["github"]
    slug: str = Field(..., description="Format: 'owner/repo' or 'owner/repo#ref'")

    @property
    def owner(self) -> str:
        """Get the repository owner from the slug."""
        return self.slug.split("/")[0]

    @property
    def repo(self) -> str:
        """Get the repository name from the slug (without ref)."""
        repo_with_ref = self.slug.split("/")[1]
        return repo_with_ref.split("#")[0]

    @property
    def ref(self) -> str:
        """Get the ref (branch/tag/commit) from the slug, defaulting to HEAD."""
        if "#" in self.slug:
            return self.slug.split("#")[1]
        return "HEAD"

    @field_validator("slug")
    @classmethod
    def validate_slug_format(cls, v: str) -> str:
        """Validate the slug format."""
        if "/" not in v:
            raise ValueError("GitHub slug must be in 'owner/repo' or 'owner/repo#ref' format")
        parts = v.split("/")
        if len(parts) != 2:
            raise ValueError("GitHub slug must have exactly one '/' separator")
        if not parts[0]:
            raise ValueError("GitHub owner cannot be empty")
        repo_part = parts[1].split("#")[0]
        if not repo_part:
            raise ValueError("GitHub repo cannot be empty")
        return v

    @property
    def pretty(self) -> str:
        """Get a human-readable description of the source."""
        return f"GitHub {self.slug}"


# Discriminated union for source types
Source = Annotated[LocalSource | GitHubSource, Field(discriminator="type")]


class PublicEndpoint(BaseModel):
    """Public endpoint configuration for reverse proxy."""

    domain: str
    target: str = Field(..., description="Format: 'service:port' or 'service' (default port 80)")
    auth: str | None = Field(None, description="Format: 'user:password' or '<default_auth>'")

    @property
    def service_name(self) -> str:
        """Get the service name from the target."""
        return self.target.split(":")[0]

    @property
    def port(self) -> int:
        """Get the port from the target, defaulting to 80."""
        if ":" in self.target:
            return int(self.target.split(":")[1])
        return 80


class EnvConfig(BaseModel):
    """Environment variable configuration."""

    shared: list[str] = Field(default_factory=list)
    by_container: dict[str, list[str]] = Field(default_factory=dict)


VolumeStrategy = Literal["live", "offline", "postgres", "mysql", "mariadb", "custom", "skip"]

DUMP_PRESETS: tuple[str, ...] = ("postgres", "mysql", "mariadb")


class VolumeBackup(BaseModel):
    """How one named volume is backed up."""

    strategy: VolumeStrategy
    service: str | None = Field(
        default=None,
        description="Service to dump from; needed only when several services mount the volume",
    )
    user: str | None = Field(
        default=None, description="Database user for a preset, overriding the container's own"
    )
    dump: list[str] | None = Field(
        default=None, description="custom: command writing a complete export to stdout"
    )
    restore: list[str] | None = Field(
        default=None, description="custom: command loading that export from stdin"
    )
    ready: list[str] | None = Field(
        default=None,
        description="custom: command that succeeds once the service accepts the restore",
    )

    @model_validator(mode="after")
    def validate_options(self) -> "VolumeBackup":
        """Reject options that do not belong to the chosen strategy."""
        if self.strategy == "custom":
            if not self.dump or not self.restore:
                raise ValueError("strategy 'custom' requires both 'dump' and 'restore' commands")
            if self.user is not None:
                raise ValueError("'user' applies only to database presets")
        else:
            if self.dump or self.restore or self.ready:
                raise ValueError(
                    f"'dump', 'restore' and 'ready' apply only to strategy 'custom', "
                    f"not '{self.strategy}'"
                )
            if self.strategy not in DUMP_PRESETS and (self.service or self.user):
                raise ValueError(
                    f"'service' and 'user' apply only to dump strategies, not '{self.strategy}'"
                )
        return self

    model_config = {"extra": "forbid"}


class BackupHook(BaseModel):
    """A command run inside one of the stack's containers."""

    service: str
    command: list[str] = Field(..., min_length=1)
    user: str | None = Field(default=None, description="User to run the command as")
    timeout: int = Field(default=600, ge=1, description="Seconds before the command is killed")

    model_config = {"extra": "forbid"}


class BackupHooks(BaseModel):
    """Commands run around a stack's backup and after its restore."""

    before_backup: list[BackupHook] = Field(default_factory=list)
    after_backup: list[BackupHook] = Field(default_factory=list)
    after_restore: list[BackupHook] = Field(default_factory=list)

    model_config = {"extra": "forbid"}


class StackBackupConfig(BaseModel):
    """Backup settings of a stack: one strategy per named volume, plus hooks."""

    volumes: dict[str, VolumeBackup] = Field(default_factory=dict)
    hooks: BackupHooks = Field(default_factory=BackupHooks)
    exclude_volumes: list[str] = Field(
        default_factory=list,
        description="Deprecated: same as assigning 'skip' to each listed volume",
    )

    @field_validator("volumes", mode="before")
    @classmethod
    def expand_shorthand(cls, v: Any) -> Any:
        """Accept `volume: live` as shorthand for `volume: {strategy: live}`."""
        if isinstance(v, dict):
            return {
                name: {"strategy": spec} if isinstance(spec, str) else spec
                for name, spec in v.items()
            }
        return v

    @model_validator(mode="after")
    def merge_excluded(self) -> "StackBackupConfig":
        """Fold the deprecated exclude list into per-volume strategies."""
        for name in self.exclude_volumes:
            existing = self.volumes.get(name)
            if existing is not None and existing.strategy != "skip":
                raise ValueError(
                    f"volume '{name}' is listed in exclude_volumes but assigned "
                    f"'{existing.strategy}' under volumes"
                )
            self.volumes[name] = VolumeBackup(strategy="skip")
        return self

    model_config = {"extra": "forbid"}


class StackConfig(BaseModel):
    """Stack configuration from surek.stack.yml."""

    name: str
    source: Source
    compose_file_path: str = "./docker-compose.yml"
    public: list[PublicEndpoint] = Field(default_factory=list)
    env: EnvConfig | None = None
    backup: StackBackupConfig | Literal[False] | None = Field(
        default=None,
        description="Per-volume backup strategies, or false to back up nothing from this stack",
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        """Validate stack name format.

        Note: Reserved name validation ('system', 'surek-system') is done at the
        CLI/business layer, not here, to allow loading the actual system stack config.
        """
        if not v or not v.strip():
            raise ValueError("Stack name cannot be empty")
        # Validate characters suitable for Docker project names
        if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$", v):
            raise ValueError(
                "Stack name must start with alphanumeric and contain only "
                "alphanumeric, underscore, or hyphen characters"
            )
        return v

    model_config = {"extra": "forbid"}
