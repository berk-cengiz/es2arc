import datetime as dt
from unittest import mock

import pytest
from elasticsearch import ApiError

from es2arc.config import ScheduleConfig, SourceConfig
from es2arc.es_source import Pacer, _search_with_backoff
from es2arc.scheduler import candidate_days, in_window, next_day, window_end

UTC = dt.timezone.utc
NIGHT = ScheduleConfig(enabled=True)  # 01:00-06:00 Europe/Istanbul (UTC+3)


@pytest.mark.parametrize("utc_hour,expected", [(21, False), (22, True), (2, True), (2.99, True), (3, False), (12, False)])
def test_in_window_uses_source_timezone(utc_hour, expected):
    h, m = int(utc_hour), int(round((utc_hour % 1) * 60))
    now = dt.datetime(2026, 10, 27, h, m, tzinfo=UTC)
    assert in_window(now, NIGHT) is expected


def test_window_crossing_midnight():
    s = ScheduleConfig(window_start="22:00", window_end="04:00", timezone="UTC")
    assert in_window(dt.datetime(2026, 1, 1, 23, 0, tzinfo=UTC), s)
    assert in_window(dt.datetime(2026, 1, 1, 3, 59, tzinfo=UTC), s)
    assert not in_window(dt.datetime(2026, 1, 1, 12, 0, tzinfo=UTC), s)


def test_window_end():
    now = dt.datetime(2026, 10, 27, 23, 30, tzinfo=UTC)  # İstanbul 02:30
    assert window_end(now, NIGHT) == dt.datetime(2026, 10, 28, 3, 0, tzinfo=UTC)


def test_candidate_order_yesterday_then_oldest_first():
    days = candidate_days(dt.date(2026, 10, 27), es_days=5)
    assert days[0] == dt.date(2026, 10, 26)
    assert days[1:] == [dt.date(2026, 10, 23), dt.date(2026, 10, 24), dt.date(2026, 10, 25)]


def test_next_day_skips_done_running_and_recent_failures():
    today, now = dt.date(2026, 10, 27), dt.datetime(2026, 10, 27, 0, 30, tzinfo=UTC)
    jobs = {
        dt.date(2026, 10, 26): {"status": "verified"},
        dt.date(2026, 10, 23): {"status": "empty"},
        dt.date(2026, 10, 24): {"status": "failed", "finished_at": now - dt.timedelta(hours=1)},
    }
    assert next_day(today, 5, jobs, now) == dt.date(2026, 10, 25)
    jobs[dt.date(2026, 10, 25)] = {"status": "running"}
    assert next_day(today, 5, jobs, now) is None
    # 12 saatten eski hata yeniden denenir
    jobs[dt.date(2026, 10, 24)]["finished_at"] = now - dt.timedelta(hours=13)
    assert next_day(today, 5, jobs, now) == dt.date(2026, 10, 24)


def _api_error(status):
    meta = mock.Mock(status=status)
    return ApiError("err", meta, {})


def test_pacer_recovers_after_quiet_streak():
    src = SourceConfig(name="src", url="http://x", indices="i", batch_size=500, throttle_ms=0)
    pacer = Pacer(src)
    for _ in range(5):
        pacer.slow_down()
    assert pacer.batch_size == 100 and pacer.throttle_ms == 3200
    for _ in range(Pacer.RECOVER_AFTER - 1):
        pacer.ok()
    assert pacer.batch_size == 100
    pacer.ok()
    assert pacer.batch_size == 200 and pacer.throttle_ms == 1600 and pacer.speedups == 1
    pacer.slow_down()  # yeni 429 sayacı sıfırlar
    for _ in range(Pacer.RECOVER_AFTER - 1):
        pacer.ok()
    assert pacer.batch_size == 100
    for _ in range(Pacer.RECOVER_AFTER * 10):
        pacer.ok()
    assert pacer.batch_size == 500 and pacer.throttle_ms == 0


