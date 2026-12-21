"""WORM: doğrulanmış bir günü S3 Object Lock ile saklama süresi boyunca kilitler.

Kilit tarihi = gün + tenant'ın `archive_years` yılı (UTC gece yarısı). Önce manifest'e kilit
bilgisi yazılır, sonra her Parquet dosyası ve manifest kilitlenir. Kilitli gün yeniden
yazılamaz (export --force, recompact reddedilir); kilit uzatılabilir ama kısaltılamaz.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass

from . import catalog, storage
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
    except ValueError:  # 29 Şubat
        end = day.replace(year=day.year + years, day=28)
    return dt.datetime.combine(end + dt.timedelta(days=1), dt.time(), tzinfo=dt.timezone.utc)


def manifest_lock(manifest: dict) -> dict | None:
    return manifest.get("lock")


def lock_day(tenant: TenantConfig, source: SourceConfig, day: dt.date) -> LockResult:
    mode = tenant.retention.lock
    if mode == "none":
        return LockResult(day=day, status="skipped", error="tenant için kilit kapalı (retention.lock: none)")
    job = catalog.get_job(tenant.id, source.name, day)
    if not job or job["status"] != "verified":
        state = job["status"] if job else "yok"
        if job and job["status"] == "empty":
            return LockResult(day=day, status="skipped")
        return LockResult(day=day, status="failed", error=f"yalnızca doğrulanmış gün kilitlenir (durum: {state})")
    if not storage.object_lock_enabled(tenant.storage):
        return LockResult(day=day, status="failed",
                          error=f"bucket Object Lock açık değil: {tenant.storage.bucket} (bucket kilitli oluşturulmalı)")

    s3 = storage.open_fs(tenant.storage)
    remote_dir = storage.day_dir(tenant.storage, source.name, day)
    mpath = storage.manifest_path(tenant.storage, source.name, day)
    manifest = storage.read_json(s3, mpath)
    until = lock_until(day, tenant.retention.archive_years)
    current = manifest_lock(manifest)
    if current and current["mode"] == mode and dt.datetime.fromisoformat(current["until"]) >= until:
        catalog.set_job_lock(job["id"], dt.datetime.fromisoformat(current["until"]))
        return LockResult(day=day, status="skipped", until=dt.datetime.fromisoformat(current["until"]))

    try:
        if not current:  # kilitli manifest yeniden yazılamaz; ilk kilitte bilgi eklenir
            manifest["lock"] = {"mode": mode, "until": until.isoformat(),
                                "locked_at": dt.datetime.now(dt.timezone.utc).isoformat()}
            storage.write_json(s3, mpath, manifest)
        for f in manifest["files"]:
            storage.lock_object(tenant.storage, f"{remote_dir}/{f['name']}", mode, until)
        storage.lock_object(tenant.storage, mpath, mode, until)
        storage.purge_noncurrent(tenant.storage, mpath)  # kilitsiz eski manifest sürümleri
        catalog.set_job_lock(job["id"], until)
        return LockResult(day=day, status="locked", until=until)
    except Exception as exc:
        log.exception("kilit başarısız: %s/%s %s", tenant.id, source.name, day)
        return LockResult(day=day, status="failed", error=str(exc))
