"""Tenant / source / storage definitions.

Secrets are not kept in the model; only environment variable names (*_env) are kept
and the values are resolved at the time of use.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator

from .i18n import _
from .profiles import CORE_FIELDS

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")


def resolve_env(name: str | None) -> str | None:
    if not name:
        return None
    value = os.environ.get(name)
    if value is None:
        raise RuntimeError(_("Environment variable is not set: {name}", name=name))
    return value


def database_url() -> str:
    url = os.environ.get("ES2ARC_DATABASE_URL")
    if not url:
        raise RuntimeError(_("ES2ARC_DATABASE_URL is not set (see .env.example)"))
    return url


class AuthConfig(BaseModel):
    type: Literal["none", "basic", "api_key"] = "none"
    username: str | None = None
    password_env: str | None = None
    api_key_env: str | None = None
    # Password / API key entered in the UI: name of the encrypted record in the catalog (see es2arc/secrets.py).
    # If set, it is used instead of *_env.
    password_secret: str | None = None
    api_key_secret: str | None = None

    def password(self) -> str | None:
        if self.password_secret:
            from .secrets import get
            return get(self.password_secret)
        return resolve_env(self.password_env)

    def api_key(self) -> str | None:
        if self.api_key_secret:
            from .secrets import get
            return get(self.api_key_secret)
        return resolve_env(self.api_key_env)


class RestoreTarget(BaseModel):
    """Another ES that can be chosen when restoring from the archive (the source's own ES can always be chosen)."""
    name: str
    url: str
    auth: AuthConfig = Field(default_factory=AuthConfig)
    verify_certs: bool = True
    ca_certs: str | None = None

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str) -> str:
        if not ID_RE.match(v):
            raise ValueError(_("invalid target name: {name!r} (lowercase letters, digits, hyphens)", name=v))
        return v


class BlobPolicy(BaseModel):
    """How base64/hex documents embedded in logs are stored (see es2arc/blobs.py)."""
    mode: Literal["note", "keep"] = "note"
    # When to turn documents into notes: recompact (recommended; export ~20% faster, archive temporarily
    # larger until recompaction) or export (during export).
    when: Literal["export", "recompact"] = "recompact"
    # Kinds still stored as-is when mode=note, e.g. [pdf, zip]
    keep_kinds: list[str] = Field(default_factory=list)
    min_length: int = Field(default=200, ge=64)


class ScheduleConfig(BaseModel):
    """Nightly automatic archiving. Within the window, yesterday is exported first, then older days in ES
    (starting from the oldest) in the remaining time; only one export runs against the same ES at a time."""
    enabled: bool = False
    window_start: str = "01:00"
    window_end: str = "06:00"
    timezone: str = "Europe/Istanbul"
    # Separate window for Saturday-Sunday (e.g. 00:00-23:59 speeds up the first pass); if empty, the weekday window
    weekend_start: str | None = None
    weekend_end: str | None = None
    # Business hours (weekdays only): an export started in these hours reads with at most `peak_slices`
    # slices to spare ES. If empty, no limit.
    peak_start: str | None = None
    peak_end: str | None = None
    peak_slices: int = Field(default=1, ge=1, le=16)
    # First pass: archive everything starting from the OLDEST day with data in ES, not just the last es_days
    # days (candidate days come from the ES maintenance index coverage; days without data are skipped)
    backfill_all: bool = False
    # Deep SHA-256 verification of random archived days in every Sunday window
    weekly_deep_verify: bool = True
    deep_verify_sample: int = Field(default=7, ge=1, le=60)

    @field_validator("window_start", "window_end", "weekend_start", "weekend_end", "peak_start", "peak_end")
    @classmethod
    def _hhmm(cls, v: str | None) -> str | None:
        if v in (None, ""):
            return None
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v):
            raise ValueError(_("time must be in HH:MM format: {value!r}", value=v))
        return v

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        from zoneinfo import ZoneInfo
        ZoneInfo(v)
        return v


class MaintenanceConfig(BaseModel):
    """ES maintenance: deleting from ES indices that are archived and verified (and locked if WORM is on)."""
    auto_delete: bool = False
    # An index that became deletable is deleted automatically this many days after its last day is verified
    grace_days: int = Field(default=7, ge=0, le=365)