def test_pacer_slows_down_on_429():
    src = SourceConfig(name="src", url="http://x", indices="i", batch_size=1000, throttle_ms=0, max_retries=4)
    pacer = Pacer(src)
    es = mock.Mock()
    es.search.side_effect = [_api_error(429), _api_error(429), {"ok": True}]
    body = {"size": pacer.batch_size}
    with mock.patch("es2arc.es_source.time.sleep"):
        assert _search_with_backoff(es, body, src, pacer) == {"ok": True}
    assert pacer.slowdowns == 2
    assert pacer.batch_size == 250 and body["size"] == 250
    assert pacer.throttle_ms == 400
    for _ in range(10):
        pacer.slow_down()
    assert pacer.batch_size == Pacer.MIN_BATCH and pacer.throttle_ms == Pacer.MAX_THROTTLE_MS
    small = Pacer(SourceConfig(name="src", url="http://x", indices="i", batch_size=25, throttle_ms=0))
    small.slow_down()
    assert small.batch_size == 25                           # a small batch is never raised to MIN_BATCH


def test_non_429_errors_are_not_retried():
    src = SourceConfig(name="src", url="http://x", indices="i")
    es = mock.Mock()
    es.search.side_effect = _api_error(500)
    with pytest.raises(ApiError):
        _search_with_backoff(es, {}, src, Pacer(src))
    assert es.search.call_count == 1


def test_weekend_window_overrides_weekdays():
    s = ScheduleConfig(window_start="01:00", window_end="06:00", weekend_start="00:00", weekend_end="23:59",
                       timezone="UTC")
    saturday_noon = dt.datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
    wednesday_noon = dt.datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
    assert in_window(saturday_noon, s) and not in_window(wednesday_noon, s)
    assert window_end(saturday_noon, s) == dt.datetime(2026, 10, 31, 23, 59, tzinfo=UTC)
    assert not in_window(saturday_noon, ScheduleConfig(timezone="UTC"))  # tanımlı değilse hafta içi penceresi


def test_next_day_with_explicit_candidates():
    today, now = dt.date(2026, 10, 27), dt.datetime(2026, 10, 27, 1, 0, tzinfo=UTC)
    cands = [dt.date(2026, 10, 26), dt.date(2023, 6, 18), dt.date(2023, 6, 19)]
    jobs = {dt.date(2026, 10, 26): {"status": "empty"}, dt.date(2023, 6, 18): {"status": "verified"}}
    assert next_day(today, 90, jobs, now, cands) == dt.date(2023, 6, 19)


def test_span_chunks_keeps_each_task_within_max_days():
    from es2arc.scheduler import span_chunks
    d = dt.date
    days = [d(2025, 6, 1), d(2023, 7, 1), d(2026, 11, 1), d(2023, 9, 1), d(2024, 6, 30)]
    parts = span_chunks(days, 366)
    assert [x for p in parts for x in p] == sorted(days)
    assert all((p[-1] - p[0]).days + 1 <= 366 for p in parts)
    assert parts[0] == [d(2023, 7, 1), d(2023, 9, 1), d(2024, 6, 30)]  # tam 366 gün: aynı işte
    assert span_chunks([], 366) == []


def test_weekly_deep_verify_splits_long_samples_and_continues_after_errors(monkeypatch):
    from es2arc import scheduler
    from es2arc.config import TenantConfig
    tenant = TenantConfig.model_validate({
        "id": "t1", "name": "T",
        "storage": {"endpoint": "http://x:9000", "bucket": "b"},
        "sources": [{"name": "src-a", "url": "http://es:9200", "indices": "a-*"},
                    {"name": "src-b", "url": "http://es:9200", "indices": "b-*"}]})
    for s in tenant.sources:
        s.schedule = ScheduleConfig(enabled=True, timezone="UTC", weekend_start="00:00", weekend_end="23:59")
    days = {"src-a": [dt.date(2023, 7, 1) + dt.timedelta(days=i * 200) for i in range(7)], "src-b": [dt.date(2026, 1, 1)]}

    class Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params): return mock.Mock(fetchall=lambda: [{"day": x} for x in days[params[1]]])

    monkeypatch.setattr(scheduler.catalog, "list_tenants", lambda: [{"id": "t1"}])
    monkeypatch.setattr(scheduler.catalog, "get_tenant", lambda _id: tenant)
    monkeypatch.setattr(scheduler.catalog, "connect", lambda: Conn())
    monkeypatch.setattr(scheduler, "_setting", lambda k: {})
    saved = {}
    monkeypatch.setattr(scheduler, "_set_setting", lambda k, v: saved.update(v))
    calls = []

    def create_task(kind, tid, src, dfrom, dto, opts, by):
        assert (dto - dfrom).days + 1 <= scheduler.tasks.MAX_DAYS
        calls.append((src, len(opts["days"])))
        return len(calls)
    monkeypatch.setattr(scheduler.tasks, "create_task", create_task)

    sunday = dt.datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
    created = scheduler.weekly_deep_verify(sunday)
    assert sum(n for s, n in calls if s == "src-a") == 7 and sum(1 for s, _ in calls if s == "src-a") > 1
    assert ("src-b", 1) in calls and len(created) == len(calls)
    assert set(saved) == {"t1/src-a", "t1/src-b"}

    # create_task hata verirse: loglanır, sonraki kaynak yine işlenir, tur patlamaz
    calls.clear(); saved.clear()
    def boom(kind, tid, src, *a):
        if src == "src-a":
            raise ValueError("x")
        calls.append((src, 1)); return 1
    monkeypatch.setattr(scheduler.tasks, "create_task", boom)
    scheduler.weekly_deep_verify(sunday)
    assert calls == [("src-b", 1)] and set(saved) == {"t1/src-a", "t1/src-b"}


