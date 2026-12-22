"""Elasticsearch 8.x reading: pages through one day of data with point-in-time + search_after."""

from __future__ import annotations

import datetime as dt
import logging
import queue
import threading
import time
from typing import Iterator

from elasticsearch import ApiError, Elasticsearch
from elasticsearch.serializer import JsonSerializer

from .config import SourceConfig
from .i18n import _

log = logging.getLogger(__name__)

# Raw size (bytes) of the last decoded ES response. Specific to the thread reading the response: a slice
# read sends requests one after another in its own thread and sizes pages accordingly (Pacer.observe).
_resp = threading.local()


def last_response_bytes() -> int | None:
    return getattr(_resp, "nbytes", None)


class ByteCountingSerializer(JsonSerializer):
    """Standard JSON serializer that records the size of the last response (byte-limited pages).

    orjson was used here before; it was dropped because of unpatched memory-safety advisories
    (2026, e.g. CVE-2026-111182/111186) on input that log writers can control."""

    def json_loads(self, data: bytes):
        _resp.nbytes = len(data)
        return super().json_loads(data)


def make_client(source: SourceConfig) -> Elasticsearch:
    auth = source.auth
    return connect_es(source.url, verify_certs=source.verify_certs, ca_certs=source.ca_certs,
                      basic=(auth.username, auth.password()) if auth.type == "basic" else None,
                      api_key=auth.api_key() if auth.type == "api_key" else None)


def connect_es(url: str, *, verify_certs: bool = True, ca_certs: str | None = None,
               basic: tuple[str | None, str | None] | None = None, api_key: str | None = None,
               request_timeout: int = 120, max_retries: int = 5) -> Elasticsearch:
    kwargs: dict = dict(
        serializer=ByteCountingSerializer(),
        request_timeout=request_timeout,
        retry_on_timeout=True,
        max_retries=max_retries,
        verify_certs=verify_certs,
    )
    if not verify_certs:
        kwargs["ssl_show_warn"] = False
    if ca_certs:
        kwargs["ca_certs"] = ca_certs
    if basic:
        kwargs["basic_auth"] = basic
    elif api_key:
        kwargs["api_key"] = api_key
    return Elasticsearch(url, **kwargs)


def day_window(day: dt.date) -> tuple[dt.datetime, dt.datetime]:
    """Day boundaries are UTC: [day 00:00Z, next day 00:00Z)."""
    start = dt.datetime.combine(day, dt.time.min, tzinfo=dt.timezone.utc)
    return start, start + dt.timedelta(days=1)


def day_query(source: SourceConfig, day: dt.date,
              window: tuple[dt.datetime, dt.datetime] | None = None) -> dict:
    """Query for the day (or a time window of the day): [start, end)."""
    start, end = window or day_window(day)
    return {
        "range": {
            source.timestamp_field: {
                "gte": start.isoformat().replace("+00:00", "Z"),
                "lt": end.isoformat().replace("+00:00", "Z"),
                "format": "strict_date_optional_time",
            }
        }
    }


class IncompleteResultError(RuntimeError):
    """ES got no response from some shards; the result may be incomplete."""


def agg(resp: dict, name: str) -> dict:
    """The `name` aggregation in the response. If no index matches the pattern, ES does not send
    `aggregations` at all; then an empty dict is returned ("no data"), not KeyError."""
    return (resp.get("aggregations") or {}).get(name) or {}


def _check_shards(resp: dict, what: str) -> None:
    # By default ES silently skips unreachable shards (e.g. returns count=0 during a restart).
    # For the archive this means a full day counted as "empty"; so it is treated as an error.
    shards = resp.get("_shards") or {}
    if shards.get("failed"):
        reasons = {f.get("reason", {}).get("type", "?") for f in shards.get("failures", [])}
        raise IncompleteResultError(
            _("{what}: {failed}/{total} shards did not respond ({reasons})", what=what,
              failed=shards["failed"], total=shards.get("total"), reasons=", ".join(sorted(reasons))))


def count_day(es: Elasticsearch, source: SourceConfig, day: dt.date) -> int:
    resp = es.count(index=source.indices, query=day_query(source, day))
    _check_shards(resp, "count")
    return int(resp["count"])


