"""Reads one (tenant, source, day) unit from ES, writes it to the archive, builds the manifest and verifies it.

Speed: the day is split into `parallel_slices` time windows (balanced by hourly record counts),
each window is read in its own process with the same PIT. (ES "slice" splits by shard, so it
does not help on indices with few shards.)
Within each slice the next ES page is requested in the background while the previous page is
transformed, and the Parquet file is compressed and uploaded in the background too. Turning
documents into notes is left to the recompact stage by default (blobs.when).
"""

from __future__ import annotations

import datetime as dt
import logging
import multiprocessing as mp
import os
import queue
import time
from dataclasses import dataclass
from typing import Any, Callable

from . import __version__, catalog, storage
from .blobs import BlobNoter
from .config import SourceConfig, TenantConfig
from .i18n import _
from .es_source import (Pacer, close_pit, count_day, day_query, estimate_es_bytes, hourly_counts,
                        iter_day_batches, make_client, open_pit, prefetch, split_day)
from .profiles import resolve_mapping
from .transform import SCHEMA_VERSION, hit_to_row
from .verify import verify_day
from .writer import DayWriter

log = logging.getLogger(__name__)


@dataclass
class ExportResult:
    day: dt.date
    status: str
    es_count: int = 0
    rows: int = 0
    bytes: int = 0
    files: int = 0
    skipped: bool = False
    slowdowns: int = 0
    error: str | None = None
    memory: bool = False  # failed because a slice ran out of memory: retry with a smaller batch


def make_noter(source: SourceConfig) -> BlobNoter | None:
    if source.blobs.mode != "note":
        return None
    return BlobNoter(keep_kinds=source.blobs.keep_kinds, min_length=source.blobs.min_length)


def blob_section(source: SourceConfig, noter: BlobNoter | None, stats: dict | None = None) -> dict:
    """Blob section of the manifest. `applied`: whether documents were turned into notes in this generation."""
    section: dict[str, Any] = {"policy": source.blobs.model_dump(),
                               "applied": noter is not None or stats is not None}
    if stats is not None:
        section.update(stats)
    elif noter is not None:
        section.update(noter.stats.to_dict())
    return section


def export_noter(source: SourceConfig) -> BlobNoter | None:
    """Noter to use during export (none if blobs.when=recompact)."""
    return make_noter(source) if source.blobs.when == "export" else None


class SliceLost(RuntimeError):
    """A slice process died without a result, almost always at its memory limit (OOM kill)."""


def out_of_memory(exc: BaseException) -> bool:
    """The slice process was killed at its memory limit, or Python ran out of memory in it."""
    return isinstance(exc, (SliceLost, MemoryError)) or (
        isinstance(exc, SliceError) and ": MemoryError:" in str(exc))


class SliceError(RuntimeError):
    """Error in a slice process. The original exception (e.g. elasticsearch ApiError) may not
    unpickle across processes; then the pool's result thread dies and the job waits forever.
    So the main process always gets this error, which carries plain text only."""


def _slice_worker_init(level: int) -> None:
    """Slice processes started with spawn have no logging setup; make warnings (429 etc.) reach the container log."""
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def _export_slice_safe(job: dict) -> dict:
    try:
        return _export_slice(job)
    except BaseException as exc:
        log.exception("slice %s failed", job.get("slice_id"))
        raise SliceError(_("slice {slice}: {kind}: {error}", slice=job.get("slice_id"),
                            kind=type(exc).__name__, error=exc)) from None


def _export_slice(job: dict) -> dict:
    """Reads one slice and writes its Parquet files. Also runs in a separate process (arguments are plain data)."""
    tenant = TenantConfig.model_validate(job["tenant"])
    source = SourceConfig.model_validate(job["source"])
    day = dt.date.fromisoformat(job["day"])
    progress_q = job.get("progress_q")
    on_batch = job.get("on_batch")  # direct callback when running in the same process
    mapping = resolve_mapping(source.profile, source.fields)  # written to the manifest
    es = make_client(source)
    s3 = storage.open_fs(tenant.storage)
    writer = DayWriter(s3, storage.day_dir(tenant.storage, source.name, day),
                       rows_per_file=source.rows_per_file, max_buffer_bytes=source.max_file_mb * 1024 * 1024,
                       zstd_level=job["zstd_level"], sort_by=source.sort_by,
                       name_prefix=f"part-s{job['slice_id']:02d}-" if job["slice_max"] > 1 else "part-")
    noter = export_noter(source)
    pacer = Pacer(source)
    read = 0
    try:
        window = tuple(dt.datetime.fromisoformat(x) for x in job["window"]) if job.get("window") else None
        batches = iter_day_batches(es, source, day, pacer=pacer, pit_id=job["pit_id"], window=window)
        for hits in prefetch(batches):
            writer.add([hit_to_row(h, mapping, source.timestamp_field, noter) for h in hits])
            read += len(hits)
            if progress_q is not None:
                progress_q.put((job["slice_id"], read, pacer.slowdowns))
            if on_batch is not None:
                on_batch(job["slice_id"], read, pacer.slowdowns)
        files = writer.close()
    finally:
        es.close()
    return {"slice_id": job["slice_id"], "window": job.get("window"), "files": files, "read": read,
            "slowdowns": pacer.slowdowns,
            "batch_size": pacer.batch_size, "throttle_ms": pacer.throttle_ms,
            "byte_shrinks": pacer.byte_shrinks, "largest_page": pacer.largest_page,
            "blob_stats": noter.stats.to_dict() if noter is not None else None}


