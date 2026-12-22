"""Nightly automatic archiving and the "about to be deleted from ES" warning.

Rules (when the source's `schedule` setting is on):
- New exports start only inside the window (e.g. 01:00-06:00, in the source's time zone).
- One export at a time per ES (url): if an export is queued / running, no new one is added.
- Order: yesterday first; if yesterday is archived, the oldest unarchived day still in ES (first pass).
- Each exported day is then recompacted (+ locked if WORM is on).
- A day that failed in the last 12 hours is not retried immediately (no endless loop).
- A scheduled export that has not started when the window ends is cancelled (see tasks.py).

Deletion warning: ES deletes a day on `day + es_days` (ILM). Every unverified day with fewer
than 7 days left until that date is a warning.
"""

from __future__ import annotations

import datetime as dt
import logging
import time
from zoneinfo import ZoneInfo

from . import catalog, es_load, tasks
from .config import ScheduleConfig

log = logging.getLogger(__name__)

SCHEDULER = "zamanlayıcı"
# expired: day deleted from the archive after its retention ended; not re-exported even if still in ES
DONE = ("verified", "empty", "expired")
RETRY_AFTER = dt.timedelta(hours=12)
# To avoid exporting a half-deleted day while ILM is deleting its indices, start 1 day after
# the oldest day in ES.
SAFETY_DAYS = 1
WARN_DAYS = 7
# Small days are batched into one task (a separate task per day + tick wait left ES idle).
# Total ES records stay within BATCH_ROWS and day count within BATCH_DAYS; the first day is always taken.
BATCH_ROWS = 2_000_000
BATCH_DAYS = 50
# ES load is sampled at most this often (even if the scheduler tick runs more often)
LOAD_SAMPLE_SECONDS = 55
# Backpressure: once this many recompact days pile up in the queue, the scheduler stops exporting
# past days and exports only yesterday (a day stays without WORM until recompact finishes and locks it;
# while export was faster than recompact, the number of unlocked days grew without bound). Sources that
# turn documents into notes during export (blobs.when=export) are exempt since they are written in final
# form in a single pass: their recompact is only lock + search index.
RECOMPACT_BACKLOG_LIMIT = 300
_backpressure = False


def single_pass(source) -> bool:
    """Does the export write the day in final form (recompact will only lock and index)?"""
    return source.blobs.mode != "note" or source.blobs.when == "export"


def export_level(source) -> int:
    """In single-pass mode export writes directly at the recompact level; otherwise the fast level (9)."""
    return source.recompact_level if single_pass(source) else 9


def recompact_backlog() -> int:
    with catalog.connect() as conn:
        return conn.execute("SELECT count(*) AS n FROM tasks WHERE kind='recompact' AND status='queued'"
                            " AND NOT coalesce((options->>'light')::boolean, false)").fetchone()["n"]


def _hm(s: str) -> dt.time:
    h, m = s.split(":")
    return dt.time(int(h), int(m))


def _window(now: dt.datetime, sched: ScheduleConfig) -> tuple[str, str]:
    """That day's window: the weekend window on Saturday/Sunday, if one is defined."""
    local = now.astimezone(ZoneInfo(sched.timezone))
    if local.weekday() >= 5 and sched.weekend_start and sched.weekend_end:
        return sched.weekend_start, sched.weekend_end
    return sched.window_start, sched.window_end


def _in_range(local: dt.time, ws: str, we: str) -> bool:
    start, end = _hm(ws), _hm(we)
    if start <= end:
        return start <= local < end
    return local >= start or local < end  # window crossing midnight (e.g. 22:00-04:00)


def in_window(now: dt.datetime, sched: ScheduleConfig) -> bool:
    local = now.astimezone(ZoneInfo(sched.timezone)).time()
    return _in_range(local, *_window(now, sched))


def in_peak(now: dt.datetime, sched: ScheduleConfig) -> bool:
    """Whether it is weekday business hours (if defined)."""
    if not (sched.peak_start and sched.peak_end):
        return False
    local = now.astimezone(ZoneInfo(sched.timezone))
    return local.weekday() < 5 and _in_range(local.time(), sched.peak_start, sched.peak_end)


