"""Deletes archive days whose retention period has expired.

A day is deleted GRACE_DAYS after `day + archive_years` (the same date the WORM lock ends): the
day's Parquet files and manifest (all versions, to free space) and its search index file. If the
lock is still in force (e.g. extended by hand) S3 refuses and the day stays as is.

A trace stays in the catalog: the job row becomes `expired` (record / byte counts and
`expired_at` are kept), the file list and search index record are deleted, and it is written to
the activity log. An `expired` day is not exported again by the scheduler (even if it is still in ES).

Nothing is deleted if `retention.delete_expired` is off for the tenant. The scheduler runs this
once a day; at most MAX_PER_RUN days are deleted per run.
"""

from __future__ import annotations

import datetime as dt
import logging

from . import catalog, storage
from .lock import lock_until

log = logging.getLogger(__name__)

GRACE_DAYS = 30
MAX_PER_RUN = 500
SETTING = "expire_last_day"
ACTOR = "zamanlayıcı"


def expires_at(day: dt.date, years: int) -> dt.datetime:
    return lock_until(day, years) + dt.timedelta(days=GRACE_DAYS)


def _busy_sources() -> set[tuple[str, str]]:
    with catalog.connect() as conn:
        return {(r["tenant_id"], r["source_name"]) for r in conn.execute(
            "SELECT tenant_id, source_name FROM tasks WHERE status IN ('queued','running','paused')").fetchall()}


def due(now: dt.datetime, limit: int = MAX_PER_RUN) -> list[tuple]:
    """(tenant, source, job) triples due for deletion, oldest first. Sources with a job on them are skipped."""
    busy = _busy_sources()
    out = []
    for t in catalog.list_tenants():
        tenant = catalog.get_tenant(t["id"])
        ret = tenant.retention
        if not ret.delete_expired:
            continue
        # Rough upper bound in SQL, exact date in Python (29 February etc.)
        bound = (now - dt.timedelta(days=GRACE_DAYS)).date()
        try:
            bound = bound.replace(year=bound.year - ret.archive_years)
        except ValueError:
            bound = bound.replace(year=bound.year - ret.archive_years, day=28)
        with catalog.connect() as conn:
            jobs = conn.execute(
                """
                SELECT * FROM export_jobs WHERE tenant_id=%s AND status='verified' AND day <= %s
                   AND (locked_until IS NULL OR locked_until <= %s)
                 ORDER BY day, source_name
                """, (tenant.id, bound, now)).fetchall()
        for job in jobs:
            if (tenant.id, job["source_name"]) in busy or expires_at(job["day"], ret.archive_years) > now:
                continue
            try:
                source = tenant.source(job["source_name"])
            except KeyError:
                source = None  # source removed from the config; the path depends only on the name
            out.append((tenant, source, job))
    out.sort(key=lambda x: x[2]["day"])
    return out[:limit]


def expire_job(tenant, source_name: str, job: dict, actor: str = ACTOR) -> int:
    """Deletes the day's objects and marks it in the catalog; returns the number of deleted objects (versions)."""
    from .searchindex import index_path
    st = tenant.storage
    n = storage.purge(st, storage.day_dir(st, source_name, job["day"]) + "/")
    n += storage.purge(st, index_path(st, source_name, job["day"]))
    catalog.mark_expired(job["id"])
    catalog.log_activity(actor, "archive_expire", {
        "tenant": tenant.id, "source": source_name, "day": job["day"].isoformat(),
        "rows": job["rows_written"], "bytes": job["bytes_written"], "objects": n})
    return n


def run(now: dt.datetime | None = None, actor: str = ACTOR, dry_run: bool = False) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    jobs = due(now)
    res = {"due": len(jobs), "expired": 0, "bytes": 0, "failed": []}
    if dry_run:
        res["days"] = [(t.id, j["source_name"], j["day"].isoformat()) for t, _, j in jobs]
        return res
    for tenant, source, job in jobs:
        try:
            expire_job(tenant, source.name if source else job["source_name"], job, actor)
            res["expired"] += 1
            res["bytes"] += job["bytes_written"] or 0
        except Exception as exc:
            log.exception("could not delete expired day: %s/%s %s", tenant.id, job["source_name"], job["day"])
            res["failed"].append({"tenant": tenant.id, "source": job["source_name"],
                                  "day": job["day"].isoformat(), "error": str(exc)[:300]})
    if res["expired"] or res["failed"]:
        log.warning("deleted %d expired days (%d bytes), %d failed",
                    res["expired"], res["bytes"], len(res["failed"]))
    return res


def run_daily(now: dt.datetime | None = None) -> dict | None:
    """Runs once a day (UTC); None if it already ran that day."""
    from .scheduler import _set_setting, _setting
    now = now or dt.datetime.now(dt.timezone.utc)
    if _setting(SETTING).get("day") == now.date().isoformat():
        return None
    res = run(now)
    _set_setting(SETTING, {"day": now.date().isoformat(), "at": now.isoformat(),
                           "expired": res["expired"], "failed": len(res["failed"])})
    return res
