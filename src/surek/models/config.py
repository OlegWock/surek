"""Pydantic models for main Surek configuration (surek.yml)."""

import re

from pydantic import BaseModel, Field, field_validator, model_validator

from surek.backup.cron import CronSchedule

MAX_SIZE_PATTERN = re.compile(r"^\d+[kmg]$", re.IGNORECASE)


class LogRotationConfig(BaseModel):
    """Default log rotation for services that don't configure logging themselves."""

    enabled: bool = True
    driver: str = "json-file"
    max_size: str = Field(default="10m", description="Size per log file, e.g. '10m'")
    max_file: int = Field(default=3, ge=1, description="Number of log files to keep")

    @field_validator("max_size")
    @classmethod
    def validate_max_size(cls, v: str) -> str:
        """Reject sizes Docker would refuse, which would fail every container at start."""
        if not MAX_SIZE_PATTERN.match(v):
            raise ValueError(
                f"log_rotation.max_size must be a number followed by k, m or g, got '{v}'"
            )
        return v


class RetentionConfig(BaseModel):
    """How many past backups of each stack are kept."""

    last: int = Field(
        default=3, ge=1, description="Most recent backups to keep regardless of their age"
    )
    daily: int = Field(default=7, ge=0, description="Most recent days to keep a backup for")
    weekly: int = Field(default=8, ge=0, description="Most recent weeks to keep a backup for")
    monthly: int = Field(default=24, ge=0, description="Most recent months to keep a backup for")

    model_config = {"extra": "forbid"}


class NotifyConfig(BaseModel):
    """Where backup results are reported."""

    on_failure: str | None = Field(
        default=None,
        description="URL that receives an HTTP POST with a plain-text message when a run fails",
    )
    heartbeat: str | None = Field(
        default=None, description="URL requested with HTTP GET after every fully successful run"
    )

    model_config = {"extra": "forbid"}


class BackupConfig(BaseModel):
    """S3 backup configuration."""

    password: str = Field(
        ...,
        min_length=1,
        description="Encryption password of the backup repository; without it backups cannot be read",
    )
    s3_endpoint: str = Field(
        ..., description="S3 endpoint host; https is assumed unless a scheme is given"
    )
    s3_bucket: str
    s3_access_key: str
    s3_secret_key: str
    schedule: str = Field(
        default="0 2 * * *", description="When scheduled backups run, as a 5-field cron expression"
    )
    retention: RetentionConfig = Field(default_factory=RetentionConfig)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    temp_dir: str | None = Field(
        default=None,
        description="Host path used as scratch space when restoring a legacy tar backup",
    )

    @field_validator("schedule")
    @classmethod
    def validate_schedule(cls, v: str) -> str:
        """Reject expressions the scheduler cannot parse, since it would never fire."""
        try:
            CronSchedule(v)
        except ValueError as e:
            raise ValueError(
                f"backup.schedule must be a 5-field cron expression "
                f"(minute hour day month weekday), got '{v}': {e}"
            ) from e
        return v

    @field_validator("temp_dir")
    @classmethod
    def validate_temp_dir(cls, v: str | None) -> str | None:
        """Require an absolute path, so it means the same from any working directory."""
        if v is not None and not v.startswith("/"):
            raise ValueError(f"backup.temp_dir must be an absolute path, got '{v}'")
        return v

    @property
    def s3_url(self) -> str:
        """Endpoint as a URL, defaulting to https."""
        if "://" in self.s3_endpoint:
            return self.s3_endpoint.rstrip("/")
        return f"https://{self.s3_endpoint}"

    model_config = {"extra": "forbid"}


class GitHubConfig(BaseModel):
    """GitHub authentication configuration."""

    pat: str


class SystemServicesConfig(BaseModel):
    """Control which system services are enabled."""

    portainer: bool = True
    netdata: bool = True


class SurekConfig(BaseModel):
    """Main Surek configuration from surek.yml."""

    root_domain: str
    default_auth: str = Field(..., description="Format: 'user:password'")
    backup: BackupConfig | None = None
    github: GitHubConfig | None = None
    system_services: SystemServicesConfig = Field(default_factory=SystemServicesConfig)
    log_rotation: LogRotationConfig = Field(default_factory=LogRotationConfig)

    # Parsed from default_auth (set by validator)
    default_user: str = ""
    default_password: str = ""

    @field_validator("default_auth")
    @classmethod
    def validate_auth_format(cls, v: str) -> str:
        """Validate that default_auth is in 'user:password' format."""
        if ":" not in v:
            raise ValueError("default_auth must be in 'user:password' format (missing ':')")
        if v.count(":") != 1:
            raise ValueError("default_auth must be in 'user:password' format (multiple ':' found)")
        user, password = v.split(":")
        if not user:
            raise ValueError("default_auth username cannot be empty")
        if not password:
            raise ValueError("default_auth password cannot be empty")
        return v

    @model_validator(mode="after")
    def parse_default_auth(self) -> "SurekConfig":
        """Parse default_auth into user and password fields."""
        if self.default_auth and ":" in self.default_auth:
            user, password = self.default_auth.split(":", 1)
            object.__setattr__(self, "default_user", user)
            object.__setattr__(self, "default_password", password)
        return self

    model_config = {"extra": "forbid"}