def _merge_blob_stats(parts: list[dict | None]) -> dict | None:
    from .blobs import BlobStats
    if all(p is None for p in parts):
        return None
    total = BlobStats()
    for p in parts:
        if p:
            total.merge(BlobStats(noted=p["noted"], chars_removed=p["chars_removed"], by_kind=dict(p["by_kind"])))
    return total.to_dict()


def _pool_pids(pool) -> set[int]:
    return {p.pid for p in getattr(pool, "_pool", [])}


def _pool_lost_worker(pool, pids: set[int]) -> bool:
    """Did a pool process die (it has an exit code, or Pool replaced it with a new one)?"""
    procs = list(getattr(pool, "_pool", []))
    return any(p.exitcode is not None for p in procs) or {p.pid for p in procs} != pids


def _read_day(tenant: TenantConfig, source: SourceConfig, day: dt.date, es, zstd_level: int, es_count: int,
              progress: Callable[[int, int], None] | None,
              slice_limit: Callable[[], int] | None = None) -> list[dict]:
    """Splits the day into slices and reads them; returns the slice results. If `progress` raises
    (stop now) all slices are cut. If `slice_limit` is given, at most that many slices are read
    at once (asked again every second; e.g. it grows after business hours). A started slice is not cut."""
    wanted = max(1, min(source.parallel_slices, os.cpu_count() or 1))
    windows = split_day(day, hourly_counts(es, source, day), wanted) if wanted > 1 else [None]
    slices = len(windows)
    pit_id = open_pit(es, source, day)
    base = {"tenant": tenant.model_dump(mode="json"), "source": source.model_dump(mode="json"),
            "day": day.isoformat(), "pit_id": pit_id, "slice_max": slices, "zstd_level": zstd_level}

    def job(i: int) -> dict:
        w = windows[i]
        return {**base, "slice_id": i, "window": [w[0].isoformat(), w[1].isoformat()] if w else None}

    try:
        if slices == 1:
            def on_batch(_sid: int, read: int, _slow: int) -> None:
                if progress:
                    progress(read, es_count)
            return [_export_slice({**job(0), "on_batch": on_batch})]

        ctx = mp.get_context("spawn")  # fork is not safe in a multi-threaded process
        with ctx.Manager() as manager:
            q = manager.Queue()
            pool = ctx.Pool(processes=slices, initializer=_slice_worker_init,
                            initargs=(logging.getLogger().getEffectiveLevel(),))
            try:
                pending: list = []

                def launch() -> None:
                    cap = max(1, slice_limit()) if slice_limit else slices
                    while len(pending) < slices and sum(not r.ready() for r in pending) < cap:
                        pending.append(pool.apply_async(_export_slice_safe,
                                                        ({**job(len(pending)), "progress_q": q},)))

                launch()
                done_by_slice = [0] * slices
                last = 0.0
                pids = _pool_pids(pool)
                while len(pending) < slices or not all(r.ready() for r in pending):
                    if _pool_lost_worker(pool, pids):
                        # A dead slice (e.g. memory limit/OOM) never returns a result; Pool starts a replacement
                        # but does not rerun the job. Waiting would hang the job forever.
                        raise SliceLost(_("slice process ended unexpectedly (possibly memory limit/OOM)"))
                    try:
                        sid, read, _slow = q.get(timeout=1)
                        done_by_slice[sid] = read
                    except queue.Empty:
                        pass
                    if any(r.ready() and not r.successful() for r in pending):
                        break  # a slice failed: do not start the rest, the error is raised below
                    launch()
                    now = time.monotonic()
                    if progress and now - last >= 1:
                        last = now
                        progress(sum(done_by_slice), es_count)  # TaskAborted may be raised here
                for r in pending:
                    if r.ready() and not r.successful():
                        r.get()  # the failed slice's error (without waiting for the others)
                results = [r.get() for r in pending]  # raised here if a slice failed
                pool.close()
                return results
            except BaseException:
                pool.terminate()
                raise
            finally:
                pool.join()
    finally:
        close_pit(es, pit_id)


