import datetime as dt

import duckdb
import pyarrow.parquet as pq
from pyarrow import fs

from es2arc.profiles import resolve_mapping
from es2arc.search import SearchFilter
from es2arc.transform import extract, hit_to_row
from es2arc.writer import DayWriter


def _hits(n):
    for i in range(n):
        yield {
            "_index": "logs", "_id": str(i), "sort": [1751328000000 + i],
            "_source": {"source": {"ip": f"10.0.0.{i % 5}"}, "user": {"name": f"u{i % 3}"},
                        "message": f"msg {i}"},
        }


def test_day_writer_splits_files_and_records_metadata(tmp_path):
    local = fs.LocalFileSystem()
    remote_dir = (tmp_path / "source=s/date=2025-07-01").as_posix()
    local.create_dir(remote_dir)
    w = DayWriter(local, remote_dir, rows_per_file=40, row_group_size=10)
    mapping = resolve_mapping("ecs")
    hits = list(_hits(100))
    for i in range(0, 100, 15):
        w.add([hit_to_row(h, mapping, "@timestamp") for h in hits[i:i + 15]])
    files = w.close()

    assert [f["rows"] for f in files] == [40, 40, 20]
    assert sum(f["rows"] for f in files) == 100
    for f in files:
        meta = pq.ParquetFile(f["path"]).metadata
        assert meta.num_rows == f["rows"]
        assert meta.row_group(0).column(0).compression == "ZSTD"
        assert len(f["sha256"]) == 64

    # Dosya içinde src_ip'ye göre sıralı olmalı (min/max ile atlama için).
    ips = pq.read_table(files[0]["path"]).column("src_ip").to_pylist()
    assert ips == sorted(ips)

    con = duckdb.connect()
    glob = (tmp_path / "source=*" / "date=*" / "*.parquet").as_posix()
    con.execute(f"CREATE VIEW logs AS SELECT * FROM read_parquet('{glob}', hive_partitioning=true, "
                "hive_types={'date': DATE, 'source': VARCHAR})")
    f = SearchFilter(date_from=dt.date(2025, 7, 1), date_to=dt.date(2025, 7, 1),
                     ip="10.0.0.1", user="u1", limit=1000)
    sql, params = f.to_sql()
    rows = con.execute(sql, params).fetchall()
    # i % 5 == 1 ve i % 3 == 1  =>  i % 15 == 1  =>  100 içinde 7 kayıt
    assert len(rows) == 7


def test_day_writer_flushes_on_byte_limit(tmp_path):
    local = fs.LocalFileSystem()
    remote_dir = tmp_path.as_posix()
    w = DayWriter(local, remote_dir, rows_per_file=1_000_000, max_buffer_bytes=20_000)
    mapping = resolve_mapping("ecs")
    big = "x" * 1000
    for chunk in range(10):
        w.add([hit_to_row({"_id": str(i), "sort": [i], "_source": {"message": big}}, mapping, "@timestamp")
               for i in range(chunk * 10, chunk * 10 + 10)])
    files = w.close()
    assert len(files) > 1
    assert sum(f["rows"] for f in files) == 100


def test_serilog_profile():
    src = {"fields": {"IpAddress": "1.2.3.4", "RequestPath": "/api/x", "RequestId": "r1",
                      "ResponseInformation": "{}"}, "level": "Information", "message": "m",
           "messageTemplate": "t"}
    out = extract(src, resolve_mapping("serilog"))
    assert (out["src_ip"], out["url"], out["trace_id"], out["level"]) == ("1.2.3.4", "/api/x", "r1", "Information")
    assert src == {"fields": {"ResponseInformation": "{}"}, "messageTemplate": "t"}


def test_search_filter_text_and_where():
    f = SearchFilter(date_from=dt.date(2025, 1, 1), date_to=dt.date(2025, 1, 2),
                     text="hata", where="status >= 500", columns=["ts"], limit=5)
    sql, params = f.to_sql()
    assert "regexp_matches" in sql and "(status >= 500)" in sql and sql.endswith("LIMIT 5")
    assert params == [dt.date(2025, 1, 1), dt.date(2025, 1, 2), "(?i)hata", "(?i)hata"]


