import datetime as dt
from types import SimpleNamespace

from es2arc import progress


def _tenant(tid, sources):
    srcs = [SimpleNamespace(name=n, url=u) for n, u in sources]

    def source(name):
        for s in srcs:
            if s.name == name:
                return s
        raise KeyError(name)

    return SimpleNamespace(id=tid, name=tid.title(), sources=srcs, source=source)


TODAY = dt.date(2026, 11, 26)
D = lambda n: TODAY - dt.timedelta(days=n)  # noqa: E731


def test_groups_split_by_server_and_eta():
    tenants = {"e": _tenant("e", [("a", "http://es-a.example:9200"), ("b", "http://es-b.example:9200")]),
               "h": _tenant("h", [("c", "http://h:9200")])}
    # a: 10 gün × 100 kayıt eksik, günde 10 yeni kayıt; son 7 günde 7×110 aktarılmış -> net 100/gün
    counts = {("e", "a"): {**{D(100 + i): 100 for i in range(10)}, **{D(i): 10 for i in range(1, 10)}},
              ("e", "b"): {D(5): 50}, ("h", "c"): {D(3): 7}}
    done = {("e", "a"): {D(i) for i in range(1, 10)}, ("e", "b"): {D(5)}, ("h", "c"): set()}
    archived = {("e", "a"): 1000, ("e", "b"): 50, ("h", "c"): 0}
    recent = {("e", "a"): 770}
    loads = {"http://es-a.example:9200": {"reason": "sakin", "status": "green", "cap": None, "block": False}}
    out = progress.progress_groups(TODAY, tenants, counts, done, archived, recent, loads,
                                   {"http://es-a.example:9200": 4})
    by = {(g["tenant_id"], g["server"]): g for g in out}
    a = by[("e", "es-a.example")]
    assert a["remaining_rows"] == 1000 and a["remaining_days"] == 10
    assert a["rate_rows"] == 110 and a["inflow_rows"] == 10 and a["eta_days"] == 10
    assert a["eta"] == (TODAY + dt.timedelta(days=10)).isoformat()
    assert a["bottleneck"]["source_name"] == "a" and a["load"]["peak_cap"] == 4
    assert abs(a["pct"] - 0.5) < 1e-9
    b = by[("e", "es-b.example")]
    assert b["remaining_rows"] == 0 and b["eta_days"] == 0 and b["bottleneck"] is None and b["load"] is None
    c = by[("h", None)]  # tek sunuculu projede sunucu adı yok
    assert c["remaining_rows"] == 7 and c["eta_days"] is None  # hız yok -> tahmin yok


def test_projection_groups():
    t = _tenant("e", [("a", "u1"), ("b", "u1"), ("c", "u2")])
    t.retention = SimpleNamespace(archive_years=5)
    groups = [
        {"tenant_id": "e", "tenant_name": "E", "url": "u1", "server": "u1", "sources": [
            {"source_name": "a", "remaining_rows": 100, "inflow_rows": 10},
            {"source_name": "b", "remaining_rows": 0, "inflow_rows": 0}]},
        {"tenant_id": "e", "tenant_name": "E", "url": "u2", "server": "u2", "sources": [
            {"source_name": "c", "remaining_rows": 0, "inflow_rows": 1}]},
    ]
    # a: 1000 bayt / 100 kayıt = 10 bayt/kayıt; b: arşivde kaydı yok -> sunucu ortalaması
    out = progress.projection_groups({"e": t}, groups, {("e", "a"): (1000, 100), ("e", "c"): (50, 10)})
    u1 = next(g for g in out if g["url"] == "u1")
    a = next(s for s in u1["sources"] if s["source_name"] == "a")
    assert a["caught_up_bytes"] == 2000 and a["daily_bytes"] == 100
    assert a["projected_bytes"] == 100 * 365 * 5 and a["growing"]
    assert u1["current_bytes"] == 1000 and u1["monthly_bytes"] == 3000
    b = next(s for s in u1["sources"] if s["source_name"] == "b")
    assert b["bytes_per_row"] == 10 and not b["growing"] and b["projected_bytes"] == 0
    assert out[0]["url"] == "u1"
