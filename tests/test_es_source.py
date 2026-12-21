import pytest

from es2arc.es_source import IncompleteResultError, _check_shards


def test_shard_failures_are_errors():
    # ES yeniden başlarken count=0 + başarısız shard'lar döner; bu "boş gün" sayılmamalı.
    resp = {"count": 0, "_shards": {"total": 22, "successful": 2, "failed": 20, "failures": [
        {"reason": {"type": "no_shard_available_action_exception"}}]}}
    with pytest.raises(IncompleteResultError, match="20/22"):
        _check_shards(resp, "count")


def test_no_shard_failures_ok():
    _check_shards({"count": 5, "_shards": {"total": 3, "successful": 3, "failed": 0}}, "count")


def test_split_day_balances_by_hourly_counts():
    import datetime as dt
    from es2arc.es_source import split_day
    day = dt.date(2025, 3, 3)
    counts = [10] * 8 + [100] * 10 + [10] * 6   # mesai saatleri yoğun
    windows = split_day(day, counts, 3)
    assert len(windows) == 3
    assert windows[0][0] == dt.datetime(2025, 3, 3, tzinfo=dt.timezone.utc)
    assert windows[-1][1] == dt.datetime(2025, 3, 4, tzinfo=dt.timezone.utc)
    assert all(a[1] == b[0] for a, b in zip(windows, windows[1:]))   # boşluk / çakışma yok
    per = [sum(counts[w[0].hour:(w[1].hour or 24)]) for w in windows]
    assert max(per) - min(per) <= 120                                  # yaklaşık dengeli
    assert split_day(day, [0] * 24, 3) == [split_day(day, [5] * 24, 1)[0]]  # boş gün: tek pencere


def test_slice_error_survives_process_boundary(monkeypatch):
    """ES hatası dilim sürecinden ana sürece pickle ile taşınabilmeli; ApiError taşınamıyor
    ve havuzu sonsuza kadar bekletiyordu (iş 1059)."""
    import pickle

    from elasticsearch import ApiError
    from elastic_transport import ApiResponseMeta, HttpHeaders, NodeConfig

    from es2arc import exporter

    meta = ApiResponseMeta(status=503, http_version="1.1", headers=HttpHeaders(), duration=0.1,
                           node=NodeConfig("http", "localhost", 9200))
    err = ApiError("search_phase_execution_exception", meta, {"error": "x"})
    with pytest.raises(TypeError):
        pickle.loads(pickle.dumps(err))

    def boom(job):
        raise err
    monkeypatch.setattr(exporter, "_export_slice", boom)
    with pytest.raises(exporter.SliceError) as info:
        exporter._export_slice_safe({"slice_id": 3})
    back = pickle.loads(pickle.dumps(info.value))
    assert "slice 3" in str(back) and "ApiError" in str(back)


def test_pattern_without_indices_means_no_data():
    # Desene uyan indeks yoksa ES `aggregations` alanını hiç göndermez (ör. silinmiş eski indeksler);
    # bu "ES'e ulaşılamadı" değil, "veri yok" sayılmalı.
    import datetime as dt
    from types import SimpleNamespace
    from unittest import mock
    from es2arc.es_source import daily_counts, hourly_counts, oldest_day

    empty = {"took": 0, "timed_out": False, "_shards": {"total": 0, "successful": 0, "skipped": 0, "failed": 0},
             "hits": {"hits": []}}
    es = mock.Mock(search=mock.Mock(return_value=empty))
    src = SimpleNamespace(indices="yok--*", timestamp_field="@timestamp")
    day = dt.date(2026, 8, 19)
    assert daily_counts(es, src, day, day) == {}
    assert oldest_day(es, src) is None
    assert hourly_counts(es, src, day) == [0] * 24


