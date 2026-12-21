"""Search index: a small side file per archived day recording which value occurs in which Parquet
file. For rare values (IP, user, trace id, words such as an invoice no / GUID) the search reads only
the files that may match; irrelevant days are never opened.

Location: `{bucket}/{prefix}/_search-index/source={source}/date={day}.parquet` (the search glob
`source=*/date=*/*.parquet` does not see it). Columns: k (field), v (value), f (file name); sorted
by (k, v), so Parquet min/max statistics let the search skip blocks.

Fields:
  ip    src_ip (exact value)
  user  user (lowercase)
  trace trace_id (lowercase)
  w     words in message + raw: lowercased and split at every character that is not a letter/digit
        (ASCII a-z0-9), 3–64 characters

Validity: when the index is built, a signature of the day's file list (path + sha256) is written to
the catalog; if the files change (recompact) the signature no longer matches and that day is searched
without the index (full scan).

For text search the index works at word level: the words of the searched text must occur in the
document as whole words (the last one as a prefix). If "match inside words" is chosen, the index is not used.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from . import catalog, storage
from .config import SourceConfig, StorageConfig, TenantConfig
from .i18n import _

log = logging.getLogger(__name__)

VERSION = 1
FOLDER = "_search-index"
WORD_SPLIT = r"[^a-z0-9]+"
MIN_WORD, MAX_WORD = 3, 64
# Files in parallel: each process uses up to ~1 GB of memory (the file's raw column + slice)
INDEX_WORKERS = int(os.environ.get("ES2ARC_INDEX_WORKERS", "3"))


def index_path(st: StorageConfig, source_name: str, day: dt.date) -> str:
    return f"{st.base_path()}/{FOLDER}/source={source_name}/date={day.isoformat()}.parquet"


def uri(path: str) -> str:
    """Converts a storage path from the catalog into an address DuckDB can read (same rule as search)."""
    return path if "://" in path or path.startswith("/") or ":" in path[:3] else f"s3://{path}"


def files_signature(files: list[dict]) -> str:
    h = hashlib.sha256()
    for f in sorted(files, key=lambda x: x["path"]):
        h.update(f"{f['path']}:{f['sha256']}\n".encode())
    return h.hexdigest()


def query_words(text: str) -> list[str]:
    """Words of the searched text that can be looked up in the index (same splitting rule as the index)."""
    # Exactly the same rule as the index: UTF-8 bytes go through the table (only ASCII letters/digits remain)
    mapped = text.encode("utf-8").translate(_QUERY_TABLE).decode("ascii")
    return [w for w in mapped.split(" ") if MIN_WORD <= len(w) <= MAX_WORD]


# --- building --------------------------------------------------------------------

@dataclass
class IndexResult:
    day: dt.date
    status: str  # built | skipped | failed
    terms: int = 0
    bytes: int = 0
    seconds: float = 0.0
    error: str | None = None


def _unique(arr) -> pa.Array:
    if isinstance(arr, pa.ChunkedArray):
        arr = arr.combine_chunks()
    return pc.drop_null(pc.unique(arr))


# Byte -> lowercase ASCII letter/digit; every other byte (space, punctuation, UTF-8 multibyte) 0 = separator
_LUT = np.zeros(256, np.uint8)
_LUT[48:58] = np.arange(48, 58)
_LUT[97:123] = np.arange(97, 123)
_LUT[65:91] = np.arange(97, 123)


_QUERY_TABLE = bytes(c if c else 32 for c in _LUT.tolist())


_SLICE_BYTES = 32 * 1024 * 1024  # text is split into slices of this size (bounds peak memory)


def _words(col) -> pa.Array:
    """Unique words in the column. Split with a byte table (numpy) instead of a regex: ~4x faster.
    Row boundaries are separators too (words of two rows are not joined). Large columns are processed
    in ~32 MB row slices; a file's `raw` can exceed 500 MB."""
    arr = col.cast(pa.large_string())
    if isinstance(arr, pa.ChunkedArray):
        arr = arr.combine_chunks()
    n = len(arr)
    if not n or arr.buffers()[2] is None:
        return pa.array([], pa.string())
    offs = np.frombuffer(arr.buffers()[1], np.int64)[arr.offset:arr.offset + n + 1]
    out: list[pa.Array] = []
    i = 0
    while i < n:
        # rows from i up to ~_SLICE_BYTES (at least one row)
        j = int(np.searchsorted(offs, offs[i] + _SLICE_BYTES, side="right")) - 1
        j = min(max(j, i + 1), n)
        out.append(_words_slice(arr, offs[i:j + 1]))
        i = j
    out = [o for o in out if len(o)]
    if not out:
        return pa.array([], pa.string())
    return pc.unique(pa.chunked_array(out).combine_chunks()) if len(out) > 1 else out[0]


