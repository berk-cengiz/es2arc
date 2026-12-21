"""Yeni proje sihirbazının ES keşfi: ES'siz çalışan saf kurallar ve sahte bir ES ile uçtan uca."""

import datetime as dt

from es2arc import discover as d

D = dt.date


def _idx(name, docs=1000, size=10**6):
    return {"index": name, "docs": docs, "pri_bytes": size, "created": 0}


def test_parse_index_name_variants():
    assert d.parse_index_name("acme-shop_prod-2023-06-3")[:3] == ("acme-shop_prod", "acme-shop_prod-20*", "monthly-split")
    assert d.parse_index_name("acme-shop_prod-2023-06-3")[3] == (D(2023, 6, 1), D(2023, 7, 1))
    assert d.parse_index_name("logs-app-2024.01.15-000001")[2:] == ("daily", (D(2024, 1, 15), D(2024, 1, 16)))
    assert d.parse_index_name("x-2024.12")[3] == (D(2024, 12, 1), D(2025, 1, 1))
    assert d.parse_index_name("acmeapi-billing-prod--2024-01")[1] == "acmeapi-billing-prod--20*"
    assert d.parse_index_name("app-000003")[1:3] == ("app-0*", "rollover")
    assert d.parse_index_name("customer-a")[1:] == ("customer-a", "none", None)


def test_families_patterns_do_not_swallow_siblings():
    names = ["acme-shop_prod-2026-10-4", "acme-shop_prod-2026-11-1", "acme-shop_prod-size-2024-05-4",
             "acme-crm_prod-2026-10", "acme-crm_prod_scheduler-2024-11"]
    fams = d.group_families([_idx(n) for n in names])
    pats = {f.pattern: len(f.indices) for f in fams}
    assert pats == {"acme-shop_prod-20*": 2, "acme-shop_prod-size-20*": 1, "acme-crm_prod-20*": 1,
                    "acme-crm_prod_scheduler-20*": 1}
    assert d.pattern_overlaps(fams) == {}
    # tarihsiz ad deseni kardeşini yakalarsa uyarılır
    fams = d.group_families([_idx("app"), _idx("app-x-2024-01")])
    assert d.pattern_overlaps(fams) == {}
    over = d.pattern_overlaps([d.Family("a", "app*", "none", [_idx("app")]), d.Family("b", "app-x", "none", [_idx("app-x")])])
    assert over == {"app*": ["app-x"]}


def test_suggest_names_drops_common_project_prefix_and_transliterates():
    names = d.suggest_names(["acme-shop_prod", "acme-crm_prod", "acme-shop_prod_shop_engıne", "billing-prod"])
    assert names == ["shop-prod", "crm-prod", "shop-prod-shop-engine", "billing-prod"]
    assert d.suggest_names(["app_x", "app_x"]) == ["app-x", "app-x-2"]


def test_field_detection():
    fields = {"@timestamp": "date", "messageTemplate": "text", "level": "text", "fields.IP_ADDRESS": "text",
              "fields.KULLANICI_ID": "long", "fields.PATH": "text", "fields.RESPONSE_STATUS": "text",
              "fields.Body.inner.Path": "text", "fields.Authorization": "text", "fields.TC_KIMLIK_NO": "long",
              "fields.CreatedAt": "date"}
    assert d.detect_profile(fields) == "serilog"
    ts, dates = d.pick_timestamp(fields)
    assert ts == "@timestamp" and set(dates) == {"@timestamp", "fields.CreatedAt"}
    sug = d.suggest_fields(fields, "serilog")
    assert sug["src_ip"] == ["fields.IP_ADDRESS"] and sug["user"] == ["fields.KULLANICI_ID"]
    assert sug["url"] == ["fields.PATH"]  # derindeki aynı adlı alan önerilmez
    assert sug["status"] == ["fields.RESPONSE_STATUS"]
    assert {"fields.Authorization", "fields.TC_KIMLIK_NO"} <= set(d.sensitive_fields(fields))
    assert d.pick_timestamp({"msg": "text"}) == (None, [])
    assert d.detect_profile({"log.level": "keyword", "@timestamp": "date"}) == "ecs"