def window_end(now: dt.datetime, sched: ScheduleConfig) -> dt.datetime:
    """End time of the current window (UTC)."""
    tz = ZoneInfo(sched.timezone)
    local = now.astimezone(tz)
    end = dt.datetime.combine(local.date(), _hm(_window(now, sched)[1]), tzinfo=tz)
    if end <= local:
        end += dt.timedelta(days=1)
    return end.astimezone(dt.timezone.utc)


def candidate_days(today: dt.date, es_days: int) -> list[dt.date]:
    """In priority order: yesterday, then forward from the oldest day still in ES."""
    yesterday = today - dt.timedelta(days=1)
    oldest = today - dt.timedelta(days=es_days - SAFETY_DAYS)
    backfill = [oldest + dt.timedelta(days=i) for i in range((yesterday - oldest).days)]
    return [yesterday, *backfill]


def es_day_counts(tenant_id: str, source_name: str) -> dict[dt.date, int]:
    """Daily record counts from the ES maintenance cache (only days with data)."""
    with catalog.connect() as conn:
        rows = conn.execute("SELECT days FROM es_indices WHERE tenant_id=%s AND source_name=%s",
                            (tenant_id, source_name)).fetchall()
    counts: dict[dt.date, int] = {}
    for r in rows:
        for d, n in (r["days"] or {}).items():
            if n:
                day = dt.date.fromisoformat(d)
                counts[day] = counts.get(day, 0) + n
    return counts


def es_data_days(tenant_id: str, source_name: str) -> list[dt.date]:
    """Days with data in ES according to the ES maintenance cache (oldest first)."""
    return sorted(es_day_counts(tenant_id, source_name))


def _eligible(job: dict | None, now: dt.datetime) -> bool:
    if not job:
        return True
    if job["status"] in DONE or job["status"] in ("running", "written"):
        return False
    if job["status"] == "failed" and job.get("finished_at") and now - job["finished_at"] < RETRY_AFTER:
        return False
    return True


def next_day(today: dt.date, es_days: int, jobs: dict[dt.date, dict], now: dt.datetime,
             candidates: list[dt.date] | None = None) -> dt.date | None:
    for day in candidates if candidates is not None else candidate_days(today, es_days):
        if _eligible(jobs.get(day), now):
            return day
    return None


def batch_days(first: dt.date, candidates: list[dt.date], jobs: dict[dt.date, dict], now: dt.datetime,
               counts: dict[dt.date, int], yesterday: dt.date) -> list[dt.date]:
    """Eligible days starting with `first`, in candidate order, whose total stays within BATCH_ROWS.
    Yesterday goes alone (the night's main job); days with unknown counts are not batched. The span
    does not exceed tasks.MAX_DAYS."""
    days = [first]
    if first == yesterday or first not in counts:
        return days
    total = counts[first]
    for d in candidates[candidates.index(first) + 1:]:
        if len(days) >= BATCH_DAYS:
            break
        if d == yesterday or d in days or not _eligible(jobs.get(d), now) or d not in counts:
            continue
        if total + counts[d] > BATCH_ROWS:
            break
        if (max(days + [d]) - min(days + [d])).days >= tasks.MAX_DAYS:
            break
        days.append(d)
        total += counts[d]
    return sorted(days)


def _last_exports() -> dict[tuple[str, str], dt.datetime]:
    """Creation time of the last export task per source (to share ES turns fairly)."""
    with catalog.connect() as conn:
        rows = conn.execute(
            "SELECT tenant_id, source_name, max(created_at) AS at FROM tasks WHERE kind='export' GROUP BY 1, 2"
        ).fetchall()
    return {(r["tenant_id"], r["source_name"]): r["at"] for r in rows}


def _active_exports() -> list[dict]:
    with catalog.connect() as conn:
        return conn.execute(
            "SELECT tenant_id, source_name FROM tasks WHERE kind='export' AND status IN ('queued','running','paused')"
        ).fetchall()


