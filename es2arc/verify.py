"""Arşivlenmiş bir günü manifest'e göre doğrular.

Hızlı mod: dosya var mı, boyutu ve Parquet satır sayısı manifest ile aynı mı.
Derin mod (--deep): ayrıca dosyayı indirip SHA-256'yı yeniden hesaplar.
"""

from __future__ import annotations

import datetime as dt
import hashlib

import pyarrow.parquet as pq
from pyarrow import fs

from . import storage
from .config import SourceConfig, TenantConfig


def _sha256(s3: fs.S3FileSystem, path: str) -> str:
    digest = hashlib.sha256()
    with s3.open_input_stream(path) as f:
        while chunk := f.read(8 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def verify_day(tenant: TenantConfig, source: SourceConfig, day: dt.date, *,
               deep: bool = False, s3: fs.S3FileSystem | None = None) -> list[str]:
    """Bulunan sorunların listesini döner; boş liste = doğrulandı."""
    s3 = s3 or storage.open_fs(tenant.storage)
    remote_dir = storage.day_dir(tenant.storage, source.name, day)
    mpath = storage.manifest_path(tenant.storage, source.name, day)
    problems: list[str] = []

    if s3.get_file_info(mpath).type == fs.FileType.NotFound:
        return [f"manifest yok: {mpath}"]
    manifest = storage.read_json(s3, mpath)

    listed = {
        info.base_name for info in s3.get_file_info(fs.FileSelector(remote_dir, allow_not_found=True))
        if info.base_name.endswith(".parquet")
    }
    expected = {f["name"] for f in manifest["files"]}
    for extra in sorted(listed - expected):
        problems.append(f"manifest'te olmayan dosya: {extra}")

    total = 0
    for f in manifest["files"]:
        path = f"{remote_dir}/{f['name']}"
        info = s3.get_file_info(path)
        if info.type == fs.FileType.NotFound:
            problems.append(f"dosya eksik: {f['name']}")
            continue
        if info.size != f["bytes"]:
            problems.append(f"boyut farklı: {f['name']} ({info.size} != {f['bytes']})")
        with s3.open_input_file(path) as fh:
            num_rows = pq.ParquetFile(fh).metadata.num_rows
        if num_rows != f["rows"]:
            problems.append(f"satır sayısı farklı: {f['name']} ({num_rows} != {f['rows']})")
        total += num_rows
        if deep and _sha256(s3, path) != f["sha256"]:
            problems.append(f"SHA-256 farklı: {f['name']}")

    if total != manifest["es_count"]:
        problems.append(f"toplam satır ES sayısından farklı: {total} != {manifest['es_count']}")
    return problems
