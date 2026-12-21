"""Resource usage of the processes: long-term samples to spot slow problems such as memory leaks.

Each es2arc container (web, scheduler, workers) reads its own cgroup every 5 minutes and writes it
to the catalog. The cgroup covers the whole container, including child processes started for export/compaction.
The memory trend is computed from "anon" memory (the processes' own memory, excluding the disk cache).
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from pathlib import Path

from . import catalog

log = logging.getLogger(__name__)

CGROUP = Path("/sys/fs/cgroup")
SAMPLE_SECONDS = 300
KEEP_DAYS = 90

ROLES = ("web", "scheduler", "worker:export", "worker:recompact")


def read_cgroup() -> tuple[int, int | None, int] | None:
    """(memory, anon memory, total CPU microseconds), or None without cgroup v2 (e.g. development on Windows)."""
    try:
        mem = int((CGROUP / "memory.current").read_text())
        stat = dict(line.split() for line in (CGROUP / "memory.stat").read_text().splitlines())
        cpu = dict(line.split() for line in (CGROUP / "cpu.stat").read_text().splitlines())
        return mem, int(stat["anon"]) if "anon" in stat else None, int(cpu["usage_usec"])
    except (OSError, ValueError, KeyError):
        return None


def start_sampler(role: str) -> None:
    """Starts sampling in the background; does nothing if the cgroup cannot be read."""
    if read_cgroup() is None:
        log.info("resource sampling disabled (no cgroup v2)")
        return
    threading.Thread(target=_loop, args=(role,), daemon=True, name="resource-sampler").start()


def _loop(role: str) -> None:
    host = socket.gethostname()
    prev = None
    n = 0
    time.sleep(10)
    while True:
        sample = read_cgroup()
        now = time.monotonic()
        if sample:
            mem, anon, usec = sample
            if prev:
                # Percent of one core (8 fully busy cores = 800%)
                cpu = (usec - prev[1]) / ((now - prev[0]) * 1e6) * 100
                try:
                    with catalog.connect() as conn:
                        conn.execute("INSERT INTO resource_samples (role, host, mem_bytes, anon_bytes, cpu_pct) "
                                     "VALUES (%s, %s, %s, %s, %s)", (role, host, mem, anon, round(cpu, 2)))
                        if n % 288 == 0:  # once a day, delete old samples
                            conn.execute("DELETE FROM resource_samples WHERE at < now() - make_interval(days => %s)",
                                         (KEEP_DAYS,))
                    n += 1
                except Exception as exc:  # if the database is temporarily unavailable, the sample is skipped
                    log.warning("could not write resource sample: %s", str(exc).splitlines()[0])
            prev = (now, usec)
        time.sleep(SAMPLE_SECONDS if prev else 10)


def series(days: int) -> dict:
    """Hourly averages and the memory trend (MB/day) for each role's current container."""
    with catalog.connect() as conn:
        points = conn.execute(
            """
            SELECT date_trunc('hour', at) AS at, role,
                   avg(coalesce(anon_bytes, mem_bytes))::bigint AS anon, max(mem_bytes) AS mem_max,
                   round(avg(cpu_pct)::numeric, 1)::float AS cpu, round(max(cpu_pct)::numeric, 1)::float AS cpu_max
              FROM resource_samples WHERE at >= now() - make_interval(days => %s)
             GROUP BY 1, 2 ORDER BY 1, 2
            """,
            (days,),
        ).fetchall()
        # Memory resets when a container is recreated; the trend uses only the latest container's samples
        trends = conn.execute(
            """
            WITH cur AS (SELECT DISTINCT ON (role) role, host FROM resource_samples ORDER BY role, at DESC)
            SELECT s.role, count(*) AS samples, min(s.at) AS since,
                   regr_slope(coalesce(s.anon_bytes, s.mem_bytes), extract(epoch FROM s.at)) * 86400 AS bytes_per_day,
                   (array_agg(coalesce(s.anon_bytes, s.mem_bytes) ORDER BY s.at DESC))[1] AS last_bytes
              FROM resource_samples s JOIN cur ON cur.role = s.role AND cur.host = s.host
             GROUP BY s.role
            """
        ).fetchall()
    return {"points": points, "trends": trends, "sample_seconds": SAMPLE_SECONDS}