def test_pit_covers_only_indices_of_the_day():
    """Okuma sürerken aynı desendeki başka bir indeks silinebilir; PIT onu kapsamamalı (iş 52650)."""
    import datetime as dt
    from types import SimpleNamespace
    from unittest import mock
    from es2arc.es_source import MAX_PIT_INDICES, open_pit

    src = SimpleNamespace(indices="v2-20*", timestamp_field="@timestamp")
    day = dt.date(2025, 5, 5)

    def opened(names, shards=None):
        es = mock.Mock()
        es.search.return_value = {"_shards": shards or {"failed": 0}, "aggregations": {
            "i": {"buckets": [{"key": n, "doc_count": 1} for n in names]}}}
        es.open_point_in_time.return_value = {"id": "p"}
        assert open_pit(es, src, day) == "p"
        assert es.search.call_args.kwargs["query"]["range"]["@timestamp"]["gte"].startswith("2025-05-05")
        return es.open_point_in_time.call_args.kwargs["index"]

    assert opened(["v2-2025.05"]) == "v2-2025.05"
    assert opened(["v2-2025.05", "v2-2025.04"]) == "v2-2025.04,v2-2025.05"
    assert opened([]) == "v2-20*"
    assert opened([f"v2-{i}" for i in range(MAX_PIT_INDICES + 1)]) == "v2-20*"
    with pytest.raises(IncompleteResultError):  # eksik indeks listesiyle okunmaz
        opened(["v2-2025.05"], {"failed": 1, "total": 2})


class _FakeES:
    """PIT + search_after'ı bellekte uygular: belgeler (epoch ms, _shard_doc)."""

    def __init__(self, docs):
        self.docs, self.searches = sorted(docs), []

    def search(self, *, size, query, sort, pit, search_after=None, **_):
        import datetime as dt
        r = query["range"]["@timestamp"]
        lo, hi = (round(dt.datetime.fromisoformat(r[k].replace("Z", "+00:00")).timestamp() * 1000)
                  for k in ("gte", "lt"))
        self.searches.append((lo, hi))
        out = [d for d in self.docs if lo <= d[0] < hi and (search_after is None or d > tuple(search_after))]
        return {"_shards": {"failed": 0}, "hits": {"hits": [{"_id": str(d[1]), "sort": list(d)} for d in out[:size]]}}


def _read_all(docs, window=None, batch=10):
    import datetime as dt
    from types import SimpleNamespace
    from es2arc.es_source import iter_day_batches
    es = _FakeES(docs)
    src = SimpleNamespace(indices="a-*", timestamp_field="@timestamp", batch_size=batch, throttle_ms=0, max_retries=3)
    pages = list(iter_day_batches(es, src, dt.date(2025, 5, 5), pit_id="p", window=window))
    assert all(pages)
    return [tuple(h["sort"]) for p in pages for h in p], es


def test_iter_day_batches_reads_every_doc_once_in_order():
    import datetime as dt
    import random
    t0 = int(dt.datetime(2025, 5, 5, tzinfo=dt.timezone.utc).timestamp() * 1000)
    day_ms, rnd = 86_400_000, random.Random(1)
    times = [t0, t0 + day_ms - 1, t0 + 60_000, t0 + 60_000 - 1]             # gün ve aralık sınırları
    times += [t0 + rnd.randrange(day_ms) for _ in range(300)]                # seyrek
    times += [t0 + 11 * 3_600_000 + rnd.randrange(600_000) for _ in range(20_000)]  # ani yoğunluk
    times += [t0 + 11 * 3_600_000 + 1234] * 2500                             # aynı ms'de sayfalar dolusu
    docs = [(t, i) for i, t in enumerate(times)]
    outside = [(t0 - 1, 10**6), (t0 + day_ms, 10**6 + 1)]
    got, es = _read_all(docs + outside)
    assert got == sorted(docs)
    assert all(hi - lo <= 3_600_000 for lo, hi in es.searches)

    mid = dt.datetime(2025, 5, 5, 11, 3, tzinfo=dt.timezone.utc)             # iki dilim = bütün gün
    a, b = mid.replace(hour=0, minute=0), mid.replace(hour=0, minute=0) + dt.timedelta(days=1)
    assert _read_all(docs, (a, mid))[0] + _read_all(docs, (mid, b))[0] == sorted(docs)


def test_iter_day_batches_is_cheap_on_quiet_days():
    got, es = _read_all([])
    assert got == [] and len(es.searches) < 35