def estimate_es_bytes(es: Elasticsearch, source: SourceConfig, day: dt.date) -> int | None:
    """Estimate of the space the day takes in ES (on primary shards).

    For each index holding the day's records: record count for that day × the index's average
    document size. The relevant indices are used, not the pattern as a whole (documents in old
    indices can be of very different size).
    """
    try:
        resp = es.search(index=source.indices, size=0, track_total_hits=False, query=day_query(source, day),
                         aggs={"i": {"terms": {"field": "_index", "size": 100}}})
        per_index = {b["key"]: b["doc_count"] for b in agg(resp, "i").get("buckets", [])}
        if not per_index:
            return 0
        rows = es.cat.indices(index=",".join(per_index), h="index,docs.count,pri.store.size",
                              bytes="b", format="json")
        total = 0
        for r in rows:
            docs = int(r.get("docs.count") or 0)
            size = int(r.get("pri.store.size") or 0)
            if docs:
                total += per_index.get(r["index"], 0) * size / docs
        return int(total)
    except Exception as exc:  # an estimate; if unavailable it does not affect the export
        log.warning("could not get ES size estimate: %s", exc)
        return None


def hourly_counts(es: Elasticsearch, source: SourceConfig, day: dt.date) -> list[int]:
    """The day's record counts for each of 24 hours (to split the day evenly for parallel reads)."""
    resp = es.search(
        index=source.indices, size=0, track_total_hits=False, query=day_query(source, day),
        aggs={"h": {"date_histogram": {"field": source.timestamp_field, "fixed_interval": "1h",
                                       "time_zone": "UTC", "min_doc_count": 0}}},
    )
    _check_shards(resp, "hourly_counts")
    counts = [0] * 24
    for b in agg(resp, "h").get("buckets", []):
        hour = dt.datetime.fromisoformat(b["key_as_string"].replace("Z", "+00:00")).hour
        counts[hour] += b["doc_count"]
    return counts


def split_day(day: dt.date, counts: list[int], parts: int) -> list[tuple[dt.datetime, dt.datetime]]:
    """Splits the day into at most `parts` consecutive windows with roughly equal record counts, covering the whole day."""
    start, end = day_window(day)
    total = sum(counts)
    if parts <= 1 or total == 0:
        return [(start, end)]
    bounds, acc, target = [], 0, total / parts
    for hour in range(23):
        acc += counts[hour]
        if acc >= target * (len(bounds) + 1) and len(bounds) < parts - 1:
            bounds.append(hour + 1)
    edges = [start] + [start + dt.timedelta(hours=h) for h in bounds] + [end]
    return [(a, b) for a, b in zip(edges, edges[1:]) if a < b]


def daily_counts(es: Elasticsearch, source: SourceConfig, first: dt.date, last: dt.date) -> dict[dt.date, int]:
    """Record counts in ES for days [first, last] (UTC days; a single light aggregation query)."""
    start, _ = day_window(first)
    _, end = day_window(last)
    resp = es.search(
        index=source.indices, size=0, track_total_hits=False,
        query={"range": {source.timestamp_field: {"gte": start.isoformat(), "lt": end.isoformat()}}},
        aggs={"d": {"date_histogram": {"field": source.timestamp_field, "calendar_interval": "day",
                                       "time_zone": "UTC", "min_doc_count": 1}}},
    )
    _check_shards(resp, "daily_counts")
    return {dt.date.fromisoformat(b["key_as_string"][:10]): b["doc_count"]
            for b in agg(resp, "d").get("buckets", [])}


def oldest_day(es: Elasticsearch, source: SourceConfig) -> dt.date | None:
    """Day (UTC) of the source's oldest record in ES. None if there is no data."""
    resp = es.search(index=source.indices, size=0, track_total_hits=False,
                     aggs={"mn": {"min": {"field": source.timestamp_field}}})
    _check_shards(resp, "oldest_day")
    v = agg(resp, "mn").get("value")
    return dt.datetime.fromtimestamp(v / 1000, dt.timezone.utc).date() if v is not None else None


