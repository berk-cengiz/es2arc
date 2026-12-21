"""WORM (S3 Object Lock) testleri. Test MinIO'su (docker compose) yoksa entegrasyon testi atlanır."""

import datetime as dt
import os
import uuid
from pathlib import Path

import pytest

from es2arc.cli import _load_dotenv
from es2arc.config import StorageConfig
from es2arc.lock import lock_until

_load_dotenv(Path(__file__).resolve().parents[1] / ".env")


def test_lock_until():
    assert lock_until(dt.date(2025, 2, 18), 5) == dt.datetime(2030, 2, 19, tzinfo=dt.timezone.utc)
    assert lock_until(dt.date(2024, 2, 29), 5) == dt.datetime(2029, 3, 1, tzinfo=dt.timezone.utc)


@pytest.fixture
def lock_storage():
    from es2arc import storage
    st = StorageConfig(endpoint=os.environ.get("ES2ARC_TEST_S3_ENDPOINT", "http://localhost:19000"), bucket=f"test-lock-{uuid.uuid4().hex[:8]}",
                       access_key_env="MINIO_ACCESS_KEY", secret_key_env="MINIO_SECRET_KEY")
    if not os.environ.get("MINIO_ACCESS_KEY"):
        pytest.skip("MINIO_ACCESS_KEY yok")
    try:
        storage.client(st).list_buckets()
    except Exception as exc:
        pytest.skip(f"MinIO yok: {exc}")
    return st


def test_object_lock_purge_and_retention(lock_storage):
    from es2arc import storage
    st = lock_storage
    s3 = storage.open_fs(st)
    storage.ensure_bucket(s3, st, object_lock=True)
    assert storage.object_lock_enabled(st)

    c = storage.client(st)
    # Sürümlü bucket: aynı anahtara iki yazım = iki sürüm; purge ikisini de silmeli.
    c.put_object(Bucket=st.bucket, Key="d/a.parquet", Body=b"1")
    c.put_object(Bucket=st.bucket, Key="d/a.parquet", Body=b"2")
    c.put_object(Bucket=st.bucket, Key="d/b.parquet", Body=b"3")
    assert storage.purge(st, f"{st.bucket}/d/a.parquet") == 2
    left = c.list_object_versions(Bucket=st.bucket, Prefix="d/").get("Versions", [])
    assert [v["Key"] for v in left] == ["d/b.parquet"]

    # Kilitli nesne silinemez; purge hata verir ve nesne kalır.
    until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=2)
    storage.lock_object(st, f"{st.bucket}/d/b.parquet", "governance", until)
    with pytest.raises(RuntimeError, match="could not delete"):
        storage.purge(st, f"{st.bucket}/d/")
    assert c.get_object(Bucket=st.bucket, Key="d/b.parquet")["Body"].read() == b"3"

    # Test artığını temizle (governance kilidi yetkili kullanıcı aşabilir).
    for v in c.list_object_versions(Bucket=st.bucket).get("Versions", []):
        c.delete_object(Bucket=st.bucket, Key=v["Key"], VersionId=v["VersionId"], BypassGovernanceRetention=True)
    c.delete_bucket(Bucket=st.bucket)


def test_plain_bucket_reports_no_lock(lock_storage):
    from es2arc import storage
    st = lock_storage
    storage.ensure_bucket(storage.open_fs(st), st)
    try:
        assert storage.object_lock_enabled(st) is False
    finally:
        storage.client(st).delete_bucket(Bucket=st.bucket)