def test_iter_day_batches_survives_batch_shrinking_on_429(monkeypatch):
    """429'da sayfa boyu istek sırasında küçülür; küçük sayfa "aralık bitti" sayılmamalı."""
    import datetime as dt
    from types import SimpleNamespace
    from elastic_transport import ApiResponseMeta, HttpHeaders, NodeConfig
    from elasticsearch import ApiError
    from es2arc import es_source

    monkeypatch.setattr(es_source.time, "sleep", lambda *_: None)
    t0 = int(dt.datetime(2025, 5, 5, tzinfo=dt.timezone.utc).timestamp() * 1000)
    docs = [(t0 + i, i) for i in range(3000)]
    es = _FakeES(docs)
    real, n = es.search, {"i": 0}
    meta = ApiResponseMeta(status=429, http_version="1.1", headers=HttpHeaders(), duration=0.1,
                           node=NodeConfig("http", "localhost", 9200))

    def flaky(**kw):
        n["i"] += 1
        if n["i"] in (2, 4):
            raise ApiError("circuit_breaking_exception", meta, {"error": "x"})
        return real(**kw)
    es.search = flaky
    src = SimpleNamespace(indices="a-*", timestamp_field="@timestamp", batch_size=800, throttle_ms=0, max_retries=3)
    got = [tuple(h["sort"]) for p in es_source.iter_day_batches(es, src, dt.date(2025, 5, 5), pit_id="p") for h in p]
    assert got == docs


def test_pacer_page_bytes_shrink_and_recover():
    from types import SimpleNamespace
    from es2arc.es_source import Pacer
    p = Pacer(SimpleNamespace(batch_size=100, throttle_ms=0, max_page_mb=128))
    mb = 1 << 20
    p.observe(100, 30 * mb)                      # normal sayfa: sınır yok
    assert p.size() == 100 and p.byte_limit is None
    p.observe(100, 1500 * mb)                    # dev belgeler: hemen küçülür
    assert p.size() == 8
    p.observe(8, 1100 * mb)
    assert p.size() == 1                         # tek belge
    p.observe(1, 269 * mb)
    assert p.size() == 1                         # sınırdan büyük tek belge: tek belgede kalır
    sizes = []
    for _ in range(80):                          # dev bölge geçti: her 10 sığan sayfada iki katı
        p.observe(p.size(), p.size() * 300 * 1024)
        sizes.append(p.size())
    assert sizes[8] == 1 and sizes[9] == 2 and sizes[19] == 4 and sizes[-1] == 100
    assert p.byte_limit is None
    assert p.byte_shrinks == 2


def test_iter_day_batches_limits_page_bytes_with_giant_docs(monkeypatch):
    """Yan yana dev belgeler sayfaya toplanmaz; her belge bir kez ve sırayla okunur."""
    import datetime as dt
    from types import SimpleNamespace
    from es2arc import es_source

    t0 = int(dt.datetime(2025, 7, 1, tzinfo=dt.timezone.utc).timestamp() * 1000)
    docs = [(t0 + 5 * 3_600_000 + i * 50, i) for i in range(3000)]
    size = {d: 200 for d in docs}
    for d in docs[1000:1100]:                    # dev bölge: 40-270 KB'lık belgeler (sınır 64 KB)
        size[d] = 40_000 + (d[1] % 8) * 30_000
    es = _FakeES(docs)
    real, pages = es.search, []

    def sized(**kw):
        resp = real(**kw)
        hits = resp["hits"]["hits"]
        es_source._resp.nbytes = 200 + sum(size[tuple(h["sort"])] for h in hits)
        pages.append(es_source._resp.nbytes if hits else 0)
        return resp
    es.search = sized
    src = SimpleNamespace(indices="a-*", timestamp_field="@timestamp", batch_size=100, throttle_ms=0,
                          max_retries=3)
    src.max_page_mb = 64 / 1024                  # 64 KB
    out = list(es_source.iter_day_batches(es, src, dt.date(2025, 7, 1), pit_id="p"))
    got = [tuple(h["sort"]) for p in out for h in p]
    assert got == docs
    limit = 64 * 1024
    big = [(len(p), b) for p, b in zip(out, [x for x in pages if x])]
    # sınırı aşan çok belgeli sayfa art arda gelmez (aşınca sonraki sayfa küçülmüş olur)
    for (n1, b1), (n2, b2) in zip(big, big[1:]):
        assert not (b1 > limit and b2 > limit and n2 > 1 and n2 >= n1)
    # dev bölgeye giren ilk sayfa önceden bilinemez; ondan sonra sınırı çok aşan çok belgeli sayfa yok
    assert sum(1 for n, b in big if n > 1 and b > 2 * limit) == 1
    assert max(len(p) for p in out[-20:]) == 100     # dev bölgeden sonra eski boya dönülür
