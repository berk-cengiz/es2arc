import base64
import hashlib
import json

import pyarrow as pa
import pytest

from es2arc.blobs import NOTE_RE, BlobNoter, BlobStats
from es2arc.config import BlobPolicy, SourceConfig
from es2arc.profiles import resolve_mapping
from es2arc.recompact import _apply_blobs
from es2arc.transform import hit_to_row, rows_to_table

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4
PDF = b"%PDF-1.7\n" + b"x" * 900


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def test_png_data_uri_becomes_note():
    n = BlobNoter()
    out = n.text(f'<img src="data:image/png;base64,{b64(PNG)}">')
    m = NOTE_RE.search(out)
    assert m and out.startswith('<img src="data:image/png;base64,{{blob:')
    assert m.group(1) == hashlib.sha256(PNG).hexdigest()
    assert int(m.group(2)) == len(PNG)
    assert m.group(3) == "png"
    assert n.stats.noted == 1 and n.stats.by_kind == {"png": 1}


def test_hex_signature_becomes_der_note():
    der = b"\x30\x82\x05\x00" + bytes(range(200))
    out = BlobNoter().text(f"/Contents <{der.hex()}>")
    assert NOTE_RE.search(out).group(3) == "der"


def test_keep_kinds_leaves_blob_inline():
    text = b64(PDF)
    n = BlobNoter(keep_kinds=["pdf"])
    assert n.text(text) == text
    assert n.stats.noted == 0


@pytest.mark.parametrize("text", [
    "/api/" + "/".join(["segment"] * 40),           # uzun URL yolu: '/' oranı yüksek
    "A" * 201,                                        # 4'e bölünmüyor, geçerli base64 değil
    "short",
])
def test_non_blob_text_untouched(text):
    assert BlobNoter().text(text) == text


def test_repeated_blob_noted_each_time_with_same_hash():
    n = BlobNoter()
    out = n.text(f"{b64(PNG)} ve yine {b64(PNG)}")
    hashes = [m.group(1) for m in NOTE_RE.finditer(out)]
    assert len(hashes) == 2 and hashes[0] == hashes[1]
    assert n.stats.noted == 2


def test_note_is_idempotent():
    n = BlobNoter()
    once = n.text(b64(PNG))
    assert n.text(once) == once


def test_hit_to_row_notes_blobs_in_message_and_raw():
    hit = {"_index": "i", "_id": "1", "sort": [1751328000000],
           "_source": {"message": f"Dosya {b64(PDF)}",
                       "fields": {"DOSYA_BASE64": b64(PNG), "FATURA_NO": "F1"}}}
    noter = BlobNoter()
    row = hit_to_row(hit, resolve_mapping("serilog"), "@timestamp", noter)
    assert NOTE_RE.search(row["message"]).group(3) == "pdf"
    raw = json.loads(row["raw"])
    assert NOTE_RE.fullmatch(raw["fields"]["DOSYA_BASE64"])
    assert raw["fields"]["FATURA_NO"] == "F1"
    assert noter.stats.by_kind == {"pdf": 1, "png": 1}


def test_apply_blobs_on_existing_table():
    hit = {"_index": "i", "_id": "1", "sort": [1751328000000],
           "_source": {"message": b64(PNG), "fields": {"X": b64(PDF)}}}
    table = rows_to_table([hit_to_row(hit, resolve_mapping("serilog"), "@timestamp")])
    src = SourceConfig(name="src", url="http://x", indices="i")
    stats = BlobStats()
    out = _apply_blobs(table, src, stats)
    assert out.schema == table.schema
    assert NOTE_RE.fullmatch(out.column("message")[0].as_py())
    assert stats.noted == 2

    keep = src.model_copy(update={"blobs": BlobPolicy(mode="keep")})
    assert _apply_blobs(table, keep, BlobStats()).equals(table)


def test_sort_by_validation():
    with pytest.raises(ValueError):
        SourceConfig(name="src", url="http://x", indices="i", sort_by=["nope"])
    assert SourceConfig(name="src", url="http://x", indices="i", sort_by=["url", "ts"]).sort_by == ["url", "ts"]


def test_note_cache_does_not_keep_payloads():
    n = BlobNoter()
    first = n.text(b64(PNG))
    assert n.text(b64(PNG)) == first and n.stats.noted == 2       # served from the cache
    assert all(isinstance(k, bytes) and len(k) <= 32 for k in n._cache)