def _load_states(tenants: dict, now: dt.datetime) -> dict[str, dict]:
    """Samples the ES clusters of scheduled sources, updates their load state and saves it."""
    urls: dict[str, object] = {}
    for tenant in tenants.values():
        for source in tenant.sources:
            if source.schedule.enabled:
                urls.setdefault(source.url, source)
    prev = _setting(es_load.SETTING)
    # The tick runs every few seconds; no need to sample ES on every tick
    if urls and all(url in prev and prev[url].get("at")
                    and (now - dt.datetime.fromisoformat(prev[url]["at"])).total_seconds() < LOAD_SAMPLE_SECONDS
                    for url in urls):
        return prev
    states = {}
    for url, source in urls.items():
        try:
            s = es_load.sample(source)
        except Exception as exc:
            s = {"status": "unreachable", "error": str(exc)[:200]}
        old = prev.get(url) or {}
        states[url] = new = es_load.decide(old, s, now)
        if (old.get("cap"), old.get("block")) != (new["cap"], new["block"]):
            log.warning("scheduler: %s load state: %s -> at most %s slices%s", url, new["reason"],
                        new["cap"] or "unlimited", ", no new exports" if new["block"] else "")
    _set_setting(es_load.SETTING, states)
    return states


def tick(now: dt.datetime | None = None) -> list[int]:
    """One tick: queues an export task for each eligible source; returns the ids of the added tasks."""
    now = now or dt.datetime.now(dt.timezone.utc)
    today = now.date()
    if tasks.global_pause_state().get("paused"):
        return []
    active = _active_exports()
    busy_urls: set[str] = set()
    tenants = {t["id"]: catalog.get_tenant(t["id"]) for t in catalog.list_tenants()}
    for a in active:
        t = tenants.get(a["tenant_id"])
        try:
            busy_urls.add(t.source(a["source_name"]).url if t else "")
        except KeyError:
            pass
    loads = _load_states(tenants, now)
    global _backpressure
    backlog = recompact_backlog()
    pressure = backlog >= RECOMPACT_BACKLOG_LIMIT
    if pressure != _backpressure:
        _backpressure = pressure
        log.warning("scheduler: recompact queue %d days; %s", backlog,
                    "export of past days paused (yesterday only)" if pressure else "export of past days continues")

    # Only one export per ES at a time. First find each source's next day, then pick one per ES:
    # sources missing yesterday first, then the one that has gone longest without an export. A fixed
    # list order starved later sources (not even yesterday was exported until the first one caught up).
    plans: dict[str, list[tuple]] = {}
    for tenant in tenants.values():
        for source in tenant.sources:
            sched = source.schedule
            if not sched.enabled or not in_window(now, sched) or source.url in busy_urls:
                continue
            load = loads.get(source.url) or {}
            if load.get("block"):
                continue
            first = today - dt.timedelta(days=tenant.retention.es_days)
            yesterday = today - dt.timedelta(days=1)
            candidates = None
            counts: dict[dt.date, int] = {}
            if sched.backfill_all:
                counts = es_day_counts(tenant.id, source.name)
                old = [d for d in sorted(counts) if d < yesterday]
                if old:  # no cache yet (not computed): fall back to the last es_days
                    candidates = [yesterday, *old]
                    first = min(first, old[0])
            jobs = {j["day"]: j for j in catalog.jobs_between(tenant.id, source.name, first, today)}
            if pressure and not single_pass(source):
                candidates = [yesterday]
            day = next_day(today, tenant.retention.es_days, jobs, now, candidates)
            if day is None:
                continue
            days = batch_days(day, candidates, jobs, now, counts, yesterday) if candidates else [day]
            plans.setdefault(source.url, []).append((tenant, source, load, days, yesterday))

    last = _last_exports() if plans else {}
    never = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    created = []
    for url, options in plans.items():
        tenant, source, load, days, yesterday = min(
            options, key=lambda o: (o[3][0] != o[4], last.get((o[0].id, o[1].name)) or never))
        sched = source.schedule
        opts = {"force": False, "zstd_level": export_level(source), "then": ["recompact"],
                "scheduled": True, "not_after": window_end(now, sched).isoformat()}
        peak_cap = sched.peak_slices if in_peak(now, sched) else None
        caps = [c for c in (peak_cap, load.get("cap")) if c]
        if caps and min(caps) < source.parallel_slices:
            opts["max_slices"] = min(caps)
            after = min(c for c in (load.get("cap"), source.parallel_slices) if c)
            if peak_cap and after > opts["max_slices"]:
                # A task opened during business hours can grow to the night slice count when they end
                # (otherwise it stayed at one slice all night without a big day).
                opts["after_peak_slices"] = after
        if len(days) > 1:
            opts["days"] = [d.isoformat() for d in days]
        task_id = tasks.create_task("export", tenant.id, source.name, days[0], days[-1], opts, SCHEDULER)
        created.append(task_id)
        if len(days) > 1:
            log.info("scheduler: %s/%s export of %d days (%s..%s) queued (task %s)", tenant.id,
                     source.name, len(days), days[0], days[-1], task_id)
        else:
            log.warning("scheduler: %s/%s export of %s queued (task %s)", tenant.id, source.name, days[0], task_id)
    return created


