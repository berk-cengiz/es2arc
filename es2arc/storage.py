"""Access to S3-compatible storage (MinIO, AWS S3) and the archive path layout.

Layout: <bucket>/<prefix>/source=<source>/date=<YYYY-MM-DD>/part-00000.parquet
                                                         /_manifest.json
"""

from __future__ import annotations

import datetime as dt
import json
from urllib.parse import urlparse

from pyarrow import fs

from .config import StorageConfig
from .i18n import _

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
    """boto3 S3 client: for operations pyarrow lacks, such as Object Lock and deleting versions."""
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
    """`bucket/key` -> (bucket, key)."""
    bucket, _, key = path.partition("/")
    return bucket, key


def ensure_bucket(s3: fs.S3FileSystem, storage: StorageConfig, *, object_lock: bool = False) -> None:
    """Creates the bucket if missing. Object Lock can only be enabled at creation (versioning is enabled too)."""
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
    """Deletes ALL versions of objects whose key starts with `path` (so space is freed in a versioned bucket).

    If a version is locked, S3 refuses and an error is raised; locked data is not deleted.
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
                raise RuntimeError(_("could not delete ({n} objects): {key}: {message}",
                                     n=len(errors), key=e.get("Key"), message=e.get("Message")))
            deleted += len(objs[i:i + 1000])
    return deleted


def purge_noncurrent(storage: StorageConfig, path: str) -> int:
    """Deletes the non-current (old) versions of an object; does not touch the current version."""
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
    """Mapping/settings/alias record of an ES index (to recreate the index the same way on restore)."""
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