def _words_slice(arr, offs) -> pa.Array:
    lo, hi = int(offs[0]), int(offs[-1])
    if hi <= lo:
        return pa.array([], pa.string())
    data = _LUT[np.frombuffer(arr.buffers()[2], np.uint8)[lo:hi]]
    word = data != 0
    m = hi - lo
    cut = np.zeros(m + 1, bool)
    cut[0] = cut[m] = True
    cut[1:m] = word[1:] != word[:-1]
    cut[offs - lo] = True
    cuts = np.flatnonzero(cut).astype(np.int64)
    del cut
    starts, lens = cuts[:-1], np.diff(cuts)
    keep = np.flatnonzero(word[starts] & (lens >= MIN_WORD) & (lens <= MAX_WORD))
    if not len(keep):
        return pa.array([], pa.string())
    segs = pa.LargeStringArray.from_buffers(len(cuts) - 1, pa.py_buffer(cuts), pa.py_buffer(data))
    return pc.unique(segs.take(pa.array(keep))).cast(pa.string())


def _file_terms(pf: pq.ParquetFile) -> dict[str, pa.Array]:
    """A file's unique values per field. Read row group by row group and column by column (bounded memory)."""
    have = set(pf.schema_arrow.names)
    acc: dict[str, list[pa.Array]] = {"ip": [], "user": [], "trace": [], "w": []}
    for rg in range(pf.num_row_groups):
        small = [c for c in ("src_ip", "user", "trace_id") if c in have]
        if small:
            tb = pf.read_row_group(rg, columns=small)
            if "src_ip" in have:
                acc["ip"].append(_unique(tb["src_ip"].cast(pa.string())))
            if "user" in have:
                acc["user"].append(_unique(pc.utf8_lower(tb["user"].cast(pa.string()))))
            if "trace_id" in have:
                acc["trace"].append(_unique(pc.utf8_lower(tb["trace_id"].cast(pa.string()))))
            del tb
        for c in ("message", "raw"):
            if c in have:
                col = pf.read_row_group(rg, columns=[c])[c]
                acc["w"].append(_words(col))
                del col
    return {k: _unique(pa.chunked_array(v, pa.string())) if v else pa.array([], pa.string())
            for k, v in acc.items()}


def _file_part(job: dict) -> int:
    """Writes one file's index rows to a local Parquet (runs in the process pool; opens the storage
    itself). The result goes to disk; no large table is passed back to the main process."""
    from .config import StorageConfig
    filesystem = job.get("fs") or storage.open_fs(StorageConfig.model_validate(job["storage"]))
    path = job["path"]
    name = path.rsplit("/", 1)[-1]
    with filesystem.open_input_file(path) as fh:
        terms = _file_terms(pq.ParquetFile(fh))
    parts = [pa.table({"k": pa.array([k] * len(arr), pa.string()), "v": arr,
                       "f": pa.array([name] * len(arr), pa.string())})
             for k, arr in terms.items() if len(arr)]
    table = pa.concat_tables(parts) if parts else _empty()
    pq.write_table(table, job["out"], compression="zstd", compression_level=1)
    return table.num_rows


def _empty() -> pa.Table:
    return pa.table({"k": pa.array([], pa.string()), "v": pa.array([], pa.string()), "f": pa.array([], pa.string())})


