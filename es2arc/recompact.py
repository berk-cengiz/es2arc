"""Rewrites a verified day with stronger compression (two-stage compression).

Export writes at a low level (zstd 9) to be fast; recompact later reads the archived files,
without touching ES at all, and applies:
  - the source's current blob policy (documents in old archives are turned into notes too)
  - the source's current sort order (sort_by)
  - a high zstd level (default 22)

Safe order: new files are written under new names -> row counts are checked -> the manifest
is replaced in a single write -> the catalog is updated -> old files are deleted -> the day is verified.
If interrupted, files not in the manifest are cleaned up on the next run.

If WORM (object lock) is used, the lock must be applied after recompact has finished.
"""

from __future__ import annotations

import datetime as dt
import logging
import multiprocessing as mp
from dataclasses import dataclass
from typing import Callable

import pyarrow as pa
import pyarrow.parquet as pq
from pyarrow import fs

from . import __version__, catalog, storage
from .blobs import BlobStats
from .config import SourceConfig, TenantConfig
from .exporter import blob_section, make_noter
from .i18n import _
from .profiles import CORE_FIELDS
from .verify import verify_day
from .writer import write_part

log = logging.getLogger(__name__)

# text columns other than raw that may carry documents
_TEXT_COLUMNS = [c for c in CORE_FIELDS if c != "status"]


@dataclass
class RecompactResult:
    day: dt.date
    status: str  # done | skipped | failed
    bytes_before: int = 0
    bytes_after: int = 0
    files: int = 0
    blobs_noted: int = 0
    locked_until: dt.datetime | None = None
    error: str | None = None


def _apply_blobs(table: pa.Table, source: SourceConfig, stats: BlobStats) -> pa.Table:
    noter = make_noter(source)
    if noter is None:
        return table
    for col in [*_TEXT_COLUMNS, "raw"]:
        values = table.column(col).to_pylist()
        if col == "raw":
            new = [noter.raw_json(v) for v in values]
        else:
            new = [noter.text(v) if v else v for v in values]
        idx = table.schema.get_field_index(col)
        table = table.set_column(idx, table.schema.field(idx), pa.array(new, pa.string()))
    stats.merge(noter.stats)
    return table


def _rewrite_file(job: dict) -> dict:
    """Reads one file, turns documents into notes and rewrites it. Runs in a separate process: noting is pure
    Python, so with threads (GIL) it was stuck on a single core."""
    tenant = TenantConfig.model_validate(job["tenant"])
    source = SourceConfig.model_validate(job["source"])
    f = job["file"]
    s3 = storage.open_fs(tenant.storage)
    with s3.open_input_file(f"{job['remote_dir']}/{f['name']}") as fh:
        table = pq.read_table(fh)
    stats = BlobStats()
    table = _apply_blobs(table, source, stats)
    new = write_part(s3, table, job["remote"], sort_by=source.sort_by, zstd_level=job["zstd_level"])
    if new["rows"] != f["rows"]:
        raise RuntimeError(_("row count changed: {name} {before} -> {after}",
                             name=f["name"], before=f["rows"], after=new["rows"]))
    return {"index": job["index"], "new": new, "stats": stats.to_dict()}


def _policy_key(policy: dict | None) -> dict | None:
    """Only the fields that affect the result are compared (not when it is applied)."""
    if not policy:
        return None
    return {k: policy.get(k) for k in ("mode", "keep_kinds", "min_length")}


def _cleanup_strays(tenant: TenantConfig, s3: fs.S3FileSystem, remote_dir: str, manifest: dict) -> None:
    keep = {f["name"] for f in manifest["files"]}
    for info in s3.get_file_info(fs.FileSelector(remote_dir, allow_not_found=True)):
        if info.base_name.endswith(".parquet") and info.base_name not in keep:
            log.warning("deleting file not in manifest (unfinished job): %s", info.path)
            storage.purge(tenant.storage, info.path)


def _lock(tenant: TenantConfig, source: SourceConfig, day: dt.date, result: RecompactResult) -> RecompactResult:
    """Locks the rewritten day if WORM is on for the tenant."""
    if tenant.retention.lock == "none":
        return result
    from .lock import lock_day
    r = lock_day(tenant, source, day)
    if r.status == "failed":
        return RecompactResult(**{**result.__dict__, "status": "failed", "error": _("could not lock: {error}", error=r.error)})
    result.locked_until = r.until
    return result


