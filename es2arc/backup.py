"""Katalog (Postgres) yedeği: günde bir `pg_dump` (custom biçim) ilk projenin arşiv bucket'ında
`_catalog-backups/` klasörüne yazılır (arşiv erişim anahtarı yalnız o bucket'a yetkili; aramalar
yalnız `source=*/date=*` altını okur); `KEEP_DAYS` günden eskiler silinir.

Katalog iş geçmişini, kilit tarihlerini, kullanıcıları ve denetim kayıtlarını tutar. Parquet
dosyaları ve manifest'ler zaten arşivde olduğundan arşiv katalogsuz da okunabilir; ama bu
kayıtlar yalnız buradadır. Geri yükleme: `pg_restore --clean --if-exists -d <DATABASE_URL> <dosya>`.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import subprocess
import tempfile

from psycopg.types.json import Jsonb
from pyarrow import fs

from . import catalog, storage
from .config import StorageConfig, database_url

log = logging.getLogger(__name__)

FOLDER = "_catalog-backups"
KEEP_DAYS = int(os.environ.get("ES2ARC_BACKUP_KEEP_DAYS", "30"))
EVERY = dt.timedelta(hours=24)
STALE = dt.timedelta(hours=48)  # bundan eskiyse genel bakışta uyarı


def _target() -> tuple[StorageConfig, str] | None:
    """Yedeğin yazılacağı (depolama, klasör): ilk projenin bucket'ı."""
    tenants = catalog.list_tenants()
    if not tenants:
        return None
    st = catalog.get_tenant(tenants[0]["id"]).storage
    return st, f"{st.base_path()}/{FOLDER}"


def last_backup() -> dict | None:
    with catalog.connect() as conn:
        row = conn.execute("SELECT value, updated_at FROM settings WHERE key='catalog_backup'").fetchone()
    return {**row["value"], "at": row["updated_at"]} if row else None


def _record(value: dict) -> None:
    with catalog.connect() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at, updated_by) VALUES ('catalog_backup', %s, now(), 'zamanlayıcı')
            ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now(), updated_by=EXCLUDED.updated_by
            """,
            (Jsonb(value),),
        )


def backup_catalog() -> dict:
    """Yedeği alır, yükler, eskileri temizler; sonucu kataloğa yazar."""
    target = _target()
    if target is None:
        raise RuntimeError("yedek için depolama yok (henüz proje tanımlı değil)")
    st, folder = target
    s3 = storage.open_fs(st)
    name = f"catalog-{dt.datetime.now(dt.timezone.utc):%Y%m%d-%H%M}.dump"
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, name)
        subprocess.run(["pg_dump", "--format=custom", "--no-owner", f"--file={path}", database_url()],
                       check=True, capture_output=True, timeout=1800)
        size = os.path.getsize(path)
        storage.upload_file(s3, path, f"{folder}/{name}")
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=KEEP_DAYS)
    pruned = 0
    for info in s3.get_file_info(fs.FileSelector(folder, allow_not_found=True)):
        if info.type == fs.FileType.File and info.mtime and info.mtime < cutoff and info.base_name.startswith("catalog-"):
            try:
                s3.delete_file(info.path)
                pruned += 1
            except OSError as exc:
                log.warning("eski katalog yedeği silinemedi (%s): %s", info.path, exc)
    result = {"ok": True, "file": f"{folder}/{name}", "bytes": size, "pruned": pruned}
    _record(result)
    log.warning("katalog yedeği alındı: %s (%d bayt, %d eski silindi)", result["file"], size, pruned)
    return result


def maybe_backup(now: dt.datetime | None = None) -> dict | None:
    """Son yedek `EVERY`'den eskiyse yedek alır (zamanlayıcıdan çağrılır). Hatayı kaydedip yutar."""
    now = now or dt.datetime.now(dt.timezone.utc)
    last = last_backup()
    if last and last.get("ok") and now - last["at"] < EVERY:
        return None
    if last and not last.get("ok") and now - last["at"] < dt.timedelta(hours=1):
        return None  # başarısız denemeyi saatte birden sık tekrarlama
    try:
        return backup_catalog()
    except Exception as exc:
        err = exc.stderr.decode(errors="replace")[:500] if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        log.exception("katalog yedeği alınamadı")
        _record({"ok": False, "error": err})
        return None
