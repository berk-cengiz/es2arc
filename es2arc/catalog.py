"""PostgreSQL katalog: tenant tanımları, export işleri, arşiv dosyaları, arama kaydı."""

from __future__ import annotations

import datetime as dt
import threading
from contextlib import contextmanager
from typing import Iterator

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .config import SourceConfig, TenantConfig, database_url

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
    id          text PRIMARY KEY,
    name        text NOT NULL,
    storage     jsonb NOT NULL,
    retention   jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS search_index (
    tenant_id   text NOT NULL,
    source_name text NOT NULL,
    day         date NOT NULL,
    path        text NOT NULL,
    files_sig   text NOT NULL,
    version     integer NOT NULL,
    terms       bigint NOT NULL,
    bytes       bigint NOT NULL,
    built_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, source_name, day)
);

CREATE TABLE IF NOT EXISTS es_index_checks (
    tenant_id   text NOT NULL,
    source_name text NOT NULL,
    index_name  text NOT NULL,
    ok          boolean NOT NULL,
    totals      jsonb,
    examples    jsonb,
    checked_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, source_name, index_name)
);

CREATE TABLE IF NOT EXISTS sources (
    tenant_id   text NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    name        text NOT NULL,
    config      jsonb NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, name)
);

CREATE TABLE IF NOT EXISTS export_jobs (
    id            bigserial PRIMARY KEY,
    tenant_id     text NOT NULL,
    source_name   text NOT NULL,
    day           date NOT NULL,
    status        text NOT NULL,  -- running | written | verified | failed | empty
    es_count      bigint,
    rows_written  bigint,
    bytes_written bigint,
    manifest_path text,
    error         text,
    started_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz,
    verified_at   timestamptz,
    UNIQUE (tenant_id, source_name, day),
    FOREIGN KEY (tenant_id, source_name) REFERENCES sources(tenant_id, name) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS archive_files (
    job_id   bigint NOT NULL REFERENCES export_jobs(id) ON DELETE CASCADE,
    path     text NOT NULL,
    rows     bigint NOT NULL,
    bytes    bigint NOT NULL,
    sha256   text NOT NULL,
    min_ts   timestamptz,
    max_ts   timestamptz,
    PRIMARY KEY (job_id, path)
);

CREATE TABLE IF NOT EXISTS search_audit (
    id          bigserial PRIMARY KEY,
    at          timestamptz NOT NULL DEFAULT now(),
    actor       text NOT NULL,
    tenant_id   text NOT NULL,
    query       text NOT NULL,
    rows        bigint,
    error       text
);
CREATE INDEX IF NOT EXISTS search_audit_at ON search_audit (at DESC);

-- Web arayüzü: uygulama içi kullanıcılar ve oturumlar (bkz. es2arc/accounts.py)
CREATE TABLE IF NOT EXISTS users (
    username      text PRIMARY KEY,
    password_hash text NOT NULL,
    role          text NOT NULL CHECK (role IN ('viewer', 'admin')),
    active        boolean NOT NULL DEFAULT true,
    created_at    timestamptz NOT NULL DEFAULT now(),
    last_login_at timestamptz
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash  text PRIMARY KEY,
    username    text NOT NULL REFERENCES users(username) ON DELETE CASCADE,
    created_at  timestamptz NOT NULL DEFAULT now(),
    expires_at  timestamptz NOT NULL
);

-- Yönetim işlemleri kaydı (kullanıcı, tenant, iş başlatma...)
CREATE TABLE IF NOT EXISTS activity_log (
    id      bigserial PRIMARY KEY,
    at      timestamptz NOT NULL DEFAULT now(),
    actor   text NOT NULL,
    action  text NOT NULL,
    detail  jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS activity_log_at ON activity_log (at DESC);

-- Arka plan işleri: export / recompact / verify (bkz. es2arc/tasks.py)
CREATE TABLE IF NOT EXISTS tasks (
    id               bigserial PRIMARY KEY,
    kind             text NOT NULL CHECK (kind IN ('export', 'recompact', 'verify')),
    tenant_id        text NOT NULL,
    source_name      text NOT NULL,
    date_from        date NOT NULL,
    date_to          date NOT NULL,
    options          jsonb NOT NULL DEFAULT '{}',
    status           text NOT NULL DEFAULT 'queued'
                     CHECK (status IN ('queued', 'running', 'done', 'failed', 'cancelled')),
    progress         jsonb NOT NULL DEFAULT '{}',
    results          jsonb NOT NULL DEFAULT '[]',
    error            text,
    cancel_requested boolean NOT NULL DEFAULT false,
    created_by       text NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    started_at       timestamptz,
    heartbeat_at     timestamptz,
    finished_at      timestamptz
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks (status, id);

-- Sonradan eklenen alanlar (mevcut kurulumlar için)
ALTER TABLE export_jobs ADD COLUMN IF NOT EXISTS locked_until timestamptz;
ALTER TABLE tenants ADD COLUMN IF NOT EXISTS notes text NOT NULL DEFAULT '';
-- O günün ES'te kapladığı yer (indeksin ortalama belge boyutundan tahmin; sıkıştırma oranı için)
ALTER TABLE export_jobs ADD COLUMN IF NOT EXISTS es_bytes_est bigint;
-- Saklama süresi dolup arşivden silinen gün (status = 'expired')
ALTER TABLE export_jobs ADD COLUMN IF NOT EXISTS expired_at timestamptz;
ALTER TABLE search_audit ADD COLUMN IF NOT EXISTS duration_ms integer;
ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_kind_check;
ALTER TABLE tasks ADD CONSTRAINT tasks_kind_check CHECK (kind IN ('export', 'recompact', 'verify', 'lock', 'restore', 'index'));
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS control text;            -- pause | abort | cancel | pause_global
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS pause_reason text;       -- user | global | error | stale
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS log jsonb NOT NULL DEFAULT '[]';
ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_status_check;
ALTER TABLE tasks ADD CONSTRAINT tasks_status_check
    CHECK (status IN ('queued', 'running', 'paused', 'done', 'failed', 'cancelled'));

CREATE TABLE IF NOT EXISTS settings (
    key        text PRIMARY KEY,
    value      jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    updated_by text
);

-- ES bakımı: indekslerin gün kapsamı (önbellek) ve silinen indeksler
CREATE TABLE IF NOT EXISTS es_indices (
    tenant_id   text NOT NULL,
    source_name text NOT NULL,
    index_name  text NOT NULL,
    docs        bigint NOT NULL,
    pri_bytes   bigint NOT NULL,
    store_bytes bigint NOT NULL,
    replicas    int,
    health      text,
    created_at  timestamptz,
    days        jsonb NOT NULL DEFAULT '{}',   -- {"2025-03-01": 123, ...}
    first_day   text,
    last_day    text,
    computed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, source_name, index_name)
);
ALTER TABLE es_indices ADD COLUMN IF NOT EXISTS is_write boolean NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS es_index_deletions (
    id          bigserial PRIMARY KEY,
    tenant_id   text NOT NULL,
    source_name text NOT NULL,
    index_name  text NOT NULL,
    docs        bigint,
    pri_bytes   bigint,
    first_day   text,
    last_day    text,
    days        int,
    deleted_by  text NOT NULL,
    deleted_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS workers (
    id           text PRIMARY KEY,
    kinds        text[] NOT NULL,
    started_at   timestamptz NOT NULL DEFAULT now(),
    last_seen    timestamptz NOT NULL DEFAULT now(),
    current_task bigint
);

-- Konteyner başına bellek / CPU örnekleri (5 dk'da bir; 90 gün tutulur)
CREATE TABLE IF NOT EXISTS resource_samples (
    at          timestamptz NOT NULL DEFAULT now(),
    role        text NOT NULL,
    host        text NOT NULL,
    mem_bytes   bigint NOT NULL,
    anon_bytes  bigint,
    cpu_pct     real
);
CREATE INDEX IF NOT EXISTS resource_samples_at ON resource_samples (at);

-- Arayüzden girilen ES şifreleri / API anahtarları (AES-GCM; anahtar ES2ARC_SECRET_KEY, bkz. secrets.py)
CREATE TABLE IF NOT EXISTS secrets (
    name        text PRIMARY KEY,
    nonce       bytea NOT NULL,
    ciphertext  bytea NOT NULL,
    updated_by  text,
    updated_at  timestamptz NOT NULL DEFAULT now()
);
"""


_shared = threading.local()


@contextmanager
def connect() -> Iterator[psycopg.Connection]:
    conn = getattr(_shared, "conn", None)
    if conn is not None:  # shared_connection() bloğu içindeyiz: aynı bağlantı kullanılır
        yield conn
        return
    with psycopg.connect(database_url(), row_factory=dict_row) as conn:
        yield conn


@contextmanager
def shared_connection() -> Iterator[None]:
    """Blok boyunca bu iş parçacığındaki tüm `connect()` çağrıları tek bağlantıyı paylaşır.

    Çok sayıda küçük sorgu yapan okuma ağırlıklı işler (ör. açılış sayfası) için: her sorguda yeni
    bağlantı açma maliyeti (~25 ms) ortadan kalkar. Bağlantı autocommit'tir: her ifade kendi başına
    işlenir, `conn.transaction()` blokları yine atomik çalışır; bir sorgunun hatası sonrakileri bozmaz."""
    if getattr(_shared, "conn", None) is not None:
        yield
        return
    with psycopg.connect(database_url(), row_factory=dict_row, autocommit=True) as conn:
        _shared.conn = conn
        try:
            yield
        finally:
            _shared.conn = None


def wait_ready(timeout: float = 300, interval: float = 3) -> None:
    """Veritabanı bağlantı kabul edene kadar bekler (sunucu açılışında PostgreSQL es2arc'tan geç kalkabilir)."""
    import logging
    import time
    deadline = time.monotonic() + timeout
    warned = False
    while True:
        try:
            with psycopg.connect(database_url(), connect_timeout=5) as conn:
                conn.execute("SELECT 1")
            if warned:
                logging.getLogger(__name__).warning("veritabanına bağlanıldı")
            return
        except psycopg.OperationalError as exc:
            if time.monotonic() > deadline:
                raise
            if not warned:
                logging.getLogger(__name__).warning("veritabanı bekleniyor: %s", str(exc).splitlines()[0])
                warned = True
            time.sleep(interval)


def init_schema() -> None:
    """Şemayı oluşturur / günceller (yalnız IF NOT EXISTS adımları; tekrar çalıştırmak güvenli).
    Web, worker'lar ve zamanlayıcı açılışta çağırır; aynı anda başlayan süreçler kilitle sıraya girer."""
    with connect() as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('es2arc-schema'))")
        conn.execute(SCHEMA)


def upsert_tenant(t: TenantConfig) -> None:
    """Tenant'ı ve kaynaklarını yazar. YAML'dan çıkarılan kaynaklar silinmez (iş geçmişi korunur)."""
    with connect() as conn, conn.transaction():
        conn.execute(
            """
            INSERT INTO tenants (id, name, storage, retention, notes)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE
               SET name = EXCLUDED.name, storage = EXCLUDED.storage,
                   retention = EXCLUDED.retention, notes = EXCLUDED.notes, updated_at = now()
            """,
            (t.id, t.name, Jsonb(t.storage.model_dump()), Jsonb(t.retention.model_dump()), t.notes),
        )
        for s in t.sources:
            conn.execute(
                """
                INSERT INTO sources (tenant_id, name, config) VALUES (%s, %s, %s)
                ON CONFLICT (tenant_id, name) DO UPDATE
                   SET config = EXCLUDED.config, updated_at = now()
                """,
                (t.id, s.name, Jsonb(s.model_dump())),
            )


def get_tenant(tenant_id: str) -> TenantConfig:
    with connect() as conn:
        row = conn.execute("SELECT * FROM tenants WHERE id = %s", (tenant_id,)).fetchone()
        if not row:
            raise KeyError(f"tenant bulunamadı: {tenant_id}")
        sources = conn.execute(
            "SELECT config FROM sources WHERE tenant_id = %s ORDER BY name", (tenant_id,)
        ).fetchall()
    return TenantConfig(
        id=row["id"],
        name=row["name"],
        storage=row["storage"],
        retention=row["retention"],
        notes=row.get("notes") or "",
        sources=[SourceConfig.model_validate(s["config"]) for s in sources],
    )


def list_tenants() -> list[dict]:
    with connect() as conn:
        return conn.execute(
            """
            SELECT t.id, t.name, t.notes, t.storage->>'bucket' AS bucket,
                   (t.retention->>'es_days')::int AS es_days,
                   (t.retention->>'archive_years')::int AS archive_years,
                   count(s.name) AS sources
              FROM tenants t LEFT JOIN sources s ON s.tenant_id = t.id
             GROUP BY t.id ORDER BY t.id
            """
        ).fetchall()


def get_job(tenant_id: str, source_name: str, day: dt.date) -> dict | None:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM export_jobs WHERE tenant_id=%s AND source_name=%s AND day=%s",
            (tenant_id, source_name, day),
        ).fetchone()


def start_job(tenant_id: str, source_name: str, day: dt.date) -> int:
    """Aynı gün için önceki işi sıfırlayıp 'running' durumuna alır."""
    with connect() as conn, conn.transaction():
        row = conn.execute(
            """
            INSERT INTO export_jobs (tenant_id, source_name, day, status)
            VALUES (%s, %s, %s, 'running')
            ON CONFLICT (tenant_id, source_name, day) DO UPDATE
               SET status='running', es_count=NULL, rows_written=NULL, bytes_written=NULL,
                   manifest_path=NULL, error=NULL, started_at=now(),
                   finished_at=NULL, verified_at=NULL
            RETURNING id
            """,
            (tenant_id, source_name, day),
        ).fetchone()
        conn.execute("DELETE FROM archive_files WHERE job_id = %s", (row["id"],))
        return row["id"]


def finish_job(job_id: int, *, status: str, es_count: int | None = None,
               rows_written: int | None = None, bytes_written: int | None = None,
               manifest_path: str | None = None, files: list[dict] | None = None,
               error: str | None = None) -> None:
    with connect() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE export_jobs
               SET status=%s, es_count=%s, rows_written=%s, bytes_written=%s,
                   manifest_path=%s, error=%s, finished_at=now(),
                   verified_at = CASE WHEN %s = 'verified' THEN now() ELSE NULL END
             WHERE id=%s
            """,
            (status, es_count, rows_written, bytes_written, manifest_path, error, status, job_id),
        )
        for f in files or []:
            conn.execute(
                """
                INSERT INTO archive_files (job_id, path, rows, bytes, sha256, min_ts, max_ts)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (job_id, f["path"], f["rows"], f["bytes"], f["sha256"], f["min_ts"], f["max_ts"]),
            )


def replace_files(job_id: int, files: list[dict]) -> None:
    """recompact sonrası işin dosya listesini ve toplam boyutunu yenileriyle değiştirir."""
    with connect() as conn, conn.transaction():
        conn.execute("DELETE FROM archive_files WHERE job_id = %s", (job_id,))
        for f in files:
            conn.execute(
                """
                INSERT INTO archive_files (job_id, path, rows, bytes, sha256, min_ts, max_ts)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (job_id, f["path"], f["rows"], f["bytes"], f["sha256"], f["min_ts"], f["max_ts"]),
            )
        conn.execute("UPDATE export_jobs SET bytes_written = %s WHERE id = %s",
                     (sum(f["bytes"] for f in files), job_id))


def set_job_es_bytes(job_id: int, es_bytes: int | None) -> None:
    with connect() as conn:
        conn.execute("UPDATE export_jobs SET es_bytes_est = %s WHERE id = %s", (es_bytes, job_id))


def set_job_lock(job_id: int, until) -> None:
    with connect() as conn:
        conn.execute("UPDATE export_jobs SET locked_until = %s WHERE id = %s", (until, job_id))


def mark_expired(job_id: int) -> None:
    """Saklama süresi dolup dosyaları silinen gün: iz kalır (kayıt/bayt), dosya listesi ve arama indeksi kaydı gider."""
    with connect() as conn:
        job = conn.execute("UPDATE export_jobs SET status='expired', expired_at=now() WHERE id=%s "
                           "RETURNING tenant_id, source_name, day", (job_id,)).fetchone()
        conn.execute("DELETE FROM archive_files WHERE job_id=%s", (job_id,))
        if job:
            conn.execute("DELETE FROM search_index WHERE tenant_id=%s AND source_name=%s AND day=%s",
                         (job["tenant_id"], job["source_name"], job["day"]))


def set_job_status(job_id: int, status: str, error: str | None = None) -> None:
    with connect() as conn:
        conn.execute(
            """
            UPDATE export_jobs
               SET status=%s, error=%s,
                   verified_at = CASE WHEN %s = 'verified' THEN now() ELSE verified_at END
             WHERE id=%s
            """,
            (status, error, status, job_id),
        )


def list_jobs(tenant_id: str, source_name: str | None = None, limit: int = 100) -> list[dict]:
    with connect() as conn:
        return conn.execute(
            """
            SELECT id, source_name, day, status, es_count, rows_written, bytes_written,
                   finished_at, verified_at, error
              FROM export_jobs
             WHERE tenant_id = %s AND (%s::text IS NULL OR source_name = %s)
             ORDER BY day DESC, source_name LIMIT %s
            """,
            (tenant_id, source_name, source_name, limit),
        ).fetchall()


def job_files(job_id: int) -> list[dict]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM archive_files WHERE job_id = %s ORDER BY path", (job_id,)
        ).fetchall()


def log_activity(actor: str, action: str, detail: dict | None = None) -> None:
    with connect() as conn:
        conn.execute("INSERT INTO activity_log (actor, action, detail) VALUES (%s, %s, %s)",
                     (actor, action, Jsonb(detail or {})))


def list_activity(*, actor: str | None = None, limit: int = 200, offset: int = 0) -> tuple[list[dict], int]:
    """(sayfa, toplam)"""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT id, at, actor, action, detail FROM activity_log
             WHERE (%(actor)s::text IS NULL OR actor = %(actor)s)
             ORDER BY at DESC LIMIT %(limit)s OFFSET %(offset)s
            """,
            {"actor": actor, "limit": limit, "offset": offset},
        ).fetchall()
        total = conn.execute("SELECT count(*) n FROM activity_log WHERE (%(actor)s::text IS NULL OR actor = %(actor)s)",
                             {"actor": actor}).fetchone()["n"]
    return rows, total


def list_search_audit(*, actor: str | None = None, tenant_id: str | None = None,
                      date_from: dt.date | None = None, date_to: dt.date | None = None,
                      limit: int = 200, offset: int = 0) -> tuple[list[dict], int]:
    """(sayfa, toplam)"""
    where = """
             WHERE (%(actor)s::text IS NULL OR actor = %(actor)s)
               AND (%(tenant)s::text IS NULL OR tenant_id = %(tenant)s)
               AND (%(dfrom)s::date IS NULL OR at >= %(dfrom)s::date)
               AND (%(dto)s::date IS NULL OR at < %(dto)s::date + 1)"""
    params = {"actor": actor, "tenant": tenant_id, "dfrom": date_from, "dto": date_to, "limit": limit, "offset": offset}
    with connect() as conn:
        rows = conn.execute(
            f"SELECT id, at, actor, tenant_id, query, rows, error, duration_ms FROM search_audit {where} "
            "ORDER BY at DESC LIMIT %(limit)s OFFSET %(offset)s", params).fetchall()
        total = conn.execute(f"SELECT count(*) n FROM search_audit {where}", params).fetchone()["n"]
    return rows, total


def jobs_between(tenant_id: str, source_name: str | None, date_from: dt.date,
                 date_to: dt.date) -> list[dict]:
    with connect() as conn:
        return conn.execute(
            """
            SELECT id, tenant_id, source_name, day, status, es_count, rows_written, bytes_written,
                   finished_at, verified_at, locked_until, error
              FROM export_jobs
             WHERE tenant_id = %s AND (%s::text IS NULL OR source_name = %s)
               AND day BETWEEN %s AND %s
             ORDER BY day, source_name
            """,
            (tenant_id, source_name, source_name, date_from, date_to),
        ).fetchall()


def archive_summary() -> list[dict]:
    """Tenant + kaynak bazında arşiv özeti (durum ekranı için)."""
    with connect() as conn:
        return conn.execute(
            """
            SELECT s.tenant_id, s.name AS source_name,
                   count(j.id) FILTER (WHERE j.status = 'verified') AS verified_days,
                   count(j.id) FILTER (WHERE j.status = 'empty')    AS empty_days,
                   count(j.id) FILTER (WHERE j.status = 'failed')   AS failed_days,
                   count(j.id) FILTER (WHERE j.status IN ('running', 'written')) AS running_days,
                   count(j.id) FILTER (WHERE j.locked_until > now()) AS locked_days,
                   -- Boş günler (ES'te veri yok) aralığa girmez; yoksa her gece denenen "dün"
                   -- son günü bugüne çeker.
                   min(j.day) FILTER (WHERE j.status = 'verified') AS first_day,
                   max(j.day) FILTER (WHERE j.status = 'verified') AS last_day,
                   coalesce(sum(j.rows_written), 0)::bigint  AS rows,
                   coalesce(sum(j.bytes_written), 0)::bigint AS bytes
              FROM sources s
              LEFT JOIN export_jobs j ON j.tenant_id = s.tenant_id AND j.source_name = s.name
             GROUP BY s.tenant_id, s.name
             ORDER BY s.tenant_id, s.name
            """
        ).fetchall()


def archive_bounds(tenant_id: str, source_name: str | None = None) -> dict:
    """Aranabilir (doğrulanmış) günlerin ilk / son günü ve sayısı."""
    with connect() as conn:
        return conn.execute(
            """
            SELECT min(day) AS first_day, max(day) AS last_day, count(*) AS days
              FROM export_jobs
             WHERE tenant_id = %s AND (%s::text IS NULL OR source_name = %s) AND status = 'verified'
            """,
            (tenant_id, source_name, source_name),
        ).fetchone()


def get_job_by_id(job_id: int) -> dict | None:
    with connect() as conn:
        return conn.execute("SELECT * FROM export_jobs WHERE id = %s", (job_id,)).fetchone()


def audit_search(actor: str, tenant_id: str, query: str,
                 rows: int | None, error: str | None, duration_ms: int | None = None) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO search_audit (actor, tenant_id, query, rows, error, duration_ms) VALUES (%s,%s,%s,%s,%s,%s)",
            (actor, tenant_id, query, rows, error, duration_ms),
        )


def archived_days(tenant_id: str, source_name: str | None, date_from: dt.date,
                  date_to: dt.date) -> list[tuple[str, dt.date]]:
    """Aralıktaki doğrulanmış (aranabilir) günler: (kaynak, gün), tarih sırasıyla."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT source_name, day FROM export_jobs
             WHERE tenant_id = %s AND (%s::text IS NULL OR source_name = %s) AND status = 'verified'
               AND day BETWEEN %s AND %s
             ORDER BY day, source_name
            """,
            (tenant_id, source_name, source_name, date_from, date_to),
        ).fetchall()
    return [(r["source_name"], r["day"]) for r in rows]