class Pacer:
    """Read pace from ES. Slows down on 429 (under load): the batch is halved (at least 100), the
    delay between requests doubles (at least 0.2 s, at most 5 s). After `RECOVER_AFTER` successful
    requests in a row it speeds up one step; a momentary ES squeeze (heap circuit breaker) does not
    doom the rest of the day to hours of slow reading.
    """

    MIN_BATCH = 100
    MAX_THROTTLE_MS = 5000
    RECOVER_AFTER = 50
    DEFAULT_PAGE_MB = 128
    GROW_AFTER = 10  # number of consecutive fitting pages needed to grow after shrinking due to the byte limit

    def __init__(self, source: SourceConfig):
        self.base_batch = self.batch_size = source.batch_size
        self.base_throttle = self.throttle_ms = source.throttle_ms
        self.slowdowns = 0
        self.speedups = 0
        self._streak = 0
        # Page byte limit: a row count is not enough. Adjacent documents of tens to hundreds of MB can
        # make a 100-row page several GB; the slice process exceeded its memory limit and died.
        self.page_bytes = max(1, int(float(getattr(source, "max_page_mb", self.DEFAULT_PAGE_MB)) * 1024 * 1024))
        self.byte_limit: int | None = None  # None: the page is limited by batch_size only
        self.byte_shrinks = 0
        self.largest_page = 0
        self._fits = 0

    def size(self) -> int:
        """Page size to request: the smaller of the 429 throttle (batch_size) and the byte limit."""
        return self.batch_size if self.byte_limit is None else max(1, min(self.batch_size, self.byte_limit))

    def observe(self, n: int, nbytes: int | None) -> None:
        """Sets the next page's row count from the size of the page just received.

        After a page over the limit the size shrinks at once (at least by half, down to one document).
        Growth is slow: it doubles after `GROW_AFTER` pages in a row fit. Huge documents can come in
        clusters spread over hours; a quickly growing page hit the next cluster at full size and
        reached hundreds of MB.
        """
        if not n or not nbytes:
            return
        self.largest_page = max(self.largest_page, nbytes)
        cur = self.size()
        fit = max(1, int(self.page_bytes * n // nbytes))  # what fits given the average document size
        if nbytes > self.page_bytes:
            self._fits = 0
            new = max(1, min(cur // 2, fit))
            if new < cur:
                self.byte_shrinks += 1
                if self.byte_shrinks == 1 or new == 1:
                    log.warning("large page (%d MB, %d docs): page size %d -> %d",
                                nbytes >> 20, n, cur, new)
        else:
            self._fits += 1
            if self.byte_limit is None or self._fits < self.GROW_AFTER:
                return
            self._fits = 0
            new = min(cur * 2, max(cur, fit))
        self.byte_limit = None if new >= self.batch_size else new

    def slow_down(self) -> None:
        self.slowdowns += 1
        self._streak = 0
        # Never below MIN_BATCH, but never up to it either when the batch is already smaller.
        self.batch_size = max(min(self.MIN_BATCH, self.batch_size), self.batch_size // 2)
        self.throttle_ms = min(self.MAX_THROTTLE_MS, max(200, self.throttle_ms * 2))
        log.warning("ES under load (429): slowing down -> batch %d, delay %d ms",
                    self.batch_size, self.throttle_ms)

    def ok(self) -> None:
        """Successful request; if slowed down, speeds up one step after a long enough calm period."""
        if self.batch_size >= self.base_batch and self.throttle_ms <= self.base_throttle:
            return
        self._streak += 1
        if self._streak < self.RECOVER_AFTER:
            return
        self._streak = 0
        self.speedups += 1
        self.batch_size = min(self.base_batch, self.batch_size * 2)
        throttle = self.throttle_ms // 2
        self.throttle_ms = self.base_throttle if throttle < 200 else max(self.base_throttle, throttle)
        log.warning("ES calm: speeding up -> batch %d, delay %d ms", self.batch_size, self.throttle_ms)

    def pause(self) -> None:
        if self.throttle_ms:
            time.sleep(self.throttle_ms / 1000)


def _search_with_backoff(es: Elasticsearch, body: dict, source: SourceConfig,
                         pacer: Pacer | None = None) -> dict:
    """If ES is under load (429 circuit breaker / too many requests), slows down and retries at
    growing intervals: 2s, 4s, 8s ... at most 120s. Errors are not retried immediately.
    """
    delay = 2.0
    for attempt in range(1, source.max_retries + 1):
        try:
            resp = es.search(**body)
            if pacer is not None:
                pacer.ok()
            return resp
        except ApiError as exc:
            if exc.meta.status != 429 or attempt == source.max_retries:
                raise
            if pacer is not None:
                pacer.slow_down()
                body["size"] = pacer.size()
            log.warning("429: retrying in %.0fs (%d/%d)", delay, attempt, source.max_retries)
            time.sleep(delay)
            delay = min(delay * 2, 120)
    raise AssertionError("unreachable")


MAX_PIT_INDICES = 50  # index names go in the URL (ES limit 4 KB); beyond this the pattern is used


def day_indices(es: Elasticsearch, source: SourceConfig, day: dt.date) -> str:
    """Indices holding the day's records (comma-separated); the pattern if none are found or there are too many."""
    resp = es.search(index=source.indices, size=0, track_total_hits=False, query=day_query(source, day),
                     aggs={"i": {"terms": {"field": "_index", "size": MAX_PIT_INDICES + 1}}})
    _check_shards(resp, "day_indices")
    names = sorted(b["key"] for b in agg(resp, "i").get("buckets", []))
    joined = ",".join(names)
    return joined if names and len(names) <= MAX_PIT_INDICES and len(joined) <= 3000 else source.indices


def open_pit(es: Elasticsearch, source: SourceConfig, day: dt.date, keep_alive: str = "5m") -> str:
    """Opens a PIT covering only the day's indices. If it covered the whole pattern, an archived index
    deleted automatically during the read would fail the day's read with 503 (job 52650). The day's
    own index is not deleted before the day is verified (see maintenance.py)."""
    return es.open_point_in_time(index=day_indices(es, source, day), keep_alive=keep_alive)["id"]


def close_pit(es: Elasticsearch, pit_id: str) -> None:
    try:
        es.close_point_in_time(id=pit_id)
    except Exception:  # the PIT may have expired already; ES closes it itself after keep_alive
        pass


STEP_MIN = dt.timedelta(minutes=1)
STEP_MAX = dt.timedelta(hours=1)
STEP_PAGES = 100  # after this many pages in one interval, the interval is narrowed from where reading stopped


def iter_day_batches(es: Elasticsearch, source: SourceConfig, day: dt.date,
                     keep_alive: str = "5m", pacer: Pacer | None = None, *,
                     pit_id: str | None = None,
                     window: tuple[dt.datetime, dt.datetime] | None = None) -> Iterator[list[dict]]:
    """Yields the day's documents in time order, in lists of `batch_size`.

    The PIT gives a consistent view throughout the read; sorting by `_shard_doc` guarantees no
    duplicates / skips among documents with equal timestamps.

    The window is read in consecutive short time intervals. Advancing with search_after in a single
    query made ES rescan what was already read on every page: on a 110M-record day the page time
    grew from 0.25 s to 6 s. The interval grows in sparse hours and shrinks in busy hours.
    """
    pacer = pacer or Pacer(source)
    own_pit = pit_id is None
    if own_pit:
        pit_id = open_pit(es, source, day, keep_alive)
    try:
        # numeric_type=date: the sort value is epoch ms for date_nanos fields too.
        sort = [
            {source.timestamp_field: {"order": "asc", "numeric_type": "date"}},
            {"_shard_doc": "asc"},
        ]
        lo, end = window or day_window(day)
        step, search_after = STEP_MIN, None
        while lo < end:
            hi = min(lo + step, end)
            pages = 0
            while True:
                body: dict = dict(
                    size=pacer.size(),
                    query=day_query(source, day, (lo, hi)),
                    sort=sort,
                    pit={"id": pit_id, "keep_alive": keep_alive},
                    track_total_hits=False,
                    allow_partial_search_results=False,
                )
                if search_after is not None:
                    body["search_after"] = search_after
                _resp.nbytes = None
                resp = _search_with_backoff(es, body, source, pacer)
                _check_shards(resp, "search")
                pit_id = resp.get("pit_id", pit_id)
                hits = resp["hits"]["hits"]
                pacer.observe(len(hits), last_response_bytes())
                if hits:
                    yield hits
                    search_after = hits[-1]["sort"]
                    pages += 1
                    pacer.pause()
                if len(hits) < body["size"]:  # interval done (size shrinks on 429; the size sent is what counts)
                    lo, search_after = hi, None
                    if pages <= 1:
                        step = min(step * 4, STEP_MAX)
                    break
                if pages >= STEP_PAGES and step > STEP_MIN:
                    # Entered a busy hour: continue from the current moment with a shorter interval.
                    # search_after filters out already-read records of that moment.
                    lo = dt.datetime.fromtimestamp(search_after[0] // 1000, dt.timezone.utc) \
                        + dt.timedelta(milliseconds=search_after[0] % 1000)
                    step = max(step / 4, STEP_MIN)
                    break
    finally:
        if own_pit:
            close_pit(es, pit_id)


def prefetch(it: Iterator, depth: int = 2) -> Iterator:
    """Advances `it` in a background thread: the previous page is processed while the next one is awaited from ES."""
    q: queue.Queue = queue.Queue(maxsize=depth)
    done = object()
    stop = threading.Event()

    def run() -> None:
        try:
            for item in it:
                while not stop.is_set():
                    try:
                        q.put(("item", item), timeout=0.5)
                        break
                    except queue.Full:
                        continue
                if stop.is_set():
                    return
            q.put(("end", done))
        except BaseException as exc:  # the error is re-raised in the main thread
            q.put(("error", exc))

    t = threading.Thread(target=run, name="es-prefetch", daemon=True)
    t.start()
    try:
        while True:
            kind, value = q.get()
            if kind == "item":
                yield value
            elif kind == "error":
                raise value
            else:
                return
    finally:
        stop.set()
