import datetime as dt
import json

import pytest

from es2arc.profiles import resolve_mapping
from es2arc.transform import ARROW_SCHEMA, extract, hit_to_row, parse_ts, rows_to_table

UTC = dt.timezone.utc


def test_nested_ecs_fields_extracted_and_removed_from_raw():
    hit = {
        "_index": "logs-a", "_id": "1", "sort": [1751328000123, 7],
        "_source": {
            "@timestamp": "2025-07-01T00:00:00.123Z",
            "source": {"ip": "10.0.0.1", "port": 5555},
            "user": {"name": "ali"},
            "event": {"action": "login"},
            "http": {"response": {"status_code": 200}},
            "message": "ok",
        },
    }
    row = hit_to_row(hit, resolve_mapping("ecs"), "@timestamp")
    assert row["ts"] == dt.datetime(2025, 7, 1, 0, 0, 0, 123000, tzinfo=UTC)
    assert row["src_ip"] == "10.0.0.1"
    assert row["user"] == "ali"
    assert row["action"] == "login"
    assert row["status"] == 200
    assert row["message"] == "ok"
    # Çıkarılan alanlar raw'da tekrar edilmez, geri kalanlar korunur; boş üst nesneler silinir.
    assert json.loads(row["raw"]) == {"source": {"port": 5555}}


def test_dotted_flat_keys_are_resolved():
    source = {"source.ip": "1.2.3.4", "user": {"name": "veli"}}
    copied = []
    out = extract(source, resolve_mapping("ecs"), copied)
    assert out["src_ip"] == "1.2.3.4" and out["user"] == "veli"
    # noktalı düz anahtar birebir geri kurulamaz: kolona kopyalanır, raw'da kalır
    assert source == {"source.ip": "1.2.3.4"} and copied == ["src_ip"]


def test_overrides_take_precedence_over_profile():
    mapping = resolve_mapping("generic", {"src_ip": ["clientIp"]})
    assert mapping["src_ip"][0] == "clientIp"
    src = {"ip": "9.9.9.9", "clientIp": "1.1.1.1"}
    assert extract(src, mapping)["src_ip"] == "1.1.1.1"
    assert src == {"ip": "9.9.9.9"}


def test_unknown_override_column_rejected():
    with pytest.raises(KeyError):
        resolve_mapping("ecs", {"nope": ["x"]})


def test_non_numeric_status_stays_in_raw():
    src = {"status": "OK", "user": "x"}
    out = extract(src, resolve_mapping("generic"))
    assert out["status"] is None
    assert src == {"status": "OK"}


def test_string_status_coerced():
    assert extract({"statusCode": "404"}, resolve_mapping("generic"))["status"] == 404


def test_non_scalar_values_not_extracted():
    src = {"user": {"id": 5, "roles": ["a"]}}
    out = extract(src, resolve_mapping("generic"))
    assert out["user"] is None and "user" in src


@pytest.mark.parametrize("value,expected", [
    (0, dt.datetime(1970, 1, 1, tzinfo=UTC)),
    ("1000", dt.datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC)),
    ("2025-07-01T10:00:00Z", dt.datetime(2025, 7, 1, 10, tzinfo=UTC)),
    ("2025-07-01T10:00:00", dt.datetime(2025, 7, 1, 10, tzinfo=UTC)),
    ("2025-07-01T13:00:00+03:00", dt.datetime(2025, 7, 1, 10, tzinfo=UTC)),
    ("çöp", None),
])
def test_parse_ts(value, expected):
    assert parse_ts(value) == expected


def test_ts_falls_back_to_source_when_no_sort():
    hit = {"_source": {"timestamp": "2025-07-01T10:00:00Z", "msg": "x"}}
    row = hit_to_row(hit, resolve_mapping("generic"), "timestamp")
    assert row["ts"] == dt.datetime(2025, 7, 1, 10, tzinfo=UTC)
    # kanonik olmayan zaman metni (ms yok) ve ikincil yoldaki mesaj raw'da kalır
    raw = json.loads(row["raw"])
    assert raw["timestamp"] == "2025-07-01T10:00:00Z" and raw["msg"] == "x"


def test_rows_to_table_matches_schema():
    hit = {"_index": "i", "_id": "1", "sort": [0], "_source": {"message": "m"}}
    table = rows_to_table([hit_to_row(hit, resolve_mapping("ecs"), "@timestamp")])
    assert table.schema == ARROW_SCHEMA
    assert table.num_rows == 1
