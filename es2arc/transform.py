"""ES hit'lerini çekirdek şemaya dönüştürür.

Çekirdek kolonlara çıkarılan alanlar `_source`'tan silinir, kalan her şey `raw` kolonunda
JSON olarak saklanır. Böylece tekrar eden alanlar iki kez saklanmaz; orijinal doküman manifest'teki
eşleme ile yeniden kurulur (bkz. es2arc/restore.py).

Şema 2 (kayıpsız): bir alan `_source`'tan yalnız birebir geri kurulabiliyorsa taşınır:
  - zaman alanı: değeri `format_ts(ts)` ile aynı metinse (ör. "+03:00" ofsetli ya da 7 haneli
    kesirli değer raw'da kalır, ts kolonu yine dolar)
  - ana kolonlar: profildeki İLK aday yoldan, iç içe (noktalı düz anahtar değil) ve doğal tipte
    (status için int, diğerleri için str) ise. Aksi halde değer kolona kopyalanır, raw'da da kalır
    ve kolon adı raw'daki `COPIED_KEY` listesine yazılır; geri kurma o kolonu tekrar eklemez.
Şema 1'de alan hangi aday yoldan/tipten gelirse gelsin taşınıyordu; zaman milisaniyeye ve UTC'ye
indirgeniyordu.
"""

from __future__ import annotations

import datetime as dt
import json

import orjson
from typing import Any

import pyarrow as pa

from .blobs import BlobNoter
from .profiles import CORE_FIELDS

SCHEMA_VERSION = 2

# raw JSON'da: kolona kopyalanan (taşınmayan) ana kolonların listesi
COPIED_KEY = "_es2arc_copied"

ARROW_SCHEMA = pa.schema([
    pa.field("ts", pa.timestamp("ms", tz="UTC")),
    *[
        pa.field(name, pa.int32() if name == "status" else pa.string())
        for name in CORE_FIELDS
    ],
    pa.field("raw", pa.string()),
    pa.field("es_index", pa.string()),
    pa.field("es_id", pa.string()),
])

_SCALARS = (str, int, float, bool)


def _find(obj: dict, parts: list[str]) -> tuple[dict, str] | None:
    """Yolu çözer, (değeri tutan dict, anahtar) döner. Düz ve iç içe anahtarları birlikte destekler."""
    for i in range(len(parts), 0, -1):
        key = ".".join(parts[:i])
        if key not in obj:
            continue
        rest = parts[i:]
        if not rest:
            return obj, key
        child = obj[key]
        if isinstance(child, dict):
            found = _find(child, rest)
            if found:
                return found
    return None


def _nested(obj: dict, parts: list[str]) -> tuple[dict, str] | None:
    """Yalnız iç içe (noktalı düz anahtar olmadan) çözer; geri kurma da alanı böyle yazar."""
    for p in parts[:-1]:
        obj = obj.get(p)
        if not isinstance(obj, dict):
            return None
    return (obj, parts[-1]) if parts[-1] in obj else None


def _same(a: tuple[dict, str] | None, b: tuple[dict, str]) -> bool:
    return a is not None and a[0] is b[0] and a[1] == b[1]


def format_ts(ts: dt.datetime) -> str:
    """Zaman kolonunun kanonik metni; geri kurmada raw'da özgün değer yoksa bu yazılır."""
    return ts.astimezone(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _prune_empty(obj: dict, parts: list[str]) -> None:
    """Silinen alandan geriye kalan boş üst dict'leri temizler."""
    for i in range(len(parts), 0, -1):
        key = ".".join(parts[:i])
        child = obj.get(key)
        if isinstance(child, dict):
            _prune_empty(child, parts[i:])
            if not child:
                del obj[key]
            return


def _coerce(col: str, value: Any) -> Any:
    if value is None or not isinstance(value, _SCALARS):
        return None
    if col == "status":
        if isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return value if isinstance(value, str) else str(value)


def _native(col: str, value: Any) -> bool:
    if col == "status":
        return type(value) is int
    return type(value) is str


def extract(source: dict, mapping: dict[str, list[str]], copied: list[str] | None = None) -> dict[str, Any]:
    """`source`'u yerinde değiştirir: birebir geri kurulabilen alanları çıkarır ve çekirdek
    değerleri döner. Geri kurulamayacak olanlar (ikincil aday yol, noktalı anahtar, farklı tip)
    raw'da kalır ve kolon adları `copied` listesine eklenir."""
    out: dict[str, Any] = {}
    for col in CORE_FIELDS:
        out[col] = None
        for i, path in enumerate(mapping.get(col, [])):
            parts = path.split(".")
            found = _find(source, parts)
            if not found:
                continue
            holder, key = found
            value = _coerce(col, holder[key])
            if value is None:
                continue  # tip uymadı; alan raw'da kalsın
            out[col] = value
            if i == 0 and _native(col, holder[key]) and _same(_nested(source, parts), found):
                del holder[key]
                _prune_empty(source, parts)
            elif copied is not None:
                copied.append(col)
            break
    return out


def parse_ts(value: Any) -> dt.datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return dt.datetime.fromtimestamp(value / 1000, tz=dt.timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return dt.datetime.fromtimestamp(int(text) / 1000, tz=dt.timezone.utc)
        try:
            parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
    return None


def dumps(obj: Any) -> str:
    """Kompakt JSON (orjson; 64 bitten büyük tamsayı gibi uç durumlarda standart json)."""
    try:
        return orjson.dumps(obj, default=str).decode()
    except TypeError:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def hit_to_row(hit: dict, mapping: dict[str, list[str]], timestamp_field: str,
               noter: BlobNoter | None = None) -> dict[str, Any]:
    source = hit.get("_source") or {}
    if noter is not None:
        source = noter.obj(source)
    # PIT sorgusu zaman alanına göre sıralı; ES sıralama değerini epoch ms olarak verir.
    sort = hit.get("sort") or []
    ts = parse_ts(sort[0]) if sort else None
    ts_parts = timestamp_field.split(".")
    found = _find(source, ts_parts)
    if found:
        holder, key = found
        if ts is None:
            ts = parse_ts(holder[key])
        # Yalnız kanonik metinse taşınır; aksi halde özgün yazım (ofset, 7 hane) raw'da kalır.
        if ts is not None and holder[key] == format_ts(ts) and _same(_nested(source, ts_parts), found):
            del holder[key]
            _prune_empty(source, ts_parts)

    copied: list[str] = []
    row = extract(source, mapping, copied)
    if copied:
        source[COPIED_KEY] = copied
    row["ts"] = ts
    row["raw"] = (
        dumps(source)
        if source else None
    )
    row["es_index"] = hit.get("_index")
    row["es_id"] = hit.get("_id")
    return row


def rows_to_table(rows: list[dict[str, Any]]) -> pa.Table:
    columns = {f.name: [r.get(f.name) for r in rows] for f in ARROW_SCHEMA}
    return pa.Table.from_pydict(columns, schema=ARROW_SCHEMA)
