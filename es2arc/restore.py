"""Restoring from the archive to ES, and the rebuild test.

Rebuild: Parquet row -> original `_source`. Core columns are added back to the raw JSON at the
profile's first candidate path (nested) along with the time field (see transform.py, schema 2).
For schema 1 days the time is written reduced to milliseconds/UTC, and core columns to the first candidate path.

Restore: `_id` is kept and documents are written with `create`; if the target already has the same
`_id` it is left untouched (running twice is safe, an existing document is never overwritten). If the
target index does not exist it is created with the archived mapping/settings; the ILM setting
(`index.lifecycle`) is not copied, otherwise old-dated data could be deleted on the target right away.

Rebuild test: before an index is deleted from ES, sample documents from each day are rebuilt from the
archive and compared with the original in ES; if they differ the index is not deleted.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import random
from dataclasses import dataclass, field
from typing import Any, Callable

import pyarrow.parquet as pq
from elasticsearch import helpers
from psycopg.types.json import Jsonb

from . import catalog, storage
from .config import SourceConfig, TenantConfig
from .es_source import agg, day_query, make_client
from .exporter import make_noter
from .i18n import _
from .profiles import CORE_FIELDS, resolve_mapping
from .transform import COPIED_KEY, _find, format_ts, parse_ts

log = logging.getLogger(__name__)

# Index settings not copied to the target (those ES assigns itself, and ILM)
_SKIP_SETTINGS = {"uuid", "creation_date", "version", "provided_name", "routing", "resize", "history",
                  "lifecycle", "blocks", "verified_before_close", "frozen", "store"}
INDEX_NAME_RE = r"^[a-z0-9][a-z0-9._-]{0,200}$"


# --- rebuild ----------------------------------------------------------------

def _put(obj: dict, path: str, value: Any) -> None:
    parts = path.split(".")
    cur = obj
    for p in parts[:-1]:
        nxt = cur.get(p)
        if nxt is None:
            nxt = cur[p] = {}
        elif not isinstance(nxt, dict):  # path conflict; write as a dotted flat key
            obj[path] = value
            return
        cur = nxt
    cur[parts[-1]] = value


def rebuild_source(row: dict, mapping: dict[str, list[str]], timestamp_field: str) -> dict:
    """Builds the original `_source` from an archive row."""
    src = json.loads(row["raw"]) if row.get("raw") else {}
    copied = set(src.pop(COPIED_KEY, None) or [])
    for col in CORE_FIELDS:
        value = row.get(col)
        paths = mapping.get(col) or []
        if value is None or col in copied or not paths:
            continue
        _put(src, paths[0], value)
    if row.get("ts") is not None and _find(src, timestamp_field.split(".")) is None:
        _put(src, timestamp_field, format_ts(row["ts"]))
    return src


# --- index mapping --------------------------------------------------------------

def save_index_meta(es, tenant: TenantConfig, source: SourceConfig, index: str, s3=None) -> bool:
    """Writes the index's mapping/settings/alias record to the archive (if missing). True if written."""
    s3 = s3 or storage.open_fs(tenant.storage)
    path = storage.index_meta_path(tenant.storage, source.name, index)
    if storage.exists(s3, path):
        return False
    info = es.indices.get(index=index)[index]
    storage.write_json(s3, path, {
        "index": index, "saved_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "mappings": info.get("mappings", {}), "settings": info.get("settings", {}),
        "aliases": info.get("aliases", {}),
    })
    log.warning("index mapping written to the archive: %s", index)
    return True


def save_all_index_meta(tenant: TenantConfig, source: SourceConfig) -> int:
    es = make_client(source)
    s3 = storage.open_fs(tenant.storage)
    try:
        names = [r["index"] for r in es.cat.indices(index=source.indices, format="json", h="index")]
        return sum(save_index_meta(es, tenant, source, n, s3) for n in names)
    finally:
        es.close()


def save_day_index_meta(es, tenant: TenantConfig, source: SourceConfig, day: dt.date) -> None:
    """Writes the records of the indices holding the day's documents to the archive."""
    resp = es.search(index=source.indices, size=0, query=day_query(source, day), track_total_hits=False,
                     aggs={"i": {"terms": {"field": "_index", "size": 50}}})
    s3 = storage.open_fs(tenant.storage)
    for b in agg(resp, "i").get("buckets", []):
        save_index_meta(es, tenant, source, b["key"], s3)


def _creatable_settings(settings: dict) -> dict:
    index = dict((settings or {}).get("index", {}))
    return {"index": {k: v for k, v in index.items() if k not in _SKIP_SETTINGS}}