def test_in_peak_only_on_weekdays_within_hours():
    from es2arc.scheduler import in_peak
    s = ScheduleConfig(timezone="UTC", peak_start="08:00", peak_end="19:00")
    assert in_peak(dt.datetime(2026, 11, 24, 10, 0, tzinfo=UTC), s)        # salı 10:00
    assert not in_peak(dt.datetime(2026, 11, 24, 19, 0, tzinfo=UTC), s)    # bitiş dahil değil
    assert not in_peak(dt.datetime(2026, 11, 24, 7, 59, tzinfo=UTC), s)
    assert not in_peak(dt.datetime(2026, 11, 28, 10, 0, tzinfo=UTC), s)    # cumartesi
    assert not in_peak(dt.datetime(2026, 11, 24, 10, 0, tzinfo=UTC), ScheduleConfig(timezone="UTC"))


def test_tick_limits_slices_during_peak_hours(monkeypatch):
    from es2arc import scheduler
    from es2arc.config import TenantConfig
    tenant = TenantConfig.model_validate({
        "id": "t1", "name": "T",
        "storage": {"endpoint": "http://x:9000", "bucket": "b"},
        "sources": [{"name": "src-a", "url": "http://es1:9200", "indices": "a-*", "parallel_slices": 6},
                    {"name": "src-b", "url": "http://es2:9200", "indices": "b-*", "parallel_slices": 1}]})
    for s in tenant.sources:
        s.schedule = ScheduleConfig(enabled=True, timezone="UTC", window_start="00:00", window_end="23:59",
                                    peak_start="08:00", peak_end="19:00", peak_slices=2)
    monkeypatch.setattr(scheduler.tasks, "global_pause_state", lambda: {})
    monkeypatch.setattr(scheduler, "_active_exports", lambda: [])
    monkeypatch.setattr(scheduler.catalog, "list_tenants", lambda: [{"id": "t1"}])
    monkeypatch.setattr(scheduler.catalog, "get_tenant", lambda _id: tenant)
    monkeypatch.setattr(scheduler.catalog, "jobs_between", lambda *a: [])
    loads = {}
    monkeypatch.setattr(scheduler, "_load_states", lambda tenants, now: loads)
    opts = {}
    monkeypatch.setattr(scheduler.tasks, "create_task",
                        lambda kind, tid, src, d1, d2, o, by: opts.setdefault(src, o) and len(opts))

    scheduler.tick(dt.datetime(2026, 11, 24, 10, 0, tzinfo=UTC))
    assert opts["src-a"]["max_slices"] == 2
    assert opts["src-a"]["after_peak_slices"] == 6  # mesai bitince gece dilim sayısına çıkar
    assert "max_slices" not in opts["src-b"]  # zaten tek dilim

    opts.clear()
    scheduler.tick(dt.datetime(2026, 11, 24, 22, 0, tzinfo=UTC))
    assert "max_slices" not in opts["src-a"]

    # ES yükü: sınır mesai sınırından küçükse o geçerli; block ise iş açılmaz
    opts.clear(); loads["http://es1:9200"] = {"cap": 1, "block": False}
    scheduler.tick(dt.datetime(2026, 11, 24, 10, 0, tzinfo=UTC))
    assert opts["src-a"]["max_slices"] == 1
    assert "after_peak_slices" not in opts["src-a"]  # yük sınırı mesai sonrası da geçerli
    opts.clear(); loads["http://es1:9200"] = {"cap": 4, "block": False}
    scheduler.tick(dt.datetime(2026, 11, 24, 10, 0, tzinfo=UTC))
    assert opts["src-a"]["max_slices"] == 2 and opts["src-a"]["after_peak_slices"] == 4
    opts.clear()
    scheduler.tick(dt.datetime(2026, 11, 24, 22, 0, tzinfo=UTC))
    assert opts["src-a"]["max_slices"] == 4 and "after_peak_slices" not in opts["src-a"]
    opts.clear(); loads["http://es1:9200"] = {"cap": 1, "block": True}
    scheduler.tick(dt.datetime(2026, 11, 24, 22, 0, tzinfo=UTC))
    assert "src-a" not in opts and "src-b" in opts