_COUNT_CACHE: dict[tuple, tuple[float, dict | None]] = {}
COUNT_CACHE_SECONDS = 3600


def _es_counts(source, first: dt.date, last: dt.date) -> dict[dt.date, int] | None:
    """Daily record counts in ES (cached for 1 hour). None if ES is unreachable."""
    from .es_source import daily_counts, make_client

    key = (source.url, source.indices, source.timestamp_field, first, last)
    hit = _COUNT_CACHE.get(key)
    if hit and time.monotonic() - hit[0] < COUNT_CACHE_SECONDS:
        return hit[1]
    try:
        es = make_client(source)
        try:
            counts = daily_counts(es, source, first, last)
        finally:
            es.close()
    except Exception as exc:
        log.warning("could not get ES counts for the warning (%s): %s", source.name, exc)
        counts = None
    _COUNT_CACHE[key] = (time.monotonic(), counts)
    return counts


def _es_oldest(source) -> dt.date | None:
    """Day of the oldest record in ES (cached for 1 hour). None if unavailable (the warning is still shown)."""
    from .es_source import make_client, oldest_day

    key = ("oldest", source.url, source.indices, source.timestamp_field)
    hit = _COUNT_CACHE.get(key)
    if hit and time.monotonic() - hit[0] < COUNT_CACHE_SECONDS:
        return hit[1]
    try:
        es = make_client(source)
        try:
            day = oldest_day(es, source)
        finally:
            es.close()
        if not isinstance(day, dt.date):
            day = None
    except Exception as exc:
        log.warning("could not get the oldest day in ES for the warning (%s): %s", source.name, exc)
        day = None
    _COUNT_CACHE[key] = (time.monotonic(), day)
    return day


def _setting(key: str) -> dict:
    with catalog.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=%s", (key,)).fetchone()
    return row["value"] if row else {}