def build_file(filesystem, paths: list[str], out: str, progress=None, *, st: StorageConfig | None = None,
               workers: int = 1, memory: str = "1GB") -> int:
    """Writes the index file for the day's files to `out`; returns the row (term) count.
    Each archive file is processed into its own intermediate Parquet (in separate processes if `workers` > 1
    and `st` is given), then DuckDB sorts by (k, v, f) and writes one file; memory is bounded by `memory`, overflow spills to disk."""
    import duckdb
    with tempfile.TemporaryDirectory() as tmp:
        jobs = [{"path": p, "out": os.path.join(tmp, f"part-{i:05d}.parquet")} for i, p in enumerate(paths)]
        if workers > 1 and st is not None and len(paths) > 1:
            import multiprocessing as mp
            for j in jobs:
                j["storage"] = st.model_dump(mode="json")
            with mp.get_context("spawn").Pool(processes=min(workers, len(paths)), maxtasksperchild=4) as pool:
                for i, _ in enumerate(pool.imap_unordered(_file_part, jobs), 1):
                    if progress:
                        progress(i, len(paths))
        else:
            for i, j in enumerate(jobs, 1):
                _file_part({**j, "fs": filesystem})
                if progress:
                    progress(i, len(paths))
        con = duckdb.connect()
        try:
            spill = os.path.join(tmp, "spill").replace("\\", "/")
            con.execute(f"SET memory_limit = '{memory}'")
            con.execute("SET threads = 2")
            con.execute(f"SET temp_directory = '{spill}'")
            con.execute("SET preserve_insertion_order = false")
            src = os.path.join(tmp, "part-*.parquet").replace("\\", "/")
            dst = out.replace("\\", "/").replace("'", "''")
            con.execute(f"COPY (SELECT k, v, f FROM read_parquet('{src}') ORDER BY k, v, f) TO '{dst}' "
                        "(FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 64000)")
            return con.execute(f"SELECT count(*) FROM read_parquet('{dst}')").fetchone()[0]
        finally:
            con.close()


def is_current(tenant_id: str, source_name: str, day: dt.date, sig: str) -> bool:
    with catalog.connect() as conn:
        row = conn.execute(
            "SELECT files_sig, version FROM search_index WHERE tenant_id=%s AND source_name=%s AND day=%s",
            (tenant_id, source_name, day)).fetchone()
    return bool(row and row["files_sig"] == sig and row["version"] == VERSION)


def build_day(tenant: TenantConfig, source: SourceConfig, day: dt.date, *, force: bool = False,
              progress=None, workers: int | None = None) -> IndexResult:
    """Builds the day's index (skips it if its files have not changed and force is not set)."""
    start = time.monotonic()
    job = catalog.get_job(tenant.id, source.name, day)
    if not job or job["status"] != "verified":
        return IndexResult(day, "skipped", error=_("day is not verified"))
    files = catalog.job_files(job["id"])
    if not files:
        return IndexResult(day, "skipped", error=_("no files"))
    sig = files_signature(files)
    if not force and is_current(tenant.id, source.name, day, sig):
        return IndexResult(day, "skipped")
    s3 = storage.open_fs(tenant.storage)
    try:
        remote = index_path(tenant.storage, source.name, day)
        with tempfile.TemporaryDirectory() as tmp:
            local = os.path.join(tmp, "index.parquet")
            terms = build_file(s3, [f["path"] for f in files], local, progress, st=tenant.storage,
                               workers=workers or INDEX_WORKERS)
            size = os.path.getsize(local)
            storage.upload_file(s3, local, remote)
        with catalog.connect() as conn:
            conn.execute(
                """
                INSERT INTO search_index (tenant_id, source_name, day, path, files_sig, version, terms, bytes, built_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (tenant_id, source_name, day) DO UPDATE SET path=EXCLUDED.path, files_sig=EXCLUDED.files_sig,
                    version=EXCLUDED.version, terms=EXCLUDED.terms, bytes=EXCLUDED.bytes, built_at=now()
                """,
                (tenant.id, source.name, day, remote, sig, VERSION, terms, size))
        return IndexResult(day, "built", terms=terms, bytes=size, seconds=time.monotonic() - start)
    except Exception as exc:
        log.exception("could not build search index: %s/%s %s", tenant.id, source.name, day)
        return IndexResult(day, "failed", error=str(exc)[:500], seconds=time.monotonic() - start)