def test_batch_days_groups_small_days_up_to_row_limit(monkeypatch):
    from es2arc import scheduler
    monkeypatch.setattr(scheduler, "BATCH_ROWS", 100)
    monkeypatch.setattr(scheduler, "BATCH_DAYS", 4)
    now = dt.datetime(2026, 11, 26, tzinfo=UTC)
    y = dt.date(2026, 11, 25)
    old = [dt.date(2025, 1, d) for d in range(1, 9)]
    counts = {y: 5, **{d: 30 for d in old}}
    counts[old[2]] = 0  # boş gün sayılmaz -> önbellekte yok
    del counts[old[2]]
    jobs = {old[1]: {"status": "verified"}}
    cand = [y, *old]
    # dün tek başına
    assert scheduler.batch_days(y, cand, jobs, now, counts, y) == [y]
    # 2025-01-01 + (01-02 arşivli, 01-03 sayısız atlanır) 01-04 + 01-05 = 90; 01-06 eklenince 120 > 100
    assert scheduler.batch_days(old[0], cand, jobs, now, counts, y) == [old[0], old[3], old[4]]
    # gün sayısı sınırı
    counts2 = {d: 1 for d in old}
    assert len(scheduler.batch_days(old[0], [y, *old], {}, now, counts2, y)) == 4
    # ilk gün tek başına sınırı aşsa da alınır
    assert scheduler.batch_days(old[0], cand, {}, now, {old[0]: 10**9, old[1]: 1}, y) == [old[0]]


def test_tick_creates_batched_task_for_backfill(monkeypatch):
    from es2arc import scheduler
    from es2arc.config import TenantConfig
    tenant = TenantConfig.model_validate({
        "id": "t1", "name": "T", "storage": {"endpoint": "http://x:9000", "bucket": "b"},
        "sources": [{"name": "src-a", "url": "http://es1:9200", "indices": "a-*"}]})
    tenant.sources[0].schedule = ScheduleConfig(enabled=True, timezone="UTC", window_start="00:00",
                                                window_end="23:59", backfill_all=True)
    monkeypatch.setattr(scheduler.tasks, "global_pause_state", lambda: {})
    monkeypatch.setattr(scheduler, "_active_exports", lambda: [])
    monkeypatch.setattr(scheduler.catalog, "list_tenants", lambda: [{"id": "t1"}])
    monkeypatch.setattr(scheduler.catalog, "get_tenant", lambda _id: tenant)
    y = dt.date(2026, 11, 25)
    monkeypatch.setattr(scheduler.catalog, "jobs_between", lambda *a: [{"day": y, "status": "verified"}])
    monkeypatch.setattr(scheduler, "es_day_counts", lambda *a: {y: 9, dt.date(2024, 1, 1): 10, dt.date(2024, 1, 2): 10})
    monkeypatch.setattr(scheduler, "_load_states", lambda tenants, now: {})
    made = []
    monkeypatch.setattr(scheduler.tasks, "create_task", lambda kind, tid, src, d1, d2, o, by: made.append((d1, d2, o)) or 1)
    scheduler.tick(dt.datetime(2026, 11, 26, 10, 0, tzinfo=UTC))
    d1, d2, o = made[0]
    assert (d1, d2) == (dt.date(2024, 1, 1), dt.date(2024, 1, 2)) and o["days"] == ["2024-01-01", "2024-01-02"]


