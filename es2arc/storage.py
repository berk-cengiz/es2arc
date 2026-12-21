"""S3 uyumlu depolama (MinIO, AWS S3) erişimi ve arşiv yol düzeni.

Düzen: <bucket>/<prefix>/source=<kaynak>/date=<YYYY-MM-DD>/part-00000.parquet
                                                         /_manifest.json
"""

from __future__ import annotations

import datetime as dt
import json
from urllib.parse import urlparse

from pyarrow import fs

from .config import StorageConfig

MANIFEST_NAME = "_manifest.json"


def open_fs(storage: StorageConfig) -> fs.S3FileSystem:
    access_key, secret_key = storage.credentials()
    kwargs: dict = dict(
        access_key=access_key,
        secret_key=secret_key,
        region=storage.region,
        allow_bucket_creation=True,
    )
    if storage.endpoint:
        parsed = urlparse(storage.endpoint)
        kwargs["endpoint_override"] = parsed.netloc or parsed.path
        kwargs["scheme"] = parsed.scheme or "https"
    return fs.S3FileSystem(**kwargs)


def client(storage: StorageConfig):
    """boto3 S3 istemcisi: Object Lock ve sürüm silme gibi pyarrow'da olmayan işlemler için."""
    import boto3
    from botocore.config import Config

    access_key, secret_key = storage.credentials()
    return boto3.client(
        "s3",
        endpoint_url=storage.endpoint or None,
        region_name=storage.region,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 5}),
    )


def split_path(path: str) -> tuple[str, str]:
    """`bucket/anahtar` -> (bucket, anahtar)."""
    bucket, _, key = path.partition("/")
    return bucket, key


def ensure_bucket(s3: fs.S3FileSystem, storage: StorageConfig, *, object_lock: bool = False) -> None:
    """Bucket yoksa oluşturur. Object Lock yalnızca oluştururken açılabilir (sürümleme de açılır)."""
    if s3.get_file_info(storage.bucket).type != fs.FileType.NotFound:
        return
    if object_lock:
        client(storage).create_bucket(Bucket=storage.bucket, ObjectLockEnabledForBucket=True)
    else:
        s3.create_dir(storage.bucket)


def object_lock_enabled(storage: StorageConfig) -> bool:
    c = client(storage)
    try:
        cfg = c.get_object_lock_configuration(Bucket=storage.bucket)
    except c.exceptions.ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in (
                "ObjectLockConfigurationNotFoundError", "ObjectLockConfigurationNotFound"):
            return False
        raise
    return cfg.get("ObjectLockConfiguration", {}).get("ObjectLockEnabled") == "Enabled"


def purge(storage: StorageConfig, path: str) -> int:
    """`path` önekiyle başlayan nesnelerin TÜM sürümlerini siler (sürümlü bucket'ta yer açılsın diye).

    Kilitli bir sürüm varsa S3 reddeder ve hata yükseltilir; kilitli veri silinmez.
    """
    bucket, prefix = split_path(path)
    c = client(storage)
    deleted = 0
    for page in c.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=prefix):
        objs = [{"Key": v["Key"], "VersionId": v["VersionId"]}
                for v in page.get("Versions", []) + page.get("DeleteMarkers", [])]
        for i in range(0, len(objs), 1000):
            resp = c.delete_objects(Bucket=bucket, Delete={"Objects": objs[i:i + 1000], "Quiet": True})
            errors = resp.get("Errors", [])
            if errors:
                e = errors[0]
                raise RuntimeError(f"silinemedi ({len(errors)} nesne): {e.get('Key')}: {e.get('Message')}")
            deleted += len(objs[i:i + 1000])
    return deleted


def purge_noncurrent(storage: StorageConfig, path: str) -> int:
    """Nesnenin güncel olmayan (eski) sürümlerini siler; güncel sürüme dokunmaz."""
    bucket, key = split_path(path)
    c = client(storage)
    old = [{"Key": v["Key"], "VersionId": v["VersionId"]}
           for page in c.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=key)
           for v in page.get("Versions", []) + page.get("DeleteMarkers", [])
           if v["Key"] == key and not v.get("IsLatest")]
    for i in range(0, len(old), 1000):
        c.delete_objects(Bucket=bucket, Delete={"Objects": old[i:i + 1000], "Quiet": True})
    return len(old)


def lock_object(storage: StorageConfig, path: str, mode: str, until: dt.datetime) -> None:
    bucket, key = split_path(path)
    client(storage).put_object_retention(
        Bucket=bucket, Key=key,
        Retention={"Mode": mode.upper(), "RetainUntilDate": until},
    )


def day_dir(storage: StorageConfig, source_name: str, day: dt.date) -> str:
    return f"{storage.base_path()}/source={source_name}/date={day.isoformat()}"


def index_meta_path(storage: StorageConfig, source_name: str, index: str) -> str:
    """ES indeksinin eşleme/ayar/alias kaydı (geri yazmada indeksi aynı şekilde kurmak için)."""
    return f"{storage.base_path()}/source={source_name}/_es_indices/{index}.json"


def exists(s3: fs.S3FileSystem, path: str) -> bool:
    return s3.get_file_info(path).type != fs.FileType.NotFound


def manifest_path(storage: StorageConfig, source_name: str, day: dt.date) -> str:
    return f"{day_dir(storage, source_name, day)}/{MANIFEST_NAME}"


def write_json(s3: fs.S3FileSystem, path: str, data: dict) -> None:
    payload = json.dumps(data, ensure_ascii=False, indent=2, default=str).encode("utf-8")
    with s3.open_output_stream(path, metadata={"Content-Type": "application/json"}) as out:
        out.write(payload)


def read_json(s3: fs.S3FileSystem, path: str) -> dict:
    with s3.open_input_stream(path) as f:
        return json.loads(f.read().decode("utf-8"))


def upload_file(s3: fs.S3FileSystem, local_path: str, remote_path: str) -> None:
    with open(local_path, "rb") as src, s3.open_output_stream(remote_path) as out:
        while chunk := src.read(8 * 1024 * 1024):
            out.write(chunk)