def test_text_search_is_literal_and_case_insensitive():
    import duckdb
    f = SearchFilter(date_from=dt.date(2025, 1, 1), date_to=dt.date(2025, 1, 1), text="a.b (X)%", columns=["message"])
    sql, params = f.to_sql()
    con = duckdb.connect()
    con.execute("""CREATE TABLE logs AS SELECT * FROM (VALUES
        (DATE '2025-01-01', TIMESTAMP '2025-01-01 00:00:01', 'hata A.B (x)% oldu', NULL),
        (DATE '2025-01-01', TIMESTAMP '2025-01-01 00:00:02', 'aXb (X)%', NULL),
        (DATE '2025-01-01', TIMESTAMP '2025-01-01 00:00:03', NULL, '{"m": "a.b (x)%"}'))
        t(date, ts, message, raw)""")
    rows = con.execute(sql, params).fetchall()
    assert len(rows) == 2  # nokta/parantez/% düz metin; büyük-küçük harf fark etmez; raw da aranır


def _archive_days(tmp_path, n_days, per_day, ip_from_day=0):
    """Yerel diskte n gün; ip_from_day'den önceki günlerde aranan IP yok."""
    local = fs.LocalFileSystem()
    mapping = resolve_mapping("ecs")
    days = []
    for k in range(n_days):
        day = dt.date(2025, 1, 1) + dt.timedelta(days=k)
        d = (tmp_path / f"source=s/date={day}").as_posix()
        local.create_dir(d)
        base = int(dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc).timestamp() * 1000)
        hits = [{"_index": "i", "_id": f"{k}-{i}", "sort": [base + i * 1000],
                 "_source": {"source": {"ip": "10.0.0.9" if k >= ip_from_day else "10.0.0.1"}, "message": f"m{k}-{i}"}}
                for i in range(per_day)]
        w = DayWriter(local, d)
        w.add([hit_to_row(h, mapping, "@timestamp") for h in hits])
        w.close()
        days.append(("s", day))
    return days


def _patch_search(monkeypatch, tmp_path, days, audits):
    from es2arc import search
    monkeypatch.setattr(search.catalog, "archived_days", lambda t, s, a, b: [x for x in days if a <= x[1] <= b])
    monkeypatch.setattr(search.catalog, "audit_search", lambda *a: audits.append(a))
    monkeypatch.setattr(search, "day_glob", lambda t, src, d: (tmp_path / f"source={src}/date={d}/*.parquet").as_posix())
    return search


def test_run_search_stops_early_in_time_order(tmp_path, monkeypatch):
    from es2arc.config import StorageConfig, TenantConfig
    audits = []
    days = _archive_days(tmp_path, 30, 30, ip_from_day=5)
    search = _patch_search(monkeypatch, tmp_path, days, audits)
    scanned = []
    real = search.windows

    def spy(ds, **kw):
        gen = real(ds, **kw)
        n = None
        while True:
            try:
                chunk = gen.send(n)
            except StopIteration:
                return
            scanned.extend(chunk)
            n = yield chunk
    monkeypatch.setattr(search, "windows", spy)
    tenant = TenantConfig(id="tt", name="t", storage=StorageConfig(bucket="b"))
    flt = SearchFilter(date_from=days[0][1], date_to=days[-1][1], ip="10.0.0.9", limit=40,
                       columns=["ts", "src_ip", "message"])
    table, cancelled = search.run_search(tenant, flt, actor_name="test")
    msgs = table.column("message").to_pylist()
    assert not cancelled and len(msgs) == 40
    assert msgs[0] == "m5-0" and msgs[-1] == "m6-9"            # zaman sırası korunur
    assert len(scanned) < len(days)                            # son günlere hiç bakılmadı
    assert len(audits) == 1 and audits[0][3] == 40 and audits[0][5] is not None  # tek kayıt, süreyle


def test_run_search_cancel_returns_partial(tmp_path, monkeypatch):
    from es2arc.config import StorageConfig, TenantConfig
    audits = []
    days = _archive_days(tmp_path, 6, 10)
    search = _patch_search(monkeypatch, tmp_path, days, audits)
    real = search.windows

    def cancel_after_first(ds, **kw):
        gen = real(ds, **kw)
        chunk = next(gen)
        yield chunk
        search.cancel("abc", "test")
        yield from gen
    monkeypatch.setattr(search, "windows", cancel_after_first)
    tenant = TenantConfig(id="tt", name="t", storage=StorageConfig(bucket="b"))
    flt = SearchFilter(date_from=days[0][1], date_to=days[-1][1], limit=1000, columns=["ts", "message"])
    table, cancelled = search.run_search(tenant, flt, actor_name="test", search_id="abc")
    assert cancelled and table.num_rows == 40                 # yalnız ilk parça (4 gün)
    assert search.progress("abc") is None
    assert "cancelled" in audits[0][2]