def test_tick_backpressure_keeps_only_yesterday_unless_single_pass(monkeypatch):
    from es2arc import scheduler
    from es2arc.config import TenantConfig
    tenant = TenantConfig.model_validate({
        "id": "t1", "name": "T", "storage": {"endpoint": "http://x:9000", "bucket": "b"},
        "sources": [{"name": "heavy", "url": "http://es1:9200", "indices": "a-*"},
                    {"name": "single", "url": "http://es2:9200", "indices": "b-*",
                     "blobs": {"mode": "note", "when": "export"}}]})
    for s in tenant.sources:
        s.schedule = ScheduleConfig(enabled=True, timezone="UTC", window_start="00:00",
                                    window_end="23:59", backfill_all=True)
    monkeypatch.setattr(scheduler.tasks, "global_pause_state", lambda: {})
    monkeypatch.setattr(scheduler, "_active_exports", lambda: [])
    monkeypatch.setattr(scheduler.catalog, "list_tenants", lambda: [{"id": "t1"}])
    monkeypatch.setattr(scheduler.catalog, "get_tenant", lambda _id: tenant)
    y = dt.date(2026, 11, 25)
    monkeypatch.setattr(scheduler.catalog, "jobs_between", lambda *a: [])
    monkeypatch.setattr(scheduler, "es_day_counts", lambda *a: {y: 9, dt.date(2024, 1, 1): 10})
    monkeypatch.setattr(scheduler, "_load_states", lambda tenants, now: {})
    now = dt.datetime(2026, 11, 26, 10, 0, tzinfo=UTC)
    for backlog, heavy_day in ((scheduler.RECOMPACT_BACKLOG_LIMIT, y), (0, y)):
        made = {}
        monkeypatch.setattr(scheduler, "recompact_backlog", lambda: backlog)
        monkeypatch.setattr(scheduler.tasks, "create_task",
                            lambda kind, tid, src, d1, d2, o, by: made.setdefault(src, (d1, d2, o)) and 1)
        scheduler.tick(now)
        # dün her zaman ilk aday; baskı altında ağır kaynak yalnız dünü alır
        assert made["heavy"][:2] == (heavy_day, heavy_day) and made["heavy"][2]["zstd_level"] == 9
        assert made["single"][2]["zstd_level"] == tenant.source("single").recompact_level


def test_tick_backpressure_blocks_backlog_days(monkeypatch):
    from es2arc import scheduler
    from es2arc.config import TenantConfig
    tenant = TenantConfig.model_validate({
        "id": "t1", "name": "T", "storage": {"endpoint": "http://x:9000", "bucket": "b"},
        "sources": [{"name": "heavy", "url": "http://es1:9200", "indices": "a-*"},
                    {"name": "single", "url": "http://es2:9200", "indices": "b-*",
                     "blobs": {"mode": "note", "when": "export"}}]})
    for s in tenant.sources:
        s.schedule = ScheduleConfig(enabled=True, timezone="UTC", window_start="00:00",
                                    window_end="23:59", backfill_all=True)
    monkeypatch.setattr(scheduler.tasks, "global_pause_state", lambda: {})
    monkeypatch.setattr(scheduler, "_active_exports", lambda: [])
    monkeypatch.setattr(scheduler.catalog, "list_tenants", lambda: [{"id": "t1"}])
    monkeypatch.setattr(scheduler.catalog, "get_tenant", lambda _id: tenant)
    y = dt.date(2026, 11, 25)
    monkeypatch.setattr(scheduler.catalog, "jobs_between", lambda *a: [{"day": y, "status": "verified"}])
    monkeypatch.setattr(scheduler, "es_day_counts", lambda *a: {y: 9, dt.date(2024, 1, 1): 10})
    monkeypatch.setattr(scheduler, "_load_states", lambda tenants, now: {})
    monkeypatch.setattr(scheduler, "recompact_backlog", lambda: scheduler.RECOMPACT_BACKLOG_LIMIT)
    made = {}
    monkeypatch.setattr(scheduler.tasks, "create_task",
                        lambda kind, tid, src, d1, d2, o, by: made.setdefault(src, (d1, d2, o)) and 1)
    scheduler.tick(dt.datetime(2026, 11, 26, 10, 0, tzinfo=UTC))
    assert "heavy" not in made  # dün zaten arşivde, geçmiş gün yok
    assert made["single"][:2] == (dt.date(2024, 1, 1), dt.date(2024, 1, 1))


