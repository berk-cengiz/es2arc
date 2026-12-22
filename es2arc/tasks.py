"""Background jobs: the export / recompact / verify / lock queue and the worker.

The web UI only adds jobs to the `tasks` table; the `es2arc worker` process takes them in order
with `FOR UPDATE SKIP LOCKED` (several workers can run safely). Workers can be split by job kind
(`es2arc worker --kinds export`) so that long recompaction does not hold up the ES export in the
night window. If an export job has `options.then = ["recompact"]`, a separate recompact job is
opened for each verified day.

Control (`control` column, read by the worker between days and when reporting progress):
  pause  -> stops when the current day finishes, job becomes `paused`; resume continues with the remaining days
  abort  -> the current day is interrupted (partial files are cleaned up), job becomes `paused`
  cancel -> stops when the current day finishes, job becomes `cancelled`
Resume / retry: days that finished successfully are skipped; only remaining and failed days run.

Error policy (`options`): each day is retried `retries` times (with increasing delay); if it still
fails, `on_error=continue` records it and moves to the next day, `pause` pauses the job.

"Pause all" (`settings.global_pause`): workers take no new jobs, the scheduler adds none, running
jobs become `paused (global)` when their day finishes; when lifted they go back to the queue.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import socket
import threading
import time
from typing import Any

from psycopg.types.json import Jsonb

from . import catalog
from .i18n import _, stored

log = logging.getLogger(__name__)

KINDS = ("export", "recompact", "verify", "lock", "restore", "index")
MAX_DAYS = 366
STALE_MINUTES = 10
WORKER_ALIVE_SECONDS = 60
OK_STATUSES = ("verified", "empty", "ok", "done", "locked", "skipped", "built")
DEFAULT_RETRIES = 2
# These jobs cannot see "stop now" until a file's compression finishes (it runs in C). Old files
# are not deleted before the new ones are verified, so killing the process at once does not harm
# the archive: the job is paused, the process exits, the container (restart: unless-stopped)
# restarts the worker; half-written new files are cleaned up on the next run.
HARD_ABORT_KINDS = ("recompact", "lock", "verify", "restore", "index")
HARD_ABORT_EXIT = 75
RETRY_DELAY_SECONDS = 60  # 1st retry after 1 min, 2nd after 2 min ...


class TaskAborted(Exception):
    """The user chose 'stop now'; the current day is interrupted."""


# --- creating and listing ------------------------------------------------------

def create_task(kind: str, tenant_id: str, source_name: str, date_from: dt.date, date_to: dt.date,
                options: dict[str, Any], created_by: str) -> int:
    if kind not in KINDS:
        raise ValueError(_("Invalid job kind: {kind}", kind=kind))
    if date_to < date_from:
        raise ValueError(_("End day cannot be before the start day"))
    if (date_to - date_from).days + 1 > MAX_DAYS:
        raise ValueError(_("A job can have at most {n} days", n=MAX_DAYS))
    catalog.get_tenant(tenant_id).source(source_name)  # existence check
    options = {"on_error": "continue", "retries": DEFAULT_RETRIES, **options}
    if options["on_error"] not in ("continue", "pause"):
        raise ValueError("on_error: continue | pause")
    with catalog.connect() as conn:
        row = conn.execute(
            """
            INSERT INTO tasks (kind, tenant_id, source_name, date_from, date_to, options, created_by, log)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
            """,
            (kind, tenant_id, source_name, date_from, date_to, Jsonb(options), created_by,
             Jsonb([_event("info", stored("Created by {actor}", actor=created_by))])),
        ).fetchone()
    return row["id"]


def latest_results(results: list[dict]) -> dict[str, dict]:
    """Latest result per day (a retry of the same day supersedes the earlier one)."""
    out: dict[str, dict] = {}
    for r in results or []:
        out[r["day"]] = r
    return out


def _summarize(task: dict) -> dict:
    latest = latest_results(task.get("results") or [])
    opts = task.get("options") or {}
    task["days_total"] = len(opts["days"]) if opts.get("days") else (task["date_to"] - task["date_from"]).days + 1
    task["days_ok"] = sum(1 for r in latest.values() if r["status"] in OK_STATUSES)
    task["days_failed"] = sum(1 for r in latest.values() if r["status"] == "failed")
    durations = [r["duration_s"] for r in latest.values() if r.get("duration_s") and r["status"] in OK_STATUSES]
    task["avg_day_seconds"] = sum(durations) / len(durations) if durations else None
    return task


# Filters on the jobs screen
STATUS_GROUPS = {
    "active": ("queued", "running", "paused"),
    "failed": ("failed",),
    "done": ("done", "cancelled"),
}


def list_tasks(limit: int = 100, offset: int = 0, group: str | None = None) -> list[dict]:
    statuses = list(STATUS_GROUPS[group]) if group in STATUS_GROUPS else None
    with catalog.connect() as conn:
        rows = conn.execute(
            """
            SELECT id, kind, tenant_id, source_name, date_from, date_to, options, status, progress,
                   error, control, pause_reason, created_by, created_at, started_at, finished_at,
                   heartbeat_at, results
              FROM tasks WHERE (%(st)s::text[] IS NULL OR status = ANY(%(st)s))
             ORDER BY id DESC LIMIT %(limit)s OFFSET %(offset)s
            """,
            {"st": statuses, "limit": limit, "offset": offset},
        ).fetchall()
    out = []
    for r in rows:
        r = _summarize(r)
        r.pop("results")
        out.append(r)
    return out


def active_tasks(limit: int = 6) -> tuple[list[dict], dict[str, int]]:
    """For the home page: running jobs first, then queued ones (in the order a worker takes them)."""
    with catalog.connect() as conn:
        rows = conn.execute(
            """
            SELECT id, kind, tenant_id, source_name, date_from, date_to, options, status, progress,
                   error, control, pause_reason, created_by, created_at, started_at, finished_at,
                   heartbeat_at, results
              FROM tasks WHERE status IN ('running', 'queued')
             ORDER BY status = 'running' DESC, coalesce((options->>'light')::boolean, false) DESC, id
             LIMIT %s
            """,
            (limit,),
        ).fetchall()
        counts = {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, count(*) n FROM tasks WHERE status IN ('running', 'queued') GROUP BY status").fetchall()}
    out = []
    for r in rows:
        r = _summarize(r)
        r.pop("results")
        out.append(r)
    return out, {"running": counts.get("running", 0), "queued": counts.get("queued", 0)}


def count_tasks() -> dict[str, int]:
    """Job count per filter (all + STATUS_GROUPS)."""
    with catalog.connect() as conn:
        by = {r["status"]: r["n"] for r in conn.execute("SELECT status, count(*) n FROM tasks GROUP BY status").fetchall()}
    out = {g: sum(by.get(s, 0) for s in sts) for g, sts in STATUS_GROUPS.items()}
    out["all"] = sum(by.values())
    return out


def get_task(task_id: int) -> dict | None:
    with catalog.connect() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = %s", (task_id,)).fetchone()
    return _summarize(row) if row else None


# --- control ----------------------------------------------------------------

def _event(level: str, message: str, day: str | None = None) -> dict:
    e = {"at": dt.datetime.now(dt.timezone.utc).isoformat(), "level": level, "message": message}
    if day:
        e["day"] = day
    return e


def add_log(task_id: int, level: str, message: str, day: str | None = None, conn=None) -> None:
    sql = "UPDATE tasks SET log = log || %s::jsonb WHERE id=%s"
    args = (Jsonb([_event(level, message, day)]), task_id)
    if conn is not None:
        conn.execute(sql, args)
        return
    with catalog.connect() as c:
        c.execute(sql, args)


def control(task_id: int, action: str, actor: str) -> str:
    """pause | resume | abort | cancel | retry. Returns the new status; ValueError if not allowed."""
    with catalog.connect() as conn, conn.transaction():
        row = conn.execute("SELECT status, control FROM tasks WHERE id=%s FOR UPDATE", (task_id,)).fetchone()
        if not row:
            raise KeyError(_("No such job: {id}", id=task_id))
        status = row["status"]

        def set_(sql: str, *args) -> None:
            conn.execute(f"UPDATE tasks SET {sql} WHERE id=%s", (*args, task_id))

        if action in ("pause", "abort") and status == "running":
            set_("control=%s", action)
            add_log(task_id, "warn", stored("{actor}: requested stop now", actor=actor) if action == "abort"
                    else stored("{actor}: requested pause", actor=actor), conn=conn)
            return "running"
        if action == "pause" and status == "queued":
            set_("status='paused', pause_reason='user'")
            add_log(task_id, "warn", stored("Paused by {actor}", actor=actor), conn=conn)
            return "paused"
        if action == "cancel" and status in ("queued", "paused"):
            set_("status='cancelled', finished_at=now(), control=NULL")
            add_log(task_id, "warn", stored("Cancelled by {actor}", actor=actor), conn=conn)
            return "cancelled"
        if action == "cancel" and status == "running":
            set_("control='cancel'")
            add_log(task_id, "warn", stored("{actor}: requested cancel (when the day finishes)", actor=actor), conn=conn)
            return "running"
        if action in ("resume", "retry") and status in ("paused", "failed", "cancelled", "done"):
            if action == "retry" and status == "done":
                pass  # with no failed days the job finishes at once
            set_("status='queued', control=NULL, pause_reason=NULL, error=NULL, finished_at=NULL")
            add_log(task_id, "info", stored("{actor}: retry", actor=actor) if action == "retry"
                    else stored("{actor}: resume", actor=actor), conn=conn)
            return "queued"
        raise ValueError(_("'{action}' is not possible in this state ({status})", action=action, status=status))


FINISHED = ("done", "failed", "cancelled")


def delete_task(task_id: int) -> dict:
    """Deletes the record of a finished job (does not touch archived data). Returns the deleted job's summary."""
    with catalog.connect() as conn, conn.transaction():
        row = conn.execute(
            "SELECT id, kind, tenant_id, source_name, date_from, date_to, status FROM tasks WHERE id=%s FOR UPDATE",
            (task_id,),
        ).fetchone()
        if not row:
            raise KeyError(_("No such job: {id}", id=task_id))
        if row["status"] not in FINISHED:
            raise ValueError(_("Only finished jobs can be deleted (status: {status}); cancel it first",
                               status=row["status"]))
        conn.execute("DELETE FROM tasks WHERE id=%s", (task_id,))
    return row