def _set_setting(key: str, value: dict) -> None:
    from psycopg.types.json import Jsonb
    with catalog.connect() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at, updated_by) VALUES (%s, %s, now(), %s)
            ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now(), updated_by=EXCLUDED.updated_by
            """,
            (key, Jsonb(value), SCHEDULER),
        )


def span_chunks(days: list[dt.date], max_span: int) -> list[list[dt.date]]:
    """Splits sorted days so that each part spans at most `max_span` days from first to last."""
    parts: list[list[dt.date]] = []
    for d in sorted(days):
        if parts and (d - parts[-1][0]).days + 1 <= max_span:
            parts[-1].append(d)
        else:
            parts.append([d])
    return parts


def weekly_deep_verify(now: dt.datetime | None = None) -> list[int]:
    """On Sunday inside the window, once a week: opens a deep (SHA-256) verification task for
    randomly chosen verified days of each source."""
    import random
    now = now or dt.datetime.now(dt.timezone.utc)
    created = []
    week = now.strftime("%G-W%V")
    done = _setting("deep_verify_weeks")
    for t in catalog.list_tenants():
        tenant = catalog.get_tenant(t["id"])
        for source in tenant.sources:
            sched = source.schedule
            key = f"{tenant.id}/{source.name}"
            if not (sched.enabled and sched.weekly_deep_verify) or done.get(key) == week:
                continue
            local = now.astimezone(ZoneInfo(sched.timezone))
            if local.weekday() != 6 or not in_window(now, sched):
                continue
            with catalog.connect() as conn:
                days = [r["day"] for r in conn.execute(
                    "SELECT day FROM export_jobs WHERE tenant_id=%s AND source_name=%s AND status='verified' AND rows_written > 0",
                    (tenant.id, source.name)).fetchall()]
            if days:
                sample = sorted(random.sample(days, min(sched.deep_verify_sample, len(days))))
                # A task covers at most a tasks.MAX_DAYS range; a sample spanning years is split.
                # An error in one source does not stop the others and is not retried every minute.
                try:
                    for part in span_chunks(sample, tasks.MAX_DAYS):
                        task_id = tasks.create_task("verify", tenant.id, source.name, part[0], part[-1],
                                                    {"deep": True, "days": [d.isoformat() for d in part],
                                                     "scheduled": True}, SCHEDULER)
                        created.append(task_id)
                        log.warning("scheduler: %s weekly deep verification (%d days, task %s)", key, len(part), task_id)
                except Exception:
                    log.exception("scheduler: could not open weekly deep verification task for %s", key)
            done[key] = week
            _set_setting("deep_verify_weeks", done)
    return created


# If the oldest record in ES is this many days older than the retention limit, ES is taken as not deleting that source
KEEP_MARGIN_DAYS = 7


def at_risk(today: dt.date | None = None) -> list[dict]:
    """Unarchived days with data in ES and fewer than WARN_DAYS left before ES deletes them.

    If `retention.es_deletes` is off (ES does not delete) the source is skipped; even when it is on,
    if ES holds records `KEEP_MARGIN_DAYS` days older than the retention limit, that source is not
    being deleted and is skipped. If ES is unreachable the day is still
    shown (es_count=None: could not be checked), so the risk is not missed.
    """
    today = today or dt.datetime.now(dt.timezone.utc).date()
    out = []
    for t in catalog.list_tenants():
        tenant = catalog.get_tenant(t["id"])
        if not tenant.retention.es_deletes:
            continue
        es_days = tenant.retention.es_days
        first = today - dt.timedelta(days=es_days)
        last = first + dt.timedelta(days=WARN_DAYS - 1)
        for source in tenant.sources:
            jobs = {j["day"]: j for j in catalog.jobs_between(tenant.id, source.name, first, last)}
            pending = [first + dt.timedelta(days=i) for i in range(WARN_DAYS)]
            pending = [d for d in pending if not (jobs.get(d) and jobs[d]["status"] in DONE)]
            if not pending:
                continue
            counts = _es_counts(source, first, last)
            # If ES still keeps data well past the retention period, it is not deleting this source
            # (no ILM or a longer one): the "about to be deleted" warning would be a false alarm
            if counts is not None:
                oldest = _es_oldest(source)
                if oldest is not None and oldest < first - dt.timedelta(days=KEEP_MARGIN_DAYS):
                    continue
            for day in pending:
                es_count = counts.get(day, 0) if counts is not None else None
                if es_count == 0:
                    continue  # no data for that day in ES: nothing to delete
                job = jobs.get(day)
                out.append({
                    "tenant_id": tenant.id, "source_name": source.name, "day": day,
                    "deletes_on": day + dt.timedelta(days=es_days),
                    "days_left": (day + dt.timedelta(days=es_days) - today).days,
                    "status": job["status"] if job else "missing",
                    "es_count": es_count,
                    "scheduled": source.schedule.enabled,
                })
    return out


def run_scheduler(interval_seconds: float = 5.0, once: bool = False) -> None:
    catalog.wait_ready()
    catalog.init_schema()
    from .resources import start_sampler
    start_sampler("scheduler")
    log.warning("scheduler started (every %.0f s)", interval_seconds)
    last_maintenance = float("-inf")  # not 0: monotonic() counts from boot
    while True:
        try:
            tick()
            if not tasks.global_pause_state().get("paused"):
                weekly_deep_verify()
        except Exception:
            log.exception("scheduler tick failed")
        try:
            from .backup import maybe_backup
            maybe_backup()  # one catalog backup a day
        except Exception:
            log.exception("catalog backup check failed")
        # ES maintenance hourly: index coverage is refreshed for sources archiving from the oldest day,
        # deletable indices are deleted for sources with auto-delete on
        if time.monotonic() - last_maintenance >= 3600:
            last_maintenance = time.monotonic()
            try:
                if not tasks.global_pause_state().get("paused"):
                    from .maintenance import auto_delete, refresh
                    for t in catalog.list_tenants():
                        tenant = catalog.get_tenant(t["id"])
                        for source in tenant.sources:
                            if source.schedule.enabled and source.schedule.backfill_all and not source.maintenance.auto_delete:
                                refresh(tenant, source)
                    auto_delete()
            except Exception:
                log.exception("ES maintenance tick failed")
            try:
                if not tasks.global_pause_state().get("paused"):
                    from .expire import run_daily
                    run_daily()  # once a day: archive days whose retention has ended
            except Exception:
                log.exception("could not delete expired archive days")
        if once:
            return
        time.sleep(interval_seconds)