# --- restore -----------------------------------------------------------------

@dataclass
class RestoreResult:
    day: dt.date
    status: str
    created: int = 0
    existed: int = 0
    failed: int = 0
    indices: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None


def target_client(source: SourceConfig, target: str | None):
    if not target:
        return make_client(source)
    for t in source.restore_targets:
        if t.name == target:
            return make_client(t)
    raise KeyError(_("no such restore target: {target}", target=target))


def _ensure_index(es, tenant: TenantConfig, source: SourceConfig, original: str, name: str, s3,
                  warnings: list[str]) -> None:
    if es.indices.exists(index=name):
        return
    path = storage.index_meta_path(tenant.storage, source.name, original)
    if not storage.exists(s3, path):
        warnings.append(_("{index}: no mapping record in the archive, ES will create it with dynamic mapping", index=original))
        return
    meta = storage.read_json(s3, path)
    es.indices.create(index=name, mappings=meta.get("mappings") or None,
                      settings=_creatable_settings(meta.get("settings")))
    log.warning("restore: index created %s (mapping: %s)", name, original)


def restore_day(tenant: TenantConfig, source: SourceConfig, day: dt.date, *, target: str | None = None,
                index_prefix: str = "", progress: Callable[[int, int], None] | None = None) -> RestoreResult:
    job = catalog.get_job(tenant.id, source.name, day)
    if not job or job["status"] == "empty":
        return RestoreResult(day=day, status="no_data")
    if job["status"] != "verified":
        return RestoreResult(day=day, status="failed", error=_("day is not verified in the archive ({status})", status=job["status"]))
    s3 = storage.open_fs(tenant.storage)
    manifest = storage.read_json(s3, storage.manifest_path(tenant.storage, source.name, day))
    mapping = manifest.get("mapping", {}).get("fields") or resolve_mapping(source.profile, source.fields)
    ts_field = manifest.get("es", {}).get("timestamp_field") or source.timestamp_field
    total = int(manifest.get("es_count") or job["rows_written"] or 0)
    ddir = storage.day_dir(tenant.storage, source.name, day)
    es = target_client(source, target)
    result = RestoreResult(day=day, status="ok")
    ready: set[str] = set()

    def actions():
        for f in manifest["files"]:
            with s3.open_input_file(f"{ddir}/{f['name']}") as fh:
                for batch in pq.ParquetFile(fh).iter_batches(batch_size=1000):
                    for row in batch.to_pylist():
                        name = index_prefix + row["es_index"]
                        if name not in ready:
                            _ensure_index(es, tenant, source, row["es_index"], name, s3, result.warnings)
                            ready.add(name)
                        yield {"_op_type": "create", "_index": name, "_id": row["es_id"],
                               "_source": rebuild_source(row, mapping, ts_field)}

    done = 0
    errors: list[str] = []
    try:
        for ok, item in helpers.streaming_bulk(es, actions(), chunk_size=500, raise_on_error=False,
                                               max_retries=8, initial_backoff=2, max_backoff=120):
            info = item.get("create", {})
            if ok:
                result.created += 1
            elif info.get("status") == 409:
                result.existed += 1
            else:
                result.failed += 1
                if len(errors) < 3:
                    errors.append(str(info.get("error"))[:300])
            done += 1
            if progress and done % 1000 == 0:
                progress(done, total)
    finally:
        es.close()
    result.indices = sorted(ready)
    if result.failed:
        result.status = "failed"
        result.error = _("{n} documents could not be written: {errors}", n=result.failed, errors=" | ".join(errors))
    elif result.created + result.existed != total:
        result.status = "failed"
        result.error = _("count mismatch: archive {total}, written {created} + existing {existed}",
                         total=total, created=result.created, existed=result.existed)
    if progress:
        progress(done, total)
    return result


# --- rebuild test -------------------------------------------------------------