# --- using -------------------------------------------------------------------

def valid_indexes(tenant_id: str, days: list[tuple[str, dt.date]]) -> dict[tuple[str, dt.date], str]:
    """Of the given (source, day) pairs, those whose index is current: {(source, day): index path}."""
    if not days:
        return {}
    srcs = sorted({s for s, _ in days})
    lo, hi = min(d for _, d in days), max(d for _, d in days)
    with catalog.connect() as conn:
        idx = conn.execute(
            """
            SELECT source_name, day, path, files_sig FROM search_index
             WHERE tenant_id=%s AND source_name = ANY(%s) AND day BETWEEN %s AND %s AND version=%s
            """, (tenant_id, srcs, lo, hi, VERSION)).fetchall()
        if not idx:
            return {}
        files = conn.execute(
            """
            SELECT j.source_name, j.day, f.path, f.sha256 FROM export_jobs j JOIN archive_files f ON f.job_id = j.id
             WHERE j.tenant_id=%s AND j.source_name = ANY(%s) AND j.day BETWEEN %s AND %s AND j.status='verified'
            """, (tenant_id, srcs, lo, hi)).fetchall()
    by_day: dict[tuple[str, dt.date], list[dict]] = {}
    for f in files:
        by_day.setdefault((f["source_name"], f["day"]), []).append(f)
    wanted = set(days)
    return {(r["source_name"], r["day"]): r["path"] for r in idx
            if (r["source_name"], r["day"]) in wanted
            and files_signature(by_day.get((r["source_name"], r["day"]), [])) == r["files_sig"]}


def lookups(ip: str | None = None, user: str | None = None, trace_id: str | None = None,
            text: str | None = None) -> list[tuple[str, str, bool]]:
    """Index conditions from the filter: (field, value, is_prefix). All must occur in the same file."""
    out: list[tuple[str, str, bool]] = []
    if ip:
        out.append(("ip", ip, False))
    if user:
        out.append(("user", user.lower(), False))
    if trace_id:
        out.append(("trace", trace_id.lower(), False))
    if text:
        words = query_words(text)
        # The last word of the text may be cut off mid-typing: it is searched as a prefix (e.g. "timeo" -> timeout)
        tail_open = bool(text) and text[-1].isalnum()
        for w in dict.fromkeys(words):
            out.append(("w", w, tail_open and w == words[-1]))
    return out


def candidate_files(con, index_paths: dict[tuple[str, dt.date], str],
                    conds: list[tuple[str, str, bool]]) -> dict[tuple[str, dt.date], list[str]]:
    """Files on indexed days that may satisfy all conditions: {(source, day): [file name]}.
    A day with no matching file is not in the dict (it is not read)."""
    if not index_paths or not conds:
        return {}
    by_path = {uri(p): key for key, p in index_paths.items()}
    where, params = [], []
    for k, v, prefix in conds:
        if prefix:
            where.append("(k = ? AND v >= ? AND v < ?)")
            params += [k, v, v[:-1] + chr(ord(v[-1]) + 1)]
        else:
            where.append("(k = ? AND v = ?)")
            params += [k, v]
    case = " ".join(f"WHEN {w} THEN {i}" for i, w in enumerate(where))
    lists = ", ".join("'" + p.replace("'", "''") + "'" for p in by_path)
    sql = (f"SELECT idx, f FROM (SELECT filename AS idx, f, CASE {case} END AS c "
           f"FROM read_parquet([{lists}], filename = true) WHERE {' OR '.join(where)}) "
           f"GROUP BY idx, f HAVING count(DISTINCT c) = {len(conds)}")
    out: dict[tuple[str, dt.date], list[str]] = {}
    for idx, f in con.execute(sql, params + params).fetchall():
        m = _KEY_RE.search(idx.replace("\\", "/"))
        if m:
            out.setdefault((m.group(1), dt.date.fromisoformat(m.group(2))), []).append(f)
    return out


_KEY_RE = re.compile(r"source=([^/]+)/date=(\d{4}-\d{2}-\d{2})\.parquet$")
