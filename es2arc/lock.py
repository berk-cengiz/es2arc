"""WORM: locks a verified day with S3 Object Lock for the retention period.

Lock date = day + the tenant's `archive_years` years (UTC midnight). The lock info is written to
the manifest first, then every Parquet file and the manifest are locked. A locked day cannot be
rewritten (export --force and recompact are refused); a lock can be extended but not shortened.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass

from . import catalog, storage
from .i18n import _
from .config import SourceConfig, TenantConfig

log = logging.getLogger(__name__)


@dataclass
class LockResult:
    day: dt.date
    status: str  # locked | skipped | failed
    until: dt.datetime | None = None
    error: str | None = None


def lock_until(day: dt.date, years: int) -> dt.datetime:
    try:
        end = day.replace(year=day.year + years)
    except ValueError:  # 29 February
        end = day.replace(year=day.year + years, day=28)
    return dt.datetime.combine(end + dt.timedelta(days=1), dt.time(), tzinfo=dt.timezone.utc)


def manifest_lock(manifest: dict) -> dict | None:
    return manifest.get("lock")


def lock_day(tenant: TenantConfig, source: SourceConfig, day: dt.date) -> LockResult:
    mode = tenant.retention.lock
    if mode == "none":
        return LockResult(day=day, status="skipped", error=_("Locking is off for the tenant (retention.lock: none)"))
    job = catalog.get_job(tenant.id, source.name, day)
    if not job or job["status"] != "verified":
        if job and job["status"] == "empty":
            return LockResult(day=day, status="skipped")
        error = (_("Only verified days can be locked (status: {status})", status=job["status"]) if job
                 else _("Only verified days can be locked (status: none)"))
        return LockResult(day=day, status="failed", error=error)
    if not storage.object_lock_enabled(tenant.storage):
        return LockResult(day=day, status="failed",
                          error=_("Object Lock is not enabled on bucket {bucket} (the bucket must be created with locking)",
                                  bucket=tenant.storage.bucket))

    s3 = storage.open_fs(tenant.storage)
    remote_dir = storage.day_dir(tenant.storage, source.name, day)
    mpath = storage.manifest_path(tenant.storage, source.name, day)
    manifest = storage.read_json(s3, mpath)
    until = lock_until(day, tenant.retention.archive_years)
    current = manifest_lock(manifest)
    status = "locked"
    if current and current["mode"] == mode and dt.datetime.fromisoformat(current["until"]) >= until:
        # The manifest records the lock before the objects are locked, so a run that stopped part way
        # leaves a "locked" manifest over unlocked files: set the retention on every object again
        # (same date, so it never shortens a lock) instead of trusting the manifest.
        until, status = dt.datetime.fromisoformat(current["until"]), "skipped"

    try:
        if not current:  # a locked manifest cannot be rewritten; the info is added on the first lock
            manifest["lock"] = {"mode": mode, "until": until.isoformat(),
                                "locked_at": dt.datetime.now(dt.timezone.utc).isoformat()}
            storage.write_json(s3, mpath, manifest)
        for f in manifest["files"]:
            storage.lock_object(tenant.storage, f"{remote_dir}/{f['name']}", mode, until)
        storage.lock_object(tenant.storage, mpath, mode, until)
        storage.purge_noncurrent(tenant.storage, mpath)  # old, unlocked manifest versions
        catalog.set_job_lock(job["id"], until)
        return LockResult(day=day, status=status, until=until)
    except Exception as exc:
        log.exception("lock failed: %s/%s %s", tenant.id, source.name, day)
        return LockResult(day=day, status="failed", error=str(exc))
