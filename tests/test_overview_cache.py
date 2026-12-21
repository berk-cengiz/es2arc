import contextlib
import threading
from unittest import mock

from es2arc import catalog, overview


@contextlib.contextmanager
def _no_db():
    yield


def _reset(monkeypatch, builds):
    monkeypatch.setattr(overview, "_CACHE", {"data": None, "at": 0.0, "gen": 0})
    monkeypatch.setattr(overview, "_BUILD_LOCK", threading.Lock())
    monkeypatch.setattr(overview.catalog, "shared_connection", _no_db)

    def build():
        builds.append(1)
        return {"n": len(builds)}
    monkeypatch.setattr(overview, "build", build)


def test_cached_build_serves_cache_then_refreshes_in_background(monkeypatch):
    builds = []
    _reset(monkeypatch, builds)
    clock = [1000.0]
    monkeypatch.setattr(overview.time, "monotonic", lambda: clock[0])

    assert overview.cached_build() == {"n": 1}          # ilk istek: hesaplanır
    assert overview.cached_build() == {"n": 1}          # taze: yeniden hesaplanmaz
    assert len(builds) == 1

    started = []
    monkeypatch.setattr(overview.threading, "Thread",
                        lambda target, **kw: mock.Mock(start=lambda: (started.append(1), target())))
    clock[0] += overview.CACHE_SECONDS + 1
    assert overview.cached_build() == {"n": 1}          # bayat: eski sonuç hemen döner
    assert started == [1] and len(builds) == 2          # yenisi arka planda hesaplandı
    assert overview.cached_build() == {"n": 2}


def test_invalidate_forces_fresh_build_and_drops_inflight_result(monkeypatch):
    builds = []
    _reset(monkeypatch, builds)
    assert overview.cached_build() == {"n": 1}
    overview.invalidate()
    assert overview.cached_build() == {"n": 2}

    # hesap sürerken invalidate gelirse o hesabın sonucu saklanmaz
    def slow_build():
        overview.invalidate()
        return {"n": "eski"}
    monkeypatch.setattr(overview, "build", slow_build)
    overview._refresh()
    assert overview._CACHE["data"] is None


def test_shared_connection_reuses_one_connection(monkeypatch):
    conns = []

    @contextlib.contextmanager
    def fake_connect(*a, **kw):
        c = mock.Mock(name=f"conn{len(conns)}", autocommit=kw.get("autocommit"))
        conns.append(c)
        yield c
    monkeypatch.setattr(catalog.psycopg, "connect", fake_connect)
    monkeypatch.setattr(catalog, "database_url", lambda: "postgresql://x")

    with catalog.shared_connection():
        with catalog.connect() as a, catalog.connect() as b:
            assert a is b
        with catalog.shared_connection():               # iç içe: yeni bağlantı açılmaz
            with catalog.connect() as c:
                assert c is a
    assert len(conns) == 1 and conns[0].autocommit is True
    with catalog.connect() as d:                         # blok dışında: normal, yeni bağlantı
        assert d is not a
    assert len(conns) == 2