def test_query_words_and_lookups():
    from es2arc.searchindex import lookups, query_words
    assert query_words("Fatura-NO: AB12 x 8003bfd8-11aa") == ["fatura", "ab12", "8003bfd8", "11aa"]
    conds = lookups(ip="10.0.0.9", user="Ali", text="Connection timeo")
    assert conds == [("ip", "10.0.0.9", False), ("user", "ali", False),
                     ("w", "connection", False), ("w", "timeo", True)]
    assert lookups(text="timeout.") == [("w", "timeout", False)]  # sondaki ayraç: tam kelime


def test_run_search_uses_index_and_matches_full_scan(tmp_path, monkeypatch):
    from es2arc import searchindex
    from es2arc.config import StorageConfig, TenantConfig
    audits = []
    days = _archive_days(tmp_path, 8, 20, ip_from_day=6)
    search = _patch_search(monkeypatch, tmp_path, days, audits)
    local = fs.LocalFileSystem()
    paths = {}
    for src, d in days:
        files = sorted(p.as_posix() for p in (tmp_path / f"source={src}/date={d}").glob("*.parquet"))
        out = tmp_path / "_search-index" / f"source={src}" / f"date={d}.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        assert searchindex.build_file(local, files, out.as_posix()) > 0
        paths[(src, d)] = out.as_posix()
    tenant = TenantConfig(id="tt", name="t", storage=StorageConfig(bucket="b"))

    def run(flt, use_index):
        monkeypatch.setattr(searchindex, "valid_indexes",
                            lambda tid, ds: {k: v for k, v in paths.items() if k in set(ds)} if use_index else {})
        stats = {}
        table, _ = search.run_search(tenant, flt, actor_name="test", stats=stats)
        return (table.column("message").to_pylist() if table is not None else []), stats

    for flt in (SearchFilter(date_from=days[0][1], date_to=days[-1][1], ip="10.0.0.9", columns=["ts", "message"]),
                SearchFilter(date_from=days[0][1], date_to=days[-1][1], text="nothing-here", columns=["ts", "message"])):
        full, _ = run(flt, False)
        fast, stats = run(flt, True)
        assert fast == full
        assert stats["days_indexed"] == len(days) and stats["days_skipped"] >= 6, (stats, flt)
    # Kısa kelimeler (<3) indekslenmez: o metin indekssiz (tam tarama) aranır
    flt = SearchFilter(date_from=days[0][1], date_to=days[-1][1], text="M7-1", columns=["ts", "message"])
    fast, stats = run(flt, True)
    assert fast == ["m7-1", "m7-10", "m7-11", "m7-12", "m7-13", "m7-14", "m7-15", "m7-16", "m7-17", "m7-18", "m7-19"]
    assert stats["days_indexed"] == 0


def test_index_words_match_query_tokenizer():
    import pyarrow as pa
    from es2arc.searchindex import _words, query_words
    rows = ["Fatura NO:AB12 timeout", "xyz", "abc", None, "İSTANBUL çağrı 8003bfd8-11aa-4c5e",
            '{"Invoice":"F2025000123","ip":"10.0.0.5"}', ""]
    arr = pa.array(rows, pa.string()).slice(0)
    got = set(_words(arr).to_pylist())
    want = {w for r in rows if r for w in query_words(r)}
    assert got == want and "xyzabc" not in got  # satır sınırı ayraçtır
    assert {"fatura", "ab12", "timeout", "f2025000123", "8003bfd8", "4c5e"} <= got
    sliced = pa.array(["aaa bbb", "ccc ddd", "eee"]).slice(1, 1)
    assert set(_words(sliced).to_pylist()) == {"ccc", "ddd"}


def test_index_words_sliced_same_as_whole(monkeypatch):
    import pyarrow as pa
    from es2arc import searchindex
    rows = [f"row{i} token{i % 7} shared-word " + "x" * (i % 30) for i in range(200)] + [None, ""]
    arr = pa.array(rows)
    whole = set(searchindex._words(arr).to_pylist())
    monkeypatch.setattr(searchindex, "_SLICE_BYTES", 37)  # her dilim birkaç satır; uzun satır tek başına
    assert set(searchindex._words(arr).to_pylist()) == whole and "row199" in whole and "shared" in whole
