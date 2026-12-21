"""Catalog (Postgres) backup: once a day a `pg_dump` (custom format) is written to the
`_catalog-backups/` folder in the first project's archive bucket (the archive access key is only
authorized for that bucket; searches only read under `source=*/date=*`); backups older than
`KEEP_DAYS` days are deleted.

The catalog holds job history, lock dates, users and audit records. Parquet files and manifests
are already in the archive, so the archive can be read without the catalog; but these records
exist only here. Restore: `pg_restore --clean --if-exists -d <DATABASE_URL> <file>`.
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
from .i18n import _

log = logging.getLogger(__name__)

FOLDER = "_catalog-backups"
KEEP_DAYS = int(os.environ.get("ES2ARC_BACKUP_KEEP_DAYS", "30"))
EVERY = dt.timedelta(hours=24)
STALE = dt.timedelta(hours=48)  # older than this: warning on the overview


def _target() -> tuple[StorageConfig, str] | None:
    """Where the backup is written (storage, folder): the first project's bucket."""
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
    """Takes the backup, uploads it, prunes old ones; records the result in the catalog."""
    target = _target()
    if target is None:
        raise RuntimeError(_("No storage for the backup (no project defined yet)"))
    st, folder = target
    s3 = storage.open_fs(st)
    name = f"catalog-{dt.datetime.now(dt.timezone.utc):%Y%m%d-%H%M}.dump"
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, name)
        # The password goes in the environment, not on the command line: argv is visible in `ps` and
        # ends up in the TimeoutExpired message, which is stored and shown in the UI.
        from psycopg.conninfo import conninfo_to_dict, make_conninfo
        params = conninfo_to_dict(database_url())
        password = params.pop("password", None)
        env = {**os.environ, **({"PGPASSWORD": str(password)} if password else {})}
        subprocess.run(["pg_dump", "--format=custom", "--no-owner", f"--file={path}",
                        f"--dbname={make_conninfo(**params)}"],
                       check=True, capture_output=True, timeout=1800, env=env)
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
                log.warning("could not delete old catalog backup (%s): %s", info.path, exc)
    result = {"ok": True, "file": f"{folder}/{name}", "bytes": size, "pruned": pruned}
    _record(result)
    log.warning("catalog backup taken: %s (%d bytes, %d old deleted)", result["file"], size, pruned)
    return result


def maybe_backup(now: dt.datetime | None = None) -> dict | None:
    """Takes a backup if the last one is older than `EVERY` (called by the scheduler). Records and swallows errors."""
    now = now or dt.datetime.now(dt.timezone.utc)
    last = last_backup()
    if last and last.get("ok") and now - last["at"] < EVERY:
        return None
    if last and not last.get("ok") and now - last["at"] < dt.timedelta(hours=1):
        return None  # do not retry a failed attempt more than once an hour
    try:
        return backup_catalog()
    except Exception as exc:
        if isinstance(exc, subprocess.CalledProcessError):
            err = exc.stderr.decode(errors="replace")[:500]
        elif isinstance(exc, subprocess.TimeoutExpired):
            err = f"pg_dump did not finish in {exc.timeout:.0f} s"
        else:
            err = str(exc)
        log.exception("catalog backup failed")
        _record({"ok": False, "error": err})
        return None