class SourceConfig(BaseModel):
    name: str
    url: str
    auth: AuthConfig = Field(default_factory=AuthConfig)
    indices: str
    timestamp_field: str = "@timestamp"
    profile: str = "ecs"
    # Source-specific override of the profile's field mapping: {core_column: [es_field_path, ...]}
    fields: dict[str, list[str]] = Field(default_factory=dict)
    verify_certs: bool = True
    ca_certs: str | None = None
    batch_size: int = 5000
    # To protect the production ES: delay between requests and number of retries on 429
    throttle_ms: int = 0
    max_retries: int = 8
    # Approximate maximum size (MB) of a page read from ES. With large documents the page row count
    # shrinks automatically (down to a single document); slice memory stays independent of document size.
    max_page_mb: int = Field(default=128, ge=8, le=4096)
    rows_per_file: int = 500_000
    # Bounds memory with large documents: a file is written when the (uncompressed) buffer reaches this size.
    max_file_mb: int = 512
    blobs: BlobPolicy = Field(default_factory=BlobPolicy)
    # How many slices are read from ES at once during export (each slice is its own process/CPU). The number
    # of concurrent requests to ES is the same; on 429 each slice slows down on its own.
    parallel_slices: int = Field(default=1, ge=1, le=16)
    # Recompression level. Measured (file with documents turned into notes): 12 -> 19 shrinks only ~10%
    # but costs ~8x CPU; the main source of size savings is the document note.
    recompact_level: int = Field(default=12, ge=1, le=22)
    # Number of files processed at once during recompaction (each its own process, ~1.5 GB memory).
    # 6 on 8 vCPU: leaves 2 cores for the export worker and ES.
    recompact_workers: int = Field(default=6, ge=1, le=16)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    maintenance: MaintenanceConfig = Field(default_factory=MaintenanceConfig)
    # Sort order within a file. Putting frequently searched columns first improves Parquet min/max skipping;
    # columns that bring similar rows together (e.g. url) improve compression.
    sort_by: list[str] = Field(default_factory=lambda: ["src_ip", "user", "ts"])
    # Targets other than the source's own ES for restoring from the archive
    restore_targets: list[RestoreTarget] = Field(default_factory=list)

    @field_validator("sort_by")
    @classmethod
    def _valid_sort(cls, v: list[str]) -> list[str]:
        allowed = {"ts", "es_index", *CORE_FIELDS}
        bad = [c for c in v if c not in allowed]
        if bad or not v:
            raise ValueError(_("invalid sort_by column: {bad} (allowed: {allowed})", bad=bad, allowed=sorted(allowed)))
        return v

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str) -> str:
        if not ID_RE.match(v):
            raise ValueError(_("invalid source name: {name!r} (lowercase letters, digits, hyphens)", name=v))
        return v


class StorageConfig(BaseModel):
    endpoint: str | None = None  # None/empty => AWS S3
    region: str = "us-east-1"
    bucket: str
    prefix: str = ""
    access_key_env: str | None = None
    secret_key_env: str | None = None

    def credentials(self) -> tuple[str | None, str | None]:
        return resolve_env(self.access_key_env), resolve_env(self.secret_key_env)

    def base_path(self) -> str:
        """`bucket/prefix` (no trailing /)."""
        prefix = self.prefix.strip("/")
        return f"{self.bucket}/{prefix}" if prefix else self.bucket


class RetentionConfig(BaseModel):
    es_days: int = 90
    # Does ES delete this data after es_days (ILM)? If not, the "about to be deleted" warning is not computed.
    es_deletes: bool = True
    archive_years: int = 5
    # Whether expired days (day + archive_years + 30 days) are deleted from the archive automatically (see expire.py)
    delete_expired: bool = True
    # WORM (S3 Object Lock): after recompact each day is locked for `archive_years`.
    # governance: an authorized admin can remove it; compliance: nobody can (until it expires).
    lock: Literal["none", "governance", "compliance"] = "none"


class TenantConfig(BaseModel):
    id: str
    name: str
    storage: StorageConfig
    retention: RetentionConfig = Field(default_factory=RetentionConfig)
    sources: list[SourceConfig] = Field(default_factory=list)
    # Free-text note (owner, context, to-dos etc.); does not affect archiving
    notes: str = Field(default="", max_length=10_000)

    @field_validator("id")
    @classmethod
    def _valid_id(cls, v: str) -> str:
        if not ID_RE.match(v):
            raise ValueError(_("invalid tenant id: {id!r} (lowercase letters, digits, hyphens)", id=v))
        return v

    def source(self, name: str) -> SourceConfig:
        for s in self.sources:
            if s.name == name:
                return s
        raise KeyError(_("tenant {tenant} has no source: {name}", tenant=self.id, name=name))


def load_tenants_file(path: str | Path) -> list[TenantConfig]:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return [TenantConfig.model_validate(t) for t in data.get("tenants", [])]