def export_day(tenant: TenantConfig, source: SourceConfig, day: dt.date, *,
               force: bool = False, zstd_level: int = 9,
               progress: Callable[[int, int], None] | None = None,
               slice_limit: Callable[[], int] | None = None) -> ExportResult:
    today = dt.datetime.now(dt.timezone.utc).date()
    if day >= today:
        raise ValueError(_("{day} is not a complete day yet (UTC); only past days are archived", day=day))

    existing = catalog.get_job(tenant.id, source.name, day)
    if existing and existing.get("locked_until") and existing["locked_until"] > dt.datetime.now(dt.timezone.utc):
        return ExportResult(day=day, status=existing["status"], es_count=existing["es_count"] or 0,
                            rows=existing["rows_written"] or 0, bytes=existing["bytes_written"] or 0,
                            skipped=True, error=_("day is locked (WORM, until {until:%Y-%m-%d})", until=existing["locked_until"]))
    if existing and existing["status"] in ("verified", "empty") and not force:
        return ExportResult(day=day, status=existing["status"], es_count=existing["es_count"] or 0,
                            rows=existing["rows_written"] or 0, bytes=existing["bytes_written"] or 0,
                            skipped=True)

    mapping = resolve_mapping(source.profile, source.fields)
    es = make_client(source)
    s3 = storage.open_fs(tenant.storage)
    storage.ensure_bucket(s3, tenant.storage, object_lock=tenant.retention.lock != "none")
    remote_dir = storage.day_dir(tenant.storage, source.name, day)
    manifest_path = storage.manifest_path(tenant.storage, source.name, day)

    job_id = catalog.start_job(tenant.id, source.name, day)
    try:
        # On a rerun old/partial files are cleaned up; the operation is idempotent.
        # In a versioned (Object Lock) bucket old versions are deleted too, otherwise no space is freed.
        storage.purge(tenant.storage, remote_dir + "/")

        es_count = count_day(es, source, day)
        es_bytes = estimate_es_bytes(es, source, day) if es_count else 0
        if es_count:
            from .restore import save_day_index_meta
            try:  # to recreate the index with the same mapping on restore (also tried before deletion)
                save_day_index_meta(es, tenant, source, day)
            except Exception as exc:
                log.warning("could not write index mapping to the archive: %s", exc)
        started = time.monotonic()
        parts = _read_day(tenant, source, day, es, zstd_level, es_count, progress, slice_limit) if es_count else []
        files = sorted((f for p in parts for f in p["files"]), key=lambda f: f["name"])
        slowdowns = sum(p["slowdowns"] for p in parts)
        rows = sum(f["rows"] for f in files)
        total_bytes = sum(f["bytes"] for f in files)

        manifest = {
            "es2arc_version": __version__,
            "schema_version": SCHEMA_VERSION,
            "tenant": tenant.id,
            "source": source.name,
            "day": day.isoformat(),
            "timezone": "UTC",
            "es": {"url": source.url, "indices": source.indices,
                   "timestamp_field": source.timestamp_field, "query": day_query(source, day),
                   "slices": [p["window"] for p in parts] if len(parts) > 1 else len(parts),
                   "slowdowns": slowdowns,
                   "final_batch_size": min((p["batch_size"] for p in parts), default=source.batch_size),
                   "final_throttle_ms": max((p["throttle_ms"] for p in parts), default=source.throttle_ms),
                   "page_byte_shrinks": sum(p.get("byte_shrinks", 0) for p in parts),
                   "largest_page_mb": max((p.get("largest_page", 0) for p in parts), default=0) >> 20,
                   "read_seconds": round(time.monotonic() - started, 1), "bytes_est": es_bytes},
            "mapping": {"profile": source.profile, "fields": mapping},
            "es_count": es_count,
            "generation": 0,
            "compression": {"codec": "zstd", "level": zstd_level},
            "sort_by": source.sort_by,
            "blobs": blob_section(source, export_noter(source),
                                  _merge_blob_stats([p["blob_stats"] for p in parts])),
            "rows": rows,
            "bytes": total_bytes,
            "files": [{k: f[k] for k in ("name", "rows", "bytes", "sha256", "min_ts", "max_ts")}
                      for f in files],
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        storage.write_json(s3, manifest_path, manifest)

        if rows != es_count:
            raise RuntimeError(_("record count mismatch: ES={es}, archive={archive}", es=es_count, archive=rows))

        catalog.finish_job(job_id, status="written", es_count=es_count, rows_written=rows,
                           bytes_written=total_bytes, manifest_path=manifest_path, files=files)
        catalog.set_job_es_bytes(job_id, es_bytes)

        problems = verify_day(tenant, source, day, s3=s3)
        if problems:
            raise RuntimeError(_("verification failed: {problems}", problems="; ".join(problems)))
        status = "verified" if es_count else "empty"
        catalog.set_job_status(job_id, status)
        return ExportResult(day=day, status=status, es_count=es_count, rows=rows,
                            bytes=total_bytes, files=len(files), slowdowns=slowdowns)
    except Exception as exc:
        log.exception("export failed: %s/%s %s", tenant.id, source.name, day)
        catalog.set_job_status(job_id, "failed", error=str(exc))
        return ExportResult(day=day, status="failed", error=str(exc), memory=out_of_memory(exc))
    finally:
        es.close()