def duplicate(task_id: int, actor: str) -> int:
    t = get_task(task_id)
    if not t:
        raise KeyError(_("No such job: {id}", id=task_id))
    opts = {k: v for k, v in (t["options"] or {}).items() if k not in ("not_after", "scheduled")}
    return create_task(t["kind"], t["tenant_id"], t["source_name"], t["date_from"], t["date_to"], opts, actor)


# --- pause all --------------------------------------------------------------

def global_pause_state() -> dict:
    with catalog.connect() as conn:
        row = conn.execute("SELECT value, updated_at, updated_by FROM settings WHERE key='global_pause'").fetchone()
    if not row:
        return {"paused": False}
    return {**row["value"], "updated_at": row["updated_at"], "updated_by": row["updated_by"]}


def set_global_pause(paused: bool, actor: str) -> dict:
    with catalog.connect() as conn, conn.transaction():
        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at, updated_by) VALUES ('global_pause', %s, now(), %s)
            ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now(), updated_by=EXCLUDED.updated_by
            """,
            (Jsonb({"paused": paused}), actor),
        )
        if paused:
            for r in conn.execute("SELECT id FROM tasks WHERE status='running'").fetchall():
                conn.execute("UPDATE tasks SET control='pause_global' WHERE id=%s", (r["id"],))
                add_log(r["id"], "warn", stored("{actor}: pause all (stops when the day finishes)", actor=actor), conn=conn)
            for r in conn.execute("SELECT id FROM tasks WHERE status='queued'").fetchall():
                conn.execute("UPDATE tasks SET status='paused', pause_reason='global' WHERE id=%s", (r["id"],))
                add_log(r["id"], "warn", stored("{actor}: pause all", actor=actor), conn=conn)
        else:
            for r in conn.execute("SELECT id FROM tasks WHERE status='paused' AND pause_reason='global'").fetchall():
                conn.execute("UPDATE tasks SET status='queued', pause_reason=NULL, control=NULL WHERE id=%s", (r["id"],))
                add_log(r["id"], "info", stored("{actor}: resume all", actor=actor), conn=conn)
            conn.execute("UPDATE tasks SET control=NULL WHERE status='running' AND control='pause_global'")
    return global_pause_state()


# --- workers ------------------------------------------------------------------

def _register_worker(worker: str, kinds: tuple[str, ...], current: int | None = None) -> None:
    with catalog.connect() as conn:
        conn.execute(
            """
            INSERT INTO workers (id, kinds, started_at, last_seen, current_task) VALUES (%s, %s, now(), now(), %s)
            ON CONFLICT (id) DO UPDATE SET last_seen=now(), current_task=EXCLUDED.current_task
            """,
            (worker, list(kinds), current),
        )


def list_workers() -> list[dict]:
    with catalog.connect() as conn:
        # A restarted container registers with a new id; old records are deleted after an hour.
        conn.execute(
            """
            DELETE FROM workers w WHERE w.last_seen < now() - interval '1 hour'
               AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id = w.current_task AND t.status = 'running'
                                 AND t.heartbeat_at > now() - interval '1 hour')
            """
        )
        # While running a long job a worker updates the job's progress signal (heartbeat_at), not
        # its own; if the job signal is fresh the worker is alive too.
        rows = conn.execute(
            """
            SELECT w.id, w.kinds, w.started_at, w.last_seen, w.current_task, t.heartbeat_at AS task_heartbeat
              FROM workers w
              LEFT JOIN tasks t ON t.id = w.current_task AND t.status = 'running'
             ORDER BY w.id
            """
        ).fetchall()
    now = dt.datetime.now(dt.timezone.utc)
    for r in rows:
        beat = r.pop("task_heartbeat")
        r["alive"] = ((now - r["last_seen"]).total_seconds() < WORKER_ALIVE_SECONDS
                      or (beat is not None and (now - beat).total_seconds() < STALE_MINUTES * 60))
        if beat is not None and beat > r["last_seen"]:
            r["last_seen"] = beat
    return rows


def _fail_stale(conn) -> None:
    for r in conn.execute(
        """
        UPDATE tasks SET status='paused', pause_reason='stale', control=NULL, error=%s
         WHERE status='running' AND heartbeat_at < now() - make_interval(mins => %s) RETURNING id
        """,
        (stored('Worker not responding (the process may have stopped); "resume" continues with the remaining days'),
         STALE_MINUTES),
    ).fetchall():
        add_log(r["id"], "error", stored("Worker not responding; job paused"), conn=conn)


def claim_next(worker: str, kinds: tuple[str, ...] = KINDS) -> dict | None:
    with catalog.connect() as conn, conn.transaction():
        _fail_stale(conn)
        paused = conn.execute("SELECT value FROM settings WHERE key='global_pause'").fetchone()
        if paused and paused["value"].get("paused"):
            return None
        row = conn.execute(
            """
            SELECT * FROM tasks WHERE status='queued' AND kind = ANY(%s)
             ORDER BY coalesce((options->>'light')::boolean, false) DESC, id LIMIT 1 FOR UPDATE SKIP LOCKED
            """,
            (list(kinds),),
        ).fetchone()
        if not row:
            return None
        conn.execute(
            """
            UPDATE tasks SET status='running', started_at=coalesce(started_at, now()), heartbeat_at=now(),
                   control=NULL, progress=%s WHERE id=%s
            """,
            (Jsonb({"worker": worker}), row["id"]),
        )
        add_log(row["id"], "info", _("Picked up by {worker}", worker=worker), conn=conn)
        return row


def _heartbeat(task_id: int, progress: dict) -> str | None:
    """Writes progress; returns the pending control command (pause/abort/cancel/pause_global)."""
    with catalog.connect() as conn:
        row = conn.execute(
            "UPDATE tasks SET progress=%s, heartbeat_at=now() WHERE id=%s RETURNING control",
            (Jsonb(progress), task_id),
        ).fetchone()
    return row["control"] if row else None


def _append_result(task_id: int, result: dict) -> None:
    with catalog.connect() as conn:
        conn.execute("UPDATE tasks SET results = results || %s::jsonb WHERE id=%s",
                     (Jsonb([result]), task_id))


def _finish(task_id: int, status: str, error: str | None = None, pause_reason: str | None = None) -> None:
    with catalog.connect() as conn:
        conn.execute(
            """
            UPDATE tasks SET status=%s, error=%s, control=NULL, pause_reason=%s,
                   finished_at = CASE WHEN %s IN ('done','failed','cancelled') THEN now() ELSE NULL END
             WHERE id=%s
            """,
            (status, error, pause_reason, status, task_id),
        )


# --- running ------------------------------------------------------------------

def peak_slice_limit(opts: dict, source):
    """Concurrent slice limit for a job opened in business hours: max_slices during them, after_peak_slices afterwards."""
    if not opts.get("after_peak_slices") or not opts.get("max_slices"):
        return None
    from . import scheduler
    peak, after = int(opts["max_slices"]), int(opts["after_peak_slices"])
    return lambda: peak if scheduler.in_peak(dt.datetime.now(dt.timezone.utc), source.schedule) else after


def start_batch(task: dict, source, day: dt.date) -> int:
    """Export batch to start the day with: the configured size, or the smaller one an earlier attempt
    at this day left after running out of memory (in this job or an earlier one), so a day that keeps
    failing is not read again and again at the size that failed."""
    if task["kind"] != "export":
        return source.batch_size
    with catalog.connect() as conn:
        row = conn.execute(
            """
            SELECT x.r FROM tasks t, jsonb_array_elements(t.results) WITH ORDINALITY AS x(r, n)
             WHERE t.kind = 'export' AND t.tenant_id = %s AND t.source_name = %s AND x.r->>'day' = %s
             ORDER BY t.id DESC, x.n DESC LIMIT 1
            """, (task["tenant_id"], source.name, day.isoformat())).fetchone()
    last = row["r"] if row else None
    if last and last.get("status") == "failed" and last.get("next_batch"):
        return max(1, min(source.batch_size, int(last["next_batch"])))
    return source.batch_size


def _run_day(task: dict, tenant, source, day: dt.date, on_progress) -> dict:
    opts = task["options"] or {}
    if task["kind"] == "export":
        from .exporter import export_day
        r = export_day(tenant, source, day, force=bool(opts.get("force")),
                       zstd_level=int(opts.get("zstd_level", 9)),
                       progress=lambda done, total: on_progress(_("{done:,}/{total:,} records", done=done, total=total), done, total),
                       slice_limit=peak_slice_limit(opts, source))
        if r.status == "verified" and not r.skipped and "recompact" in (opts.get("then") or []):
            # Single pass (the day is already at the final level and documents are noted): recompact
            # only locks and indexes; it jumps the queue so the day does not wait unlocked behind heavy jobs.
            light = (int(opts.get("zstd_level", 9)) == source.recompact_level
                     and (source.blobs.mode != "note" or source.blobs.when == "export"))
            follow = create_task("recompact", tenant.id, source.name, day, day,
                                 {"force": False, "zstd_level": None, "workers": opts.get("workers"),  # None: the source's recompact_workers setting
                                  "light": light,
                                  "on_error": opts.get("on_error", "continue"),
                                  "retries": opts.get("retries", DEFAULT_RETRIES)},
                                 task["created_by"])
        else:
            follow = None
        out = {"day": day.isoformat(), "status": r.status, "rows": r.rows, "bytes": r.bytes,
               "skipped": r.skipped, "slowdowns": r.slowdowns, "error": r.error,
               "followup_task": follow}
        if r.memory:
            out["memory"] = True
        return out
    if task["kind"] == "recompact":
        from .recompact import recompact_day
        r = recompact_day(tenant, source, day, zstd_level=opts.get("zstd_level") or source.recompact_level,
                          workers=int(opts.get("workers") or source.recompact_workers), force=bool(opts.get("force")),
                          progress=lambda done, total: on_progress(_("{done}/{total} files", done=done, total=total), done, total))
        # Files are now final: build the search index (an error does not break the day; a day without an index is scanned fully)
        idx = None
        if r.status in ("done", "skipped"):
            from .searchindex import build_day
            on_progress(_("search index"))
            # A progress signal is required: on a big day the index can take over 10 minutes; a job
            # without a signal is paused as "worker not responding"
            idx = build_day(tenant, source, day,
                            progress=lambda done, total: on_progress(_("search index {done}/{total} files", done=done, total=total),
                                                             done, total)).status
        return {"day": day.isoformat(), "status": r.status, "bytes_before": r.bytes_before,
                "bytes": r.bytes_after, "blobs_noted": r.blobs_noted, "error": r.error,
                "locked_until": r.locked_until.isoformat() if r.locked_until else None,
                "search_index": idx}
    if task["kind"] == "restore":
        from .restore import restore_day
        r = restore_day(tenant, source, day, target=opts.get("target"), index_prefix=opts.get("index_prefix") or "",
                        progress=lambda done, total: on_progress(_("{done:,}/{total:,} documents", done=done, total=total), done, total))
        return {"day": day.isoformat(), "status": r.status, "created": r.created, "existed": r.existed,
                "failed": r.failed, "indices": r.indices, "warnings": r.warnings, "error": r.error}
    if task["kind"] == "index":
        from .searchindex import build_day
        r = build_day(tenant, source, day, force=bool(opts.get("force")), workers=opts.get("workers"),
                      progress=lambda done, total: on_progress(_("{done}/{total} files", done=done, total=total),
                                                               done, total))
        return {"day": day.isoformat(), "status": r.status, "terms": r.terms, "bytes": r.bytes,
                "seconds": round(r.seconds, 1), "error": r.error}
    if task["kind"] == "lock":
        from .lock import lock_day
        r = lock_day(tenant, source, day)
        return {"day": day.isoformat(), "status": r.status, "error": r.error,
                "locked_until": r.until.isoformat() if r.until else None}
    from .verify import verify_day
    problems = verify_day(tenant, source, day, deep=bool(opts.get("deep")))
    job = catalog.get_job(tenant.id, source.name, day)
    if problems and job:
        catalog.set_job_status(job["id"], "failed", error="; ".join(problems))
    return {"day": day.isoformat(), "status": "failed" if problems else "ok",
            "error": "; ".join(problems) or None}


def _stop_requested(cmd: str | None) -> bool:
    return cmd in ("pause", "abort", "cancel", "pause_global")


def _apply_stop(task_id: int, cmd: str) -> None:
    if cmd == "cancel":
        _finish(task_id, "cancelled")
        add_log(task_id, "warn", _("Job cancelled"))
    else:
        reason = "global" if cmd == "pause_global" else "user"
        _finish(task_id, "paused", pause_reason=reason)
        add_log(task_id, "warn", _("Job paused (pause all)") if reason == "global" else _("Job paused"))


def _wait(task_id: int, seconds: float, base: dict) -> str | None:
    """Retry wait; returns a control command that arrives meanwhile."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        cmd = _heartbeat(task_id, {**base, "message": _("retrying in {seconds} s", seconds=int(end - time.monotonic()))})
        if _stop_requested(cmd):
            return cmd
        time.sleep(min(5, max(0.0, end - time.monotonic())))
    return None