def recompact_day(tenant: TenantConfig, source: SourceConfig, day: dt.date, *,
                  zstd_level: int | None = None, workers: int = 2, force: bool = False,
                  progress: Callable[[int, int], None] | None = None) -> RecompactResult:
    job = catalog.get_job(tenant.id, source.name, day)
    if not job or job["status"] not in ("verified", "empty"):
        state = job["status"] if job else _("no job")
        return RecompactResult(day=day, status="failed",
                               error=_("only verified days are recompacted (status: {state})", state=state))
    if job["status"] == "empty":
        return RecompactResult(day=day, status="skipped")

    s3 = storage.open_fs(tenant.storage)
    remote_dir = storage.day_dir(tenant.storage, source.name, day)
    mpath = storage.manifest_path(tenant.storage, source.name, day)
    manifest = storage.read_json(s3, mpath)
    before = manifest["bytes"]
    if manifest.get("lock"):
        return RecompactResult(day=day, status="skipped", bytes_before=before, bytes_after=before,
                               files=len(manifest["files"]),
                               error=_("day is locked (WORM, until {until})", until=manifest["lock"]["until"][:10]))

    zstd_level = zstd_level or source.recompact_level
    prev = manifest.get("blobs", {})
    target = {"level": zstd_level, "sort_by": source.sort_by, "blobs": _policy_key(source.blobs.model_dump()),
              "applied": source.blobs.mode == "note"}
    current = {"level": manifest.get("compression", {}).get("level"),
               "sort_by": manifest.get("sort_by"),
               "blobs": _policy_key(prev.get("policy")),
               # Old manifests have no "applied": treated as applied if note statistics exist
               "applied": prev.get("applied", "noted" in prev)}
    if current == target and not force:
        catalog.replace_files(job["id"], [{**f, "path": f"{remote_dir}/{f['name']}"}
                                          for f in manifest["files"]])
        return _lock(tenant, source, day, RecompactResult(
            day=day, status="skipped", bytes_before=before, bytes_after=before, files=len(manifest["files"])))

    switched = False  # whether the manifest was replaced with the new one
    written: list[str] = []
    try:
        _cleanup_strays(tenant, s3, remote_dir, manifest)
        problems = verify_day(tenant, source, day, s3=s3)
        if problems:
            raise RuntimeError(_("initial verification failed: {problems}", problems="; ".join(problems)))

        generation = manifest.get("generation", 0) + 1
        stats = BlobStats()
        jobs = []
        for i, f in enumerate(manifest["files"]):
            remote = f"{remote_dir}/part-{i:05d}-g{generation}.parquet"
            written.append(remote)
            jobs.append({"tenant": tenant.model_dump(mode="json"), "source": source.model_dump(mode="json"),
                         "remote_dir": remote_dir, "file": f, "index": i, "remote": remote,
                         "zstd_level": zstd_level})
        results: list[dict | None] = [None] * len(jobs)

        def collect(it) -> None:
            for done, r in enumerate(it, 1):
                results[r["index"]] = r["new"]
                p = r["stats"]
                stats.merge(BlobStats(noted=p["noted"], chars_removed=p["chars_removed"], by_kind=dict(p["by_kind"])))
                if progress:
                    progress(done, len(jobs))

        procs = max(1, min(workers, len(jobs)))
        if procs == 1:
            collect(_rewrite_file(j) for j in jobs)
        else:
            with mp.get_context("spawn").Pool(processes=procs) as pool:
                collect(pool.imap_unordered(_rewrite_file, jobs))
        files = [r for r in results if r is not None]

        old_names = [f["name"] for f in manifest["files"]]
        after = sum(f["bytes"] for f in files)
        prev_blobs = manifest.get("blobs", {})
        blobs = blob_section(source, None)
        blobs["applied"] = source.blobs.mode == "note"
        if source.blobs.mode == "note":
            total = BlobStats(noted=prev_blobs.get("noted", 0),
                              chars_removed=prev_blobs.get("chars_removed", 0),
                              by_kind=dict(prev_blobs.get("by_kind", {})))
            total.merge(stats)
            blobs.update(total.to_dict())

        manifest.setdefault("history", []).append({
            "generation": manifest.get("generation", 0),
            "bytes": before,
            "compression": manifest.get("compression"),
            "sort_by": manifest.get("sort_by"),
            "blobs": prev_blobs.get("policy"),
        })
        manifest.update({
            "es2arc_version": __version__,
            "generation": generation,
            "compression": {"codec": "zstd", "level": zstd_level},
            "sort_by": source.sort_by,
            "blobs": blobs,
            "rows": sum(f["rows"] for f in files),
            "bytes": after,
            "files": [{k: f[k] for k in ("name", "rows", "bytes", "sha256", "min_ts", "max_ts")}
                      for f in files],
            "recompacted_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        })
        storage.write_json(s3, mpath, manifest)
        switched = True
        catalog.replace_files(job["id"], files)
        for name in old_names:
            storage.purge(tenant.storage, f"{remote_dir}/{name}")

        problems = verify_day(tenant, source, day, s3=s3)
        if problems:
            raise RuntimeError(_("verification failed: {problems}", problems="; ".join(problems)))
        catalog.set_job_status(job["id"], "verified")
        return _lock(tenant, source, day, RecompactResult(
            day=day, status="done", bytes_before=before, bytes_after=after,
            files=len(files), blobs_noted=stats.noted))
    except Exception as exc:
        log.exception("recompact failed: %s/%s %s", tenant.id, source.name, day)
        if switched:
            catalog.set_job_status(job["id"], "failed", error=f"recompact: {exc}")
        else:
            # The old manifest and files are in place; only the partial new files are cleaned up.
            for path in written:
                try:
                    storage.purge(tenant.storage, path)
                except Exception:
                    log.warning("could not delete partial file: %s", path)
        return RecompactResult(day=day, status="failed", bytes_before=before, error=str(exc))
