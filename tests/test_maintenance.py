import datetime as dt

from es2arc.config import TenantConfig
from es2arc.maintenance import _evaluate

UTC = dt.timezone.utc
TODAY = dt.date(2026, 10, 27)


def tenant(lock="none", es_days=90):
    return TenantConfig.model_validate({
        "id": "t1", "name": "T", "storage": {"bucket": "b"},
        "retention": {"es_days": es_days, "lock": lock},
        "sources": [{"name": "src", "url": "http://x", "indices": "app-*"}],
    })


def idx(days, is_write=False):
    return {"index_name": "app-2025.03", "docs": sum(days.values()), "pri_bytes": 100, "store_bytes": 100,
            "replicas": 0, "health": "green", "first_day": min(days), "last_day": max(days),
            "days": days, "computed_at": None, "is_write": is_write}


def job(rows, locked=True):
    return {"status": "verified", "rows_written": rows, "verified_at": dt.datetime(2026, 1, 1, tzinfo=UTC),
            "locked_until": dt.datetime(2030, 1, 1, tzinfo=UTC) if locked else None}


DAYS = {"2025-03-01": 10, "2025-03-02": 20}
JOBS = {dt.date(2025, 3, 1): job(10), dt.date(2025, 3, 2): job(25)}


def ev(t, i, jobs):
    t_ = t
    return _evaluate(t_, t_.sources[0], i, jobs, TODAY)


def test_fully_archived_old_index_is_deletable():
    r = ev(tenant(), idx(DAYS), JOBS)
    assert r["deletable"] and r["reasons"] == []


def test_write_index_and_recent_data_are_active():
    assert "active" in ev(tenant(), idx(DAYS, is_write=True), JOBS)["reasons"]
    recent = {"2026-10-26": 5}
    assert "active" in ev(tenant(), idx(recent), {dt.date(2026, 10, 26): job(5)})["reasons"]


def test_retention_not_reached():
    days = {"2026-09-01": 5}
    r = ev(tenant(es_days=90), idx(days), {dt.date(2026, 9, 1): job(5)})
    assert "retention" in r["reasons"] and not r["deletable"]


def test_missing_day_and_count_mismatch_block_delete():
    assert "not_archived" in ev(tenant(), idx(DAYS), {dt.date(2025, 3, 1): job(10)})["reasons"]
    short = {dt.date(2025, 3, 1): job(9), dt.date(2025, 3, 2): job(20)}
    assert "count_mismatch" in ev(tenant(), idx(DAYS), short)["reasons"]


def test_worm_requires_lock():
    unlocked = {dt.date(2025, 3, 1): job(10, locked=False), dt.date(2025, 3, 2): job(20)}
    assert "not_locked" in ev(tenant(lock="governance"), idx(DAYS), unlocked)["reasons"]
    assert ev(tenant(lock="none"), idx(DAYS), unlocked)["deletable"]


def test_failed_roundtrip_check_blocks_delete():
    failed = {"ok": False, "checked_at": dt.datetime(2026, 10, 26, tzinfo=UTC), "totals": {"sampled": 60, "mismatch": 2},
              "examples": [{"day": "2025-03-01", "id": "x", "fields": ["fields.User"]}]}
    r = ev(tenant(), {**idx(DAYS), "check": failed}, JOBS)
    assert not r["deletable"] and r["reasons"] == ["roundtrip_failed"]
    assert r["check"]["mismatch"] == 2
    passed = {**failed, "ok": True, "totals": {"sampled": 60, "mismatch": 0}}
    assert ev(tenant(), {**idx(DAYS), "check": passed}, JOBS)["deletable"]


def test_delete_refuses_index_with_untimed_docs():
    """Zaman alanı boş belgeler hiçbir güne düşmez; indeks silinirse kaybolurlar."""
    from unittest import mock

    import pytest

    from es2arc import maintenance

    t = tenant()
    es = mock.MagicMock()
    es.count.return_value = {"count": 31}  # günlerin toplamı 30
    with mock.patch.object(maintenance, "refresh"), \
            mock.patch.object(maintenance, "make_client", return_value=es), \
            mock.patch.object(maintenance, "_index_days", return_value=dict(DAYS)):
        with pytest.raises(ValueError, match="fall on days"):
            maintenance.delete_index(t, t.sources[0], "app-2025.03", "test")
    es.indices.delete.assert_not_called()


def _delete_with(es, index, indices="app-*"):
    from unittest import mock

    from es2arc import maintenance

    t = TenantConfig.model_validate({
        "id": "t1", "name": "T", "storage": {"bucket": "b"}, "retention": {"es_days": 90, "lock": "none"},
        "sources": [{"name": "src", "url": "http://x", "indices": indices}],
    })
    with mock.patch.object(maintenance, "refresh"), \
            mock.patch.object(maintenance, "make_client", return_value=es), \
            mock.patch.object(maintenance, "_index_days", return_value=dict(DAYS)):
        return maintenance.delete_index(t, t.sources[0], index, "test")


def _ds_es(backing):
    from unittest import mock

    es = mock.MagicMock()
    es.indices.resolve_index.return_value = {"data_streams": [{"name": "logs-x", "backing_indices": backing}]}
    es.cat.aliases.return_value = []
    es.count.return_value = {"count": 31}  # güvenlik sınavında durur; desen kontrolünü geçtiği görülür
    return es


def test_delete_accepts_data_stream_backing_index():
    """Data stream kaynağında (`logs-x`) alt indeks `.ds-logs-x-...` desene uymaz ama kaynağındır."""
    import pytest

    es = _ds_es([".ds-logs-x-2025.02.24-000003", ".ds-logs-x-2025.03.24-000004"])
    with pytest.raises(ValueError, match="fall on days"):  # desen kontrolünü geçti, sonraki sınava geldi
        _delete_with(es, ".ds-logs-x-2025.02.24-000003", indices="logs-x")
    es.indices.delete.assert_not_called()


def test_delete_refuses_data_stream_write_index_and_foreign_index():
    import pytest

    es = _ds_es([".ds-logs-x-2025.02.24-000003", ".ds-logs-x-2025.03.24-000004"])
    with pytest.raises(ValueError, match="current write index"):
        _delete_with(es, ".ds-logs-x-2025.03.24-000004", indices="logs-x")
    with pytest.raises(ValueError, match="does not match this source"):
        _delete_with(es, ".ds-logs-other-2025.02.24-000001", indices="logs-x")
    with pytest.raises(ValueError, match="invalid index name"):
        _delete_with(es, "logs-*", indices="logs-x")
    es.indices.delete.assert_not_called()