def _truncate_ms(value: Any) -> Any:
    ts = parse_ts(value)
    return format_ts(ts.replace(microsecond=ts.microsecond // 1000 * 1000)) if ts else value


def compare(orig: dict, rebuilt: dict, ts_field: str, noter, schema_version: int) -> str:
    """exact | blob (differs only by document notes) | ts_precision (schema 1: sub-ms/offset) | mismatch"""
    if rebuilt == orig:
        return "exact"
    if noter is not None and rebuilt == noter.obj(orig):
        return "blob"
    if schema_version < 2:
        o = json.loads(json.dumps(orig))
        f = _find(o, ts_field.split("."))
        if f:
            f[0][f[1]] = _truncate_ms(f[0][f[1]])
        r = json.loads(json.dumps(rebuilt))
        g = _find(r, ts_field.split("."))
        if g:
            g[0][g[1]] = _truncate_ms(g[0][g[1]])
        if r == o or (noter is not None and r == noter.obj(o)):
            return "ts_precision"
    return "mismatch"


def _diff_keys(a: Any, b: Any, prefix: str = "") -> list[str]:
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in sorted(set(a) | set(b)):
            out += _diff_keys(a.get(k), b.get(k), f"{prefix}{k}.")
        return out
    return [] if a == b else [prefix.rstrip(".")]


def roundtrip_day(es, tenant: TenantConfig, source: SourceConfig, day: dt.date, sample: int = 50,
                  s3=None) -> dict:
    s3 = s3 or storage.open_fs(tenant.storage)
    manifest = storage.read_json(s3, storage.manifest_path(tenant.storage, source.name, day))
    mapping = manifest.get("mapping", {}).get("fields") or resolve_mapping(source.profile, source.fields)
    ts_field = manifest.get("es", {}).get("timestamp_field") or source.timestamp_field
    version = int(manifest.get("schema_version") or 1)
    noter = make_noter(source)
    ddir = storage.day_dir(tenant.storage, source.name, day)
    rows: list[dict] = []
    files = manifest.get("files") or []
    for f in random.sample(files, min(3, len(files))):
        with s3.open_input_file(f"{ddir}/{f['name']}") as fh:
            pf = pq.ParquetFile(fh)
            part = pf.read_row_group(random.randrange(pf.num_row_groups)).to_pylist()
        rows += random.sample(part, min(-(-sample // min(3, len(files))), len(part)))
    out = {"day": day.isoformat(), "sampled": 0, "exact": 0, "blob": 0, "ts_precision": 0, "mismatch": 0,
           "es_missing": 0, "examples": []}
    by_index: dict[str, list[dict]] = {}
    for r in rows[:sample]:
        by_index.setdefault(r["es_index"], []).append(r)
    for index, rs in by_index.items():
        docs = es.mget(index=index, ids=[r["es_id"] for r in rs])["docs"]
        for r, doc in zip(rs, docs):
            if not doc.get("found"):
                out["es_missing"] += 1
                continue
            rebuilt = rebuild_source(r, mapping, ts_field)
            kind = compare(doc["_source"], rebuilt, ts_field, noter, version)
            out["sampled"] += 1
            out[kind] += 1
            if kind == "mismatch" and len(out["examples"]) < 3:
                out["examples"].append({"id": r["es_id"], "fields": _diff_keys(doc["_source"], rebuilt)[:10]})
    return out


def roundtrip_index(tenant: TenantConfig, source: SourceConfig, index: str, days: list[str],
                    sample: int = 50) -> dict:
    """Rebuild test for each day of the index that has data; writes the result to the catalog."""
    es = make_client(source)
    s3 = storage.open_fs(tenant.storage)
    totals = {"sampled": 0, "exact": 0, "blob": 0, "ts_precision": 0, "mismatch": 0, "es_missing": 0}
    examples: list[dict] = []
    try:
        for d in sorted(days):
            r = roundtrip_day(es, tenant, source, dt.date.fromisoformat(d), sample, s3)
            for k in totals:
                totals[k] += r[k]
            examples += [{"day": d, **e} for e in r["examples"]][: 5 - len(examples)]
    finally:
        es.close()
    ok = totals["mismatch"] == 0 and totals["sampled"] > 0
    with catalog.connect() as conn:
        conn.execute(
            """
            INSERT INTO es_index_checks (tenant_id, source_name, index_name, ok, totals, examples, checked_at)
            VALUES (%s,%s,%s,%s,%s,%s, now())
            ON CONFLICT (tenant_id, source_name, index_name) DO UPDATE SET
                ok=EXCLUDED.ok, totals=EXCLUDED.totals, examples=EXCLUDED.examples, checked_at=now()
            """,
            (tenant.id, source.name, index, ok, Jsonb(totals), Jsonb(examples)),
        )
    log.warning("rebuild test %s: %s %s", index, "passed" if ok else "FAILED", totals)
    return {"ok": ok, **totals, "examples": examples}


def last_checks(tenant_id: str, source_name: str) -> dict[str, dict]:
    with catalog.connect() as conn:
        rows = conn.execute("SELECT * FROM es_index_checks WHERE tenant_id=%s AND source_name=%s",
                            (tenant_id, source_name)).fetchall()
    return {r["index_name"]: r for r in rows}

