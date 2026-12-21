"""Verifies an archived day against its manifest.

Quick mode: does each file exist, do its size and Parquet row count match the manifest.
Deep mode (--deep): also downloads the file and recomputes its SHA-256.
"""

from __future__ import annotations

import datetime as dt
import hashlib

import pyarrow.parquet as pq
from pyarrow import fs

from . import storage
from .config import SourceConfig, TenantConfig
from .i18n import _


def _sha256(s3: fs.S3FileSystem, path: str) -> str:
    digest = hashlib.sha256()
    with s3.open_input_stream(path) as f:
        while chunk := f.read(8 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def verify_day(tenant: TenantConfig, source: SourceConfig, day: dt.date, *,
               deep: bool = False, s3: fs.S3FileSystem | None = None) -> list[str]:
    """Returns the list of problems found; empty list = verified."""
    s3 = s3 or storage.open_fs(tenant.storage)
    remote_dir = storage.day_dir(tenant.storage, source.name, day)
    mpath = storage.manifest_path(tenant.storage, source.name, day)
    problems: list[str] = []

    if s3.get_file_info(mpath).type == fs.FileType.NotFound:
        return [_("Manifest missing: {path}", path=mpath)]
    manifest = storage.read_json(s3, mpath)

    listed = {
        info.base_name for info in s3.get_file_info(fs.FileSelector(remote_dir, allow_not_found=True))
        if info.base_name.endswith(".parquet")
    }
    expected = {f["name"] for f in manifest["files"]}
    for extra in sorted(listed - expected):
        problems.append(_("File not in manifest: {name}", name=extra))

    total = 0
    for f in manifest["files"]:
        path = f"{remote_dir}/{f['name']}"
        info = s3.get_file_info(path)
        if info.type == fs.FileType.NotFound:
            problems.append(_("File missing: {name}", name=f["name"]))
            continue
        if info.size != f["bytes"]:
            problems.append(_("Size differs: {name} ({actual} != {expected})",
                               name=f["name"], actual=info.size, expected=f["bytes"]))
        with s3.open_input_file(path) as fh:
            num_rows = pq.ParquetFile(fh).metadata.num_rows
        if num_rows != f["rows"]:
            problems.append(_("Row count differs: {name} ({actual} != {expected})",
                               name=f["name"], actual=num_rows, expected=f["rows"]))
        total += num_rows
        if deep and _sha256(s3, path) != f["sha256"]:
            problems.append(_("SHA-256 differs: {name}", name=f["name"]))

    if total != manifest["es_count"]:
        problems.append(_("Total rows differ from the ES count: {total} != {expected}",
                                 total=total, expected=manifest["es_count"]))
    return problems