def _abort_watcher(task: dict, stop: threading.Event) -> None:
    while not stop.wait(3):
        try:
            with catalog.connect() as conn:
                row = conn.execute("SELECT control, progress FROM tasks WHERE id=%s", (task["id"],)).fetchone()
        except Exception:
            continue
        if not row or row["control"] != "abort":
            continue
        day = (row["progress"] or {}).get("day")
        if day:
            _append_result(task["id"], {"day": day, "status": "aborted", "error": _("Stopped immediately")})
        _apply_stop(task["id"], "abort")
        add_log(task["id"], "warn", _("Process terminated immediately; worker restarting"), day)
        log.warning("job %s stopped immediately; worker process exiting to be restarted", task["id"])
        os._exit(HARD_ABORT_EXIT)


def run_task(task: dict) -> None:
    stop = threading.Event()
    if task["kind"] in HARD_ABORT_KINDS:
        threading.Thread(target=_abort_watcher, args=(task, stop), name="abort-watcher", daemon=True).start()
    try:
        _run_task(task)
    finally:
        stop.set()


def _run_task(task: dict) -> None:
    opts = task["options"] or {}
    not_after = opts.get("not_after")
    if not_after and dt.datetime.now(dt.timezone.utc) > dt.datetime.fromisoformat(not_after):
        # The scheduled export could not start within its window (worker was busy); do not load ES during the day.
        _finish(task["id"], "cancelled", _("Time window ended; will be rescheduled next night"))
        return
    tenant = catalog.get_tenant(task["tenant_id"])
    source = tenant.source(task["source_name"])
    if opts.get("after_peak_slices"):
        # Job opened in business hours: the day is split into the night slice count, at most
        # max_slices slices are read concurrently during business hours, the rest start afterwards.
        source = source.model_copy(update={"parallel_slices": min(source.parallel_slices,
                                                                   int(opts["after_peak_slices"]))})
    elif opts.get("max_slices"):  # scheduled export opened in business hours: fewer concurrent requests to ES
        source = source.model_copy(update={"parallel_slices": min(source.parallel_slices, int(opts["max_slices"]))})
    days = [task["date_from"] + dt.timedelta(days=i)
            for i in range((task["date_to"] - task["date_from"]).days + 1)]
    if opts.get("days"):  # sample (e.g. weekly deep verification): only these days
        days = sorted(dt.date.fromisoformat(d) for d in opts["days"])
    done_before = {d for d, r in latest_results(task.get("results") or []).items() if r["status"] in OK_STATUSES}
    retries = int(opts.get("retries", DEFAULT_RETRIES))
    on_error = opts.get("on_error", "continue")
    failed = 0

    for i, day in enumerate(days):
        if day.isoformat() in done_before:
            continue
        if i and not_after and dt.datetime.now(dt.timezone.utc) > dt.datetime.fromisoformat(not_after):
            # Batch scheduled export: the window ended, remaining days are rescheduled in the next window
            add_log(task["id"], "info", _("Time window ended; remaining {n} days in the next window", n=len(days) - i))
            break
        base = {"day": day.isoformat(), "index": i + 1, "total": len(days)}
        cmd = _heartbeat(task["id"], {**base, "message": _("starting")})
        if _stop_requested(cmd):
            _apply_stop(task["id"], cmd)
            return

        attempt = 0
        # Batch for this day: smaller than configured if an earlier attempt ran out of memory.
        batch = start_batch(task, source, day)
        if batch != source.batch_size:
            add_log(task["id"], "info", _("starting with batch {batch} (memory limit on an earlier attempt)",
                                          batch=batch), base["day"])
        while True:
            day_source = source if batch == source.batch_size else source.model_copy(update={"batch_size": batch})
            started = time.monotonic()
            day_started_at = dt.datetime.now(dt.timezone.utc).isoformat()
            last_beat = 0.0

            def on_progress(message: str, done: int | None = None, total: int | None = None) -> None:
                nonlocal last_beat
                now = time.monotonic()
                if now - last_beat < 2:
                    return
                last_beat = now
                elapsed = now - started
                rate = done / elapsed if done and elapsed > 0 else None
                c = _heartbeat(task["id"], {**base, "message": message, "done": done, "of": total,
                                            "rate": rate, "day_started_at": day_started_at, "attempt": attempt + 1})
                if c == "abort":
                    raise TaskAborted(_("Stopped immediately by the user"))

            try:
                result = _run_day(task, tenant, day_source, day, on_progress)
            except TaskAborted:
                result = {"day": day.isoformat(), "status": "aborted", "error": _("Stopped immediately")}
            except Exception as exc:
                log.exception("job %s, day %s failed", task["id"], day)
                result = {"day": day.isoformat(), "status": "failed", "error": str(exc)}
            result["duration_s"] = round(time.monotonic() - started, 1)
            result["attempt"] = attempt + 1
            if task["kind"] == "export":
                result["batch_size"] = batch
                if result["status"] == "failed" and result.get("memory") and batch > 1:
                    # The first page of a run of huge documents arrives before the page byte limit can
                    # react; a smaller batch makes that page smaller. Next days start at the configured size.
                    batch = result["next_batch"] = max(1, batch // 2)

            cmd = _heartbeat(task["id"], {**base, "message": result["status"]})
            if cmd == "abort" and result["status"] == "failed":
                # export/recompact catch TaskAborted as their own error and return "failed"
                result.update(status="aborted", error=_("Stopped immediately"))
            if result["status"] == "aborted":
                _append_result(task["id"], result)
                add_log(task["id"], "warn", _("Day interrupted; it restarts from the beginning on resume"), base["day"])
                _apply_stop(task["id"], "abort")
                return
            if result["status"] != "failed" or attempt >= retries or _stop_requested(cmd):
                break
            attempt += 1
            delay = RETRY_DELAY_SECONDS * attempt
            add_log(task["id"], "warn", _("Error: {error} — retrying in {delay} s ({attempt}/{retries})",
                                          error=result.get("error"), delay=delay, attempt=attempt, retries=retries),
                    base["day"])
            if result.get("next_batch"):
                add_log(task["id"], "warn", _("memory limit: batch {old} -> {new} for this day",
                                              old=result["batch_size"], new=batch), base["day"])
            cmd = _wait(task["id"], delay, base)
            if cmd:
                _append_result(task["id"], result)
                _apply_stop(task["id"], cmd)
                return

        _append_result(task["id"], result)
        if result["status"] == "failed":
            failed += 1
            add_log(task["id"], "error", _("Error: {error}", error=result.get("error")), base["day"])
            if on_error == "pause":
                _finish(task["id"], "paused", _("{day} failed; fix it, then 'resume' or 'retry'", day=day),
                        pause_reason="error")
                add_log(task["id"], "warn", _("Paused by the error policy"), base["day"])
                return
        else:
            add_log(task["id"], "info", _("{status} ({seconds:.0f} s)", status=result["status"], seconds=result["duration_s"]),
                    base["day"])
        if _stop_requested(cmd):
            _apply_stop(task["id"], cmd)
            return

    _heartbeat(task["id"], {"index": len(days), "total": len(days), "message": _("finished")})
    total_failed = get_task(task["id"])["days_failed"]
    _finish(task["id"], "failed" if total_failed else "done",
            _("{n} days failed", n=total_failed) if total_failed else None)
    add_log(task["id"], "error" if total_failed else "info",
            _("Finished, {n} days failed", n=total_failed) if total_failed else _("Finished"))


def run_worker(poll_seconds: float = 3.0, once: bool = False, kinds: tuple[str, ...] = KINDS) -> None:
    import psycopg
    worker = f"{socket.gethostname()}:{os.getpid()}"
    catalog.wait_ready()
    catalog.init_schema()
    from .resources import start_sampler
    start_sampler(f"worker:{kinds[0]}")
    log.warning("worker started: %s (jobs: %s)", worker, ", ".join(kinds))
    while True:
        try:
            _register_worker(worker, kinds)
            task = claim_next(worker, kinds)
        except psycopg.OperationalError as exc:
            # Database temporarily unavailable (restart etc.): wait without crashing and try again
            log.warning("database unreachable, waiting: %s", str(exc).splitlines()[0])
            catalog.wait_ready(timeout=24 * 3600)
            continue
        if task:
            log.warning("job %s taken: %s %s/%s %s..%s", task["id"], task["kind"], task["tenant_id"],
                        task["source_name"], task["date_from"], task["date_to"])
            _register_worker(worker, kinds, task["id"])
            try:
                run_task(task)
            except Exception as exc:
                log.exception("job %s failed", task["id"])
                _finish(task["id"], "failed", str(exc))
                add_log(task["id"], "error", _("Unexpected error: {error}", error=exc))
            _register_worker(worker, kinds, None)
            continue
        if once:
            return
        time.sleep(poll_seconds)