def test_tick_shares_one_es_fairly_between_sources(monkeypatch):
    from es2arc import scheduler
    from es2arc.config import TenantConfig
    tenant = TenantConfig.model_validate({
        "id": "t1", "name": "T", "storage": {"endpoint": "http://x:9000", "bucket": "b"},
        "sources": [{"name": "first", "url": "http://es1:9200", "indices": "a-*"},
                    {"name": "second", "url": "http://es1:9200", "indices": "b-*"},
                    {"name": "third", "url": "http://es1:9200", "indices": "c-*"}]})
    for s in tenant.sources:
        s.schedule = ScheduleConfig(enabled=True, timezone="UTC", window_start="00:00",
                                    window_end="23:59", backfill_all=True)
    monkeypatch.setattr(scheduler.tasks, "global_pause_state", lambda: {})
    monkeypatch.setattr(scheduler, "_active_exports", lambda: [])
    monkeypatch.setattr(scheduler.catalog, "list_tenants", lambda: [{"id": "t1"}])
    monkeypatch.setattr(scheduler.catalog, "get_tenant", lambda _id: tenant)
    y = dt.date(2026, 11, 25)
    missing_yesterday = set()
    monkeypatch.setattr(scheduler.catalog, "jobs_between",
                        lambda tid, src, *a: [] if src in missing_yesterday else [{"day": y, "status": "verified"}])
    monkeypatch.setattr(scheduler, "es_day_counts", lambda *a: {y: 9, dt.date(2024, 1, 1): 10})
    monkeypatch.setattr(scheduler, "_load_states", lambda tenants, now: {})
    t = lambda h: dt.datetime(2026, 11, 26, h, tzinfo=UTC)
    monkeypatch.setattr(scheduler, "_last_exports", lambda: {("t1", "first"): t(9), ("t1", "second"): t(8)})
    made = []
    monkeypatch.setattr(scheduler.tasks, "create_task",
                        lambda kind, tid, src, d1, d2, o, by: made.append((src, d1)) or 1)
    now = t(10)
    scheduler.tick(now)  # hepsi geçmiş gün bekliyor: hiç aktarım almamış olan önce
    assert made == [("third", dt.date(2024, 1, 1))]
    made.clear()
    missing_yesterday.add("first")
    scheduler.tick(now)  # dünü eksik olan, yakın zamanda sıra almış olsa da önce
    assert made == [("first", y)]


@pytest.fixture(autouse=True)
def _no_recompact_backlog(monkeypatch):
    from es2arc import scheduler
    monkeypatch.setattr(scheduler, "recompact_backlog", lambda: 0)
    monkeypatch.setattr(scheduler, "_last_exports", lambda: {})


def test_peak_slice_limit_rises_after_peak(monkeypatch):
    from es2arc import scheduler, tasks
    from es2arc.config import SourceConfig
    src = SourceConfig.model_validate({"name": "src-a", "url": "http://es:9200", "indices": "a-*", "parallel_slices": 4})
    src.schedule = ScheduleConfig(enabled=True, timezone="UTC", window_start="00:00", window_end="23:59",
                                  peak_start="08:00", peak_end="19:00", peak_slices=1)
    assert tasks.peak_slice_limit({"max_slices": 1}, src) is None  # eski işler: sabit sınır
    limit = tasks.peak_slice_limit({"max_slices": 1, "after_peak_slices": 4}, src)
    now = {"t": dt.datetime(2026, 11, 24, 18, 59, tzinfo=UTC)}
    monkeypatch.setattr(scheduler, "in_peak", lambda _n, sched: scheduler._in_range(
        now["t"].time(), sched.peak_start, sched.peak_end))
    assert limit() == 1
    now["t"] = dt.datetime(2026, 11, 24, 19, 1, tzinfo=UTC)
    assert limit() == 4
