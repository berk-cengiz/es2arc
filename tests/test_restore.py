import base64
import copy
import datetime as dt
import json
from unittest import mock

import pytest
from pyarrow import fs

from es2arc import restore, storage
from es2arc.blobs import BlobNoter
from es2arc.config import SourceConfig, StorageConfig, TenantConfig
from es2arc.profiles import resolve_mapping
from es2arc.restore import compare, rebuild_source
from es2arc.transform import COPIED_KEY, hit_to_row
from es2arc.writer import DayWriter

SERILOG = resolve_mapping("serilog")


def _hit(source: dict, ms: int = 1733097858042, i: str = "1") -> dict:
    return {"_index": "logs-2024-12", "_id": i, "sort": [ms, 1], "_source": copy.deepcopy(source)}


@pytest.mark.parametrize("source", [
    # serilog: +03:00 ofsetli, 7 haneli zaman (özgün metin raw'da kalmalı)
    {"@timestamp": "2024-12-02T03:04:18.0426325+03:00", "level": "Information", "message": "ok",
     "fields": {"RequestPath": "/api/x", "IpAddress": "10.0.0.1", "StatusCode": 200, "Other": 1}},
    # kanonik zaman metni taşınır
    {"@timestamp": "2024-12-01T22:04:18.042Z", "message": "m"},
    # ikincil aday yol (Uri), sayı tipi kullanıcı, metin durum kodu
    {"@timestamp": "2024-12-01T22:04:18.042Z", "fields": {"Uri": "/u", "UserName": 42, "StatusCode": "404"}},
    # noktalı düz anahtar
    {"@timestamp": "2024-12-01T22:04:18.042Z", "fields.RequestPath": "/flat", "message": "x"},
    # ilk yol ve ikincil yol birlikte, aynı değer
    {"@timestamp": "2024-12-01T22:04:18.042Z", "fields": {"RequestPath": "/a", "Path": "/a"}},
])
def test_rebuild_is_exact(source):
    row = hit_to_row(_hit(source), SERILOG, "@timestamp")
    assert rebuild_source(row, SERILOG, "@timestamp") == source


def test_offset_timestamp_kept_and_copied_columns_marked():
    src = {"@timestamp": "2024-12-02T03:04:18.0426325+03:00", "fields": {"Uri": "/u", "StatusCode": "404"}}
    row = hit_to_row(_hit(src), SERILOG, "@timestamp")
    raw = json.loads(row["raw"])
    assert raw["@timestamp"] == src["@timestamp"]
    assert row["url"] == "/u" and row["status"] == 404
    assert sorted(raw[COPIED_KEY]) == ["status", "url"]


def test_canonical_fields_not_duplicated():
    src = {"@timestamp": "2024-12-01T22:04:18.042Z", "message": "m", "fields": {"RequestPath": "/a"}}
    row = hit_to_row(_hit(src, 1733090658042), SERILOG, "@timestamp")  # 2024-12-01T22:04:18.042Z
    assert row["raw"] is None


def test_compare_accepts_v1_precision_and_blob_notes():
    orig = {"@timestamp": "2024-12-02T03:04:18.0426325+03:00", "message": "m"}
    v1 = {"@timestamp": "2024-12-02T00:04:18.042Z", "message": "m"}
    assert compare(orig, v1, "@timestamp", None, 1) == "ts_precision"
    assert compare(orig, v1, "@timestamp", None, 2) == "mismatch"
    blob = base64.b64encode(bytes([0x89]) + b"PNG" + bytes(400)).decode()
    noter = BlobNoter()
    with_blob = {"message": "m", "img": blob}
    assert compare(with_blob, noter.obj(with_blob), "@timestamp", BlobNoter(), 2) == "blob"
    assert compare(with_blob, {"message": "m", "img": "başka"}, "@timestamp", BlobNoter(), 2) == "mismatch"