def test_test_day_and_spill_and_settings():
    today = D(2026, 11, 9)
    hist = [(D(2026, 11, 1) + dt.timedelta(days=i), n) for i, n in enumerate([900, 1000, 950, 980, 100, 120, 990, 1000, 300])]
    # 8 ve 9 Kasım dünden yeni değil; 7 Kasım (1000) zirvenin yarısını geçiyor
    assert d.pick_test_day(hist, today) == D(2026, 11, 7)
    assert d.pick_test_day([(D(2026, 11, 8), 5)], today) is None
    utc = dt.timezone.utc
    idx = [{"index": "a-2024-01", "period": (D(2024, 1, 1), D(2024, 2, 1))},
           {"index": "a-2024-02", "period": (D(2024, 2, 1), D(2024, 3, 1))}]
    per = {"a-2024-01": (dt.datetime(2024, 1, 1, tzinfo=utc), dt.datetime(2024, 2, 2, 5, tzinfo=utc)),  # 1 gün: olağan
           "a-2024-02": (dt.datetime(2024, 2, 1, tzinfo=utc), dt.datetime(2024, 7, 1, tzinfo=utc))}
    assert [s["index"] for s in d.spill_check(per, idx)] == ["a-2024-02"]
    s = d.read_settings(pri_bytes=30 * 10**9, docs=10**6, days=30)
    assert s["parallel_slices"] == 2 and s["batch_size"] == 500
    assert d.read_settings(10**6, 10**4, 10)["parallel_slices"] == 1


class _NS:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


class FakeES:
    """discover()'ın kullandığı uç noktaların küçük bir taklidi."""

    def __init__(self):
        ms = lambda y, m, dd: int(dt.datetime(y, m, dd, tzinfo=dt.timezone.utc).timestamp() * 1000)  # noqa: E731
        self.ms = ms
        self.cluster = _NS(health=lambda: {"status": "yellow", "number_of_nodes": 1, "unassigned_shards": 4})
        self.cat = _NS(
            allocation=lambda **kw: [{"disk.used": "850", "disk.total": "1000"}],
            indices=lambda **kw: [
                {"index": "app-prod-2026-10", "docs.count": "5000", "pri.store.size": "50000000", "creation.date": "1"},
                {"index": "app-prod-2026-11", "docs.count": "3000", "pri.store.size": "30000000", "creation.date": "2"},
                {"index": "nodate", "docs.count": "10", "pri.store.size": "100", "creation.date": "1"},
                {"index": ".kibana_1", "docs.count": "1", "pri.store.size": "1", "creation.date": "1"},
            ])
        self.ilm = _NS(explain_lifecycle=lambda **kw: {"indices": {}}, get_lifecycle=lambda: {})
        maps = {"app-prod-2026-11": {"properties": {"@timestamp": {"type": "date"}, "messageTemplate": {"type": "text"},
                                                    "fields": {"properties": {"IpAddress": {"type": "text"}}}}},
                "nodate": {"properties": {"msg": {"type": "text"}}}}
        self.indices = _NS(get_mapping=lambda index: {index: {"mappings": maps[index]}},
                           get_data_stream=lambda name: {"data_streams": []})

    def info(self):
        return {"cluster_name": "c", "version": {"number": "8.7.0"}}

    def search(self, index, size, aggs, query=None, **kw):
        if "d" in aggs:
            return {"aggregations": {"d": {"buckets": [
                {"key_as_string": f"2026-11-0{i}T00:00:00.000Z", "doc_count": 100} for i in range(1, 8)]}}}
        return {"aggregations": {"mn": {"value": self.ms(2026, 10, 1)}, "mx": {"value": self.ms(2026, 11, 7)},
                                 "idx": {"buckets": [
                                     {"key": "app-prod-2026-10", "mn": {"value": self.ms(2026, 10, 1)}, "mx": {"value": self.ms(2026, 11, 1)}},
                                     {"key": "app-prod-2026-11", "mn": {"value": self.ms(2026, 11, 1)}, "mx": {"value": self.ms(2026, 11, 7)}}]}}}

    def count(self, index, query, **kw):
        return {"count": 0}


def test_discover_end_to_end_with_fake_es():
    res = d.discover(FakeES(), today=D(2026, 11, 9))
    assert any("single node" in w for w in res["cluster"]["warnings"])
    assert any("85%" in w for w in res["cluster"]["warnings"])
    fams = {f["pattern"]: f for f in res["families"]}
    assert set(fams) == {"app-prod-20*", "nodate"}  # sistem indeksi yok
    app = fams["app-prod-20*"]
    assert app["status"] == "ok" and app["selected"] and app["timestamp_field"] == "@timestamp"
    assert app["profile"] == "serilog" and app["test_day"] == "2026-11-07" and app["first_day"] == "2026-10-01"
    assert app["docs"] == 8000 and app["spill_count"] == 0
    nd = fams["nodate"]
    assert nd["status"] == "blocked" and not nd["selected"]
    assert any("No date-type field" in b for b in nd["blocked"])
