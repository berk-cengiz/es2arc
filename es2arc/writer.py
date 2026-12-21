"""Writes a day's rows to Parquet+ZSTD files and uploads them to storage.

Each file is first written to a local temp file; its SHA-256 is computed and it is uploaded. Within a
file, rows are ordered by the source's `sort_by` (default src_ip, user, ts): thanks to Parquet min/max
statistics, irrelevant row groups are skipped without reading in IP / user searches.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from pyarrow import fs

from .storage import upload_file
from .transform import rows_to_table

DEFAULT_SORT = ["src_ip", "user", "ts"]


def write_part(s3: fs.FileSystem, table: pa.Table, remote: str, *, sort_by: list[str] = DEFAULT_SORT,
               zstd_level: int = 9, row_group_size: int = 100_000) -> dict[str, Any]:
    """Sorts the table, uploads it as a single Parquet file and returns the file info."""
    table = table.sort_by([(c, "ascending") for c in sort_by])
    fd, local = tempfile.mkstemp(suffix=".parquet", prefix="es2arc-")
    os.close(fd)
    try:
        pq.write_table(
            table, local,
            compression="zstd",
            compression_level=zstd_level,
            row_group_size=row_group_size,
            use_dictionary=True,
            write_statistics=True,
            write_page_index=True,
        )
        digest = hashlib.sha256()
        with open(local, "rb") as f:
            while chunk := f.read(8 * 1024 * 1024):
                digest.update(chunk)
        size = os.path.getsize(local)
        upload_file(s3, local, remote)
    finally:
        os.remove(local)

    ts_range = pc.min_max(table.column("ts"))
    return {
        "path": remote,
        "name": remote.rsplit("/", 1)[-1],
        "rows": table.num_rows,
        "bytes": size,
        "sha256": digest.hexdigest(),
        "min_ts": ts_range["min"].as_py(),
        "max_ts": ts_range["max"].as_py(),
    }


class DayWriter:
    def __init__(self, s3: fs.S3FileSystem, remote_dir: str, *, rows_per_file: int = 500_000,
                 max_buffer_bytes: int = 512 * 1024 * 1024,
                 row_group_size: int = 100_000, zstd_level: int = 9,
                 sort_by: list[str] = DEFAULT_SORT, name_prefix: str = "part-"):
        self.s3 = s3
        self.remote_dir = remote_dir
        self.rows_per_file = rows_per_file
        self.max_buffer_bytes = max_buffer_bytes
        self.row_group_size = row_group_size
        self.zstd_level = zstd_level
        self.sort_by = sort_by
        self.name_prefix = name_prefix
        # Files are written in the background (compression + upload) while the next batch is processed.
        # To bound memory, at most one file waits at a time.
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="parquet")
        self._pending: list[Future] = []
        self._count = 0
        # Rows are buffered as Arrow tables instead of Python dicts (much less memory).
        self.buffer: list[pa.Table] = []
        self.buffered_rows = 0
        self.buffered_bytes = 0
        self.files: list[dict[str, Any]] = []

    def add(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        table = rows_to_table(rows)
        self.buffer.append(table)
        self.buffered_rows += table.num_rows
        self.buffered_bytes += table.nbytes
        # With large documents the byte limit fills before the row limit; then the whole buffer is written.
        if self.buffered_bytes >= self.max_buffer_bytes:
            self._flush_buffer()
            return
        while self.buffered_rows >= self.rows_per_file:
            table = pa.concat_tables(self.buffer)
            self._flush(table.slice(0, self.rows_per_file))
            rest = table.slice(self.rows_per_file)
            self.buffer = [rest] if rest.num_rows else []
            self.buffered_rows = rest.num_rows
            self.buffered_bytes = rest.nbytes

    def close(self) -> list[dict[str, Any]]:
        try:
            if self.buffered_rows:
                self._flush_buffer()
            for fut in self._pending:
                self.files.append(fut.result())
            self._pending = []
        finally:
            self._pool.shutdown(wait=True)
        return self.files

    def _flush_buffer(self) -> None:
        table = pa.concat_tables(self.buffer)
        self.buffer, self.buffered_rows, self.buffered_bytes = [], 0, 0
        self._flush(table)

    def _flush(self, table: pa.Table) -> None:
        remote = f"{self.remote_dir}/{self.name_prefix}{self._count:05d}.parquet"
        self._count += 1
        # Wait if the previous file is still being written (an error is raised here)
        while self._pending:
            self.files.append(self._pending.pop(0).result())
        self._pending.append(self._pool.submit(
            write_part, self.s3, table, remote, sort_by=self.sort_by,
            zstd_level=self.zstd_level, row_group_size=self.row_group_size))