@pytest.fixture
def archived_day(tmp_path, monkeypatch):
    """Yerel dosya sisteminde arşivlenmiş bir gün."""
    tenant = TenantConfig(id="proja", name="A", storage=StorageConfig(bucket=tmp_path.as_posix()),
                          sources=[SourceConfig(name="prod-es", url="http://es", indices="logs-*", profile="serilog")])
    source = tenant.sources[0]
    day = dt.date(2024, 12, 2)
    local = fs.LocalFileSystem()
    monkeypatch.setattr(storage, "open_fs", lambda _st: local)
    ddir = storage.day_dir(tenant.storage, source.name, day)
    local.create_dir(ddir)
    sources = [{"@timestamp": f"2024-12-02T03:04:{i:02d}.0426325+03:00", "message": f"m{i}",
                "fields": {"RequestPath": f"/p{i}"}} for i in range(5)]
    w = DayWriter(local, ddir, rows_per_file=3)
    w.add([hit_to_row(_hit(s, 1733097858042 + i, str(i)), SERILOG, "@timestamp") for i, s in enumerate(sources)])
    files = w.close()
    storage.write_json(local, storage.manifest_path(tenant.storage, source.name, day), {
        "schema_version": 2, "es_count": 5, "es": {"timestamp_field": "@timestamp"},
        "mapping": {"profile": "serilog", "fields": SERILOG},
        "files": [{"name": f["name"], "rows": f["rows"]} for f in files]})
    monkeypatch.setattr(restore.catalog, "get_job",
                        lambda *a: {"status": "verified", "rows_written": 5})
    return tenant, source, day, sources


def test_restore_day_writes_same_ids_and_sources(archived_day, monkeypatch):
    tenant, source, day, sources = archived_day
    es = mock.Mock()
    es.indices.exists.return_value = False
    sent = []

    def fake_bulk(_es, actions, **kw):
        for a in actions:
            sent.append(a)
            yield (a["_id"] != "4"), ({"create": {"status": 409}} if a["_id"] == "4" else {"create": {"status": 201}})
    monkeypatch.setattr(restore, "make_client", lambda _s: es)
    monkeypatch.setattr(restore.helpers, "streaming_bulk", fake_bulk)
    r = restore.restore_day(tenant, source, day, index_prefix="restored-")
    assert r.status == "ok" and r.created == 4 and r.existed == 1
    assert {a["_index"] for a in sent} == {"restored-logs-2024-12"}
    assert {a["_op_type"] for a in sent} == {"create"}
    assert sorted((a["_id"], json.dumps(a["_source"], sort_keys=True)) for a in sent) == \
        sorted((str(i), json.dumps(s, sort_keys=True)) for i, s in enumerate(sources))
    assert any("no mapping record" in w for w in r.warnings)


def test_restore_creates_index_from_saved_mapping_without_ilm(archived_day, monkeypatch):
    tenant, source, day, _ = archived_day
    local = storage.open_fs(tenant.storage)
    local.create_dir(storage.index_meta_path(tenant.storage, source.name, "x").rsplit("/", 1)[0])
    storage.write_json(local, storage.index_meta_path(tenant.storage, source.name, "logs-2024-12"), {
        "mappings": {"properties": {"message": {"type": "text"}}},
        "settings": {"index": {"number_of_shards": "1", "uuid": "x", "creation_date": "1",
                               "lifecycle": {"name": "delete-90d"}, "provided_name": "logs-2024-12"}}})
    es = mock.Mock()
    es.indices.exists.return_value = False
    monkeypatch.setattr(restore, "make_client", lambda _s: es)
    monkeypatch.setattr(restore.helpers, "streaming_bulk",
                        lambda _es, actions, **kw: ((True, {"create": {"status": 201}}) for _ in actions))
    r = restore.restore_day(tenant, source, day)
    assert r.status == "ok" and r.created == 5
    es.indices.create.assert_called_once_with(
        index="logs-2024-12", mappings={"properties": {"message": {"type": "text"}}},
        settings={"index": {"number_of_shards": "1"}})


def test_restore_unknown_target_rejected(archived_day):
    tenant, source, day, _ = archived_day
    with pytest.raises(KeyError):
        restore.restore_day(tenant, source, day, target="yok")
