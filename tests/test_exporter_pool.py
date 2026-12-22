import multiprocessing as mp
import os

from es2arc.exporter import _pool_lost_worker, _pool_pids


def _die(_):
    os._exit(9)  # OOM'da çekirdeğin süreci öldürmesi gibi: sonuç hiç dönmez


def _ok(x):
    return x


def test_pool_detects_killed_slice_process():
    ctx = mp.get_context("spawn")
    pool = ctx.Pool(processes=2)
    try:
        pids = _pool_pids(pool)
        assert pool.apply_async(_ok, (1,)).get(timeout=60) == 1
        assert not _pool_lost_worker(pool, pids)
        r = pool.apply_async(_die, (1,))
        for _ in range(600):
            if _pool_lost_worker(pool, pids):
                break
            r.wait(0.1)
        assert _pool_lost_worker(pool, pids) and not r.ready()  # sonuç asla gelmez; algı şart
    finally:
        pool.terminate()
        pool.join()


def _fake_slice(job):
    import pathlib
    import time as _t
    started = _t.time()
    _t.sleep(0.5)
    # Marks the slice as finished, so the test can raise the limit at a fixed point instead of a wall-clock time.
    pathlib.Path(os.environ["ES2ARC_TEST_SLICE_DIR"], str(job["slice_id"])).touch()
    return {"slice_id": job["slice_id"], "window": job.get("window"), "started": started}


def test_read_day_staggers_slices_with_limit(monkeypatch, tmp_path):
    """Mesaide açılan iş: dilimler sınır kadar eşzamanlı başlar, sınır artınca kalanlar da başlar."""
    import datetime as dt
    import time

    from es2arc import exporter
    from es2arc.config import SourceConfig, TenantConfig
    tenant = TenantConfig.model_validate({"id": "t1", "name": "T",
                                          "storage": {"endpoint": "http://x:9000", "bucket": "b"}})
    src = SourceConfig.model_validate({"name": "src-a", "url": "http://es:9200", "indices": "a-*",
                                       "parallel_slices": 4})
    day = dt.date(2025, 4, 22)
    t0 = dt.datetime(2025, 4, 22, tzinfo=dt.timezone.utc)
    wins = [(t0 + dt.timedelta(hours=6 * i), t0 + dt.timedelta(hours=6 * (i + 1))) for i in range(4)]
    monkeypatch.setattr(exporter, "hourly_counts", lambda *a: {})
    monkeypatch.setattr(exporter, "split_day", lambda *a: wins)
    monkeypatch.setattr(exporter, "open_pit", lambda *a: "pit")
    monkeypatch.setattr(exporter, "close_pit", lambda *a: None)
    monkeypatch.setattr(exporter, "_export_slice_safe", _fake_slice)
    monkeypatch.setenv("ES2ARC_TEST_SLICE_DIR", str(tmp_path))
    begin = time.time()

    def cap() -> int:
        return 4 if len(list(tmp_path.iterdir())) >= 2 else 1  # business hours end after two slices

    res = exporter._read_day(tenant, src, day, None, 9, 100, lambda *_: None, cap)
    assert [r["slice_id"] for r in res] == [0, 1, 2, 3]
    starts = sorted(r["started"] - begin for r in res)
    assert starts[1] - starts[0] >= 0.4  # sınır 1 iken sırayla
    assert starts[3] - starts[2] < 0.4  # sınır 4 olunca kalanlar birlikte


def test_memory_failures_are_recognised():
    from es2arc.exporter import SliceError, SliceLost, _export_slice_safe, out_of_memory
    assert out_of_memory(SliceLost("x")) and out_of_memory(MemoryError())
    try:
        _export_slice_safe({"slice_id": 1, "tenant": None})   # fails while parsing: not a memory error
    except SliceError as exc:
        assert not out_of_memory(exc)
    assert out_of_memory(SliceError("slice 1: MemoryError: "))
    assert not out_of_memory(RuntimeError("ES down"))
