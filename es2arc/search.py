"""Arşivde DuckDB ile arama. Parquet dosyaları doğrudan S3/MinIO üzerinden okunur.

Arşiv `logs` adlı bir görünüm olarak sunulur; `source` ve `date` kolonları dizin
yapısından (hive partition) gelir ve tarih filtresi verildiğinde ilgisiz günler hiç okunmaz.

Web araması (`run_search`) günleri tarih sırasıyla parça parça tarar ve istenen satır sayısına
ulaşınca durur: "tüm arşivde bu IP" gibi aramalar tüm arşivi okumadan ilk sonuçları döner.
Her DuckDB bağlantısının belleği sınırlıdır (aşınca diske taşar) ve aynı anda çalışan arama
sayısı sınırlıdır; böylece birkaç büyük arama sunucunun belleğini tüketmez.
"""

from __future__ import annotations

import datetime as dt
import dataclasses
import getpass
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

import duckdb
import pyarrow as pa

from . import catalog
from .config import TenantConfig

log = logging.getLogger(__name__)


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


# Arama başına bellek (aşınca geçici diske taşar), iş parçacığı ve aynı anda çalışan arama sayısı
SEARCH_MEMORY = os.environ.get("ES2ARC_SEARCH_MEMORY", "3GB")
SEARCH_THREADS = int(os.environ.get("ES2ARC_SEARCH_THREADS", "4"))
SEARCH_CONCURRENCY = int(os.environ.get("ES2ARC_SEARCH_CONCURRENCY", "2"))
SEARCH_TEMP = os.environ.get("ES2ARC_SEARCH_TEMP", "/tmp/es2arc-duckdb")
_slots = threading.BoundedSemaphore(SEARCH_CONCURRENCY)


class SearchBusy(RuntimeError):
    """Aynı anda çalışabilecek arama sayısı dolu."""


class _Slot:
    def __enter__(self):
        if not _slots.acquire(timeout=120):
            raise SearchBusy(f"şu an {SEARCH_CONCURRENCY} arama çalışıyor; biraz sonra tekrar deneyin")

    def __exit__(self, *exc):
        _slots.release()


def connect(tenant: TenantConfig, source_name: str | None = None, *,
            view: bool = True, days: list[dt.date] | None = None) -> duckdb.DuckDBPyConnection:
    """DuckDB bağlantısı; `logs` görünümü kaynağın tüm günlerini, `days` verilirse yalnız o günleri okur.
    Tüm günler glob'u her sorguda binlerce dosyanın listelenip şemasının okunmasına yol açar (tek
    kayıt için dakikalar); gün belliyse `days` verin."""
    st = tenant.storage
    access_key, secret_key = st.credentials()
    con = duckdb.connect()
    con.execute(f"SET memory_limit = {_lit(SEARCH_MEMORY)}")
    con.execute(f"SET threads = {SEARCH_THREADS}")
    con.execute(f"SET temp_directory = {_lit(SEARCH_TEMP)}")
    con.execute("SET preserve_insertion_order = false")
    con.execute("INSTALL httpfs; LOAD httpfs;")
    # Gün bölümleri UTC; saatler de varsayılan olarak UTC gösterilir (ör. ES2ARC_TZ=Europe/Istanbul).
    con.execute(f"SET TimeZone = {_lit(os.environ.get('ES2ARC_TZ', 'UTC'))}")
    opts = [
        "TYPE s3",
        f"REGION {_lit(st.region)}",
        f"SCOPE {_lit('s3://' + st.bucket)}",
    ]
    if access_key:
        opts += [f"KEY_ID {_lit(access_key)}", f"SECRET {_lit(secret_key or '')}"]
    if st.endpoint:
        parsed = urlparse(st.endpoint)
        opts += [
            f"ENDPOINT {_lit(parsed.netloc or parsed.path)}",
            "URL_STYLE 'path'",
            f"USE_SSL {'true' if parsed.scheme == 'https' else 'false'}",
        ]
    con.execute(f"CREATE SECRET es2arc_s3 ({', '.join(opts)})")
    if not view:
        return con

    src = source_name or "*"
    if days and source_name:
        files = "[" + ", ".join(_lit(day_glob(tenant, source_name, d)) for d in days) + "]"
    else:
        files = _lit(f"s3://{st.base_path()}/source={src}/date=*/*.parquet")
    con.execute(
        f"CREATE VIEW logs AS SELECT * FROM read_parquet({files}, "
        "hive_partitioning = true, hive_types = {'date': DATE, 'source': VARCHAR}, union_by_name = true)"
    )
    return con


@dataclass
class SearchFilter:
    date_from: dt.date
    date_to: dt.date
    ip: str | None = None
    ip_prefix: str | None = None
    user: str | None = None
    action: str | None = None
    app: str | None = None
    level: str | None = None
    trace_id: str | None = None
    url_prefix: str | None = None
    status_min: int | None = None
    status_max: int | None = None
    text: str | None = None
    ts_from: dt.datetime | None = None  # bağlam araması: belirli bir anın ±1 dakikası gibi
    ts_to: dt.datetime | None = None
    where: str | None = None
    substring: bool = False  # metni kelime içinde de ara (arama indeksi kullanılmaz, yavaş)
    columns: list[str] = field(default_factory=lambda: [
        "ts", "source", "app", "src_ip", "user", "action", "url", "status", "message",
    ])
    limit: int = 200

    def to_sql(self) -> tuple[str, list]:
        conds = ["date BETWEEN ? AND ?"]
        params: list = [self.date_from, self.date_to]
        for col, value in (("src_ip", self.ip), ("user", self.user), ("action", self.action),
                           ("app", self.app), ("trace_id", self.trace_id)):
            if value is not None:
                conds.append(f'"{col}" = ?')
                params.append(value)
        if self.ip_prefix:
            conds.append("starts_with(src_ip, ?)")
            params.append(self.ip_prefix)
        if self.level:
            # Profiller arasında yazım farklı (Error / ERROR / error)
            conds.append("lower(level) = lower(?)")
            params.append(self.level)
        if self.url_prefix:
            conds.append("starts_with(url, ?)")
            params.append(self.url_prefix)
        if self.status_min is not None:
            conds.append("status >= ?")
            params.append(self.status_min)
        if self.status_max is not None:
            conds.append("status <= ?")
            params.append(self.status_max)
        if self.ts_from is not None:
            conds.append("ts >= ?")
            params.append(self.ts_from)
        if self.ts_to is not None:
            conds.append("ts <= ?")
            params.append(self.ts_to)
        if self.text:
            # Büyük/küçük harf duyarsız düz metin; RE2 ile ILIKE'tan ~2 kat hızlı (ölçüldü)
            conds.append("(regexp_matches(message, ?) OR regexp_matches(raw, ?))")
            params += ["(?i)" + re.escape(self.text)] * 2
        if self.where:
            conds.append(f"({self.where})")
        cols = ", ".join(f'"{c}"' for c in self.columns)
        sql = f"SELECT {cols} FROM logs WHERE {' AND '.join(conds)} ORDER BY ts LIMIT {int(self.limit)}"
        return sql, params


def actor() -> str:
    return os.environ.get("ES2ARC_ACTOR") or getpass.getuser()


def _audit_text(sql: str, params: list | None) -> str:
    return sql if not params else f"{sql} -- params: {json.dumps(params, ensure_ascii=False, default=str)}"


def _arrow(rel) -> pa.Table:
    # DuckDB 2.0'da arrow() -> to_arrow_table() olarak yeniden adlandırıldı.
    return (getattr(rel, "to_arrow_table", None) or rel.arrow)()


def run_query(tenant: TenantConfig, sql: str, params: list | None = None, *,
              source_name: str | None = None, actor_name: str | None = None,
              days: list[dt.date] | None = None) -> pa.Table | None:
    """Sorguyu çalıştırır ve kim neyi aradı kaydını kataloğa yazar. Hiç dosya yoksa None döner."""
    who = actor_name or actor()
    audit = _audit_text(sql, params)
    start = time.monotonic()

    def ms() -> int:
        return int((time.monotonic() - start) * 1000)

    try:
        with _Slot():
            con = connect(tenant, source_name, days=days)
            try:
                result = _arrow(con.sql(sql, params=params or None))
            finally:
                con.close()
    except duckdb.IOException as exc:
        if "No files found" in str(exc):
            catalog.audit_search(who, tenant.id, audit, 0, None, ms())
            return None
        catalog.audit_search(who, tenant.id, audit, None, str(exc), ms())
        raise
    except Exception as exc:
        catalog.audit_search(who, tenant.id, audit, None, str(exc), ms())
        raise
    catalog.audit_search(who, tenant.id, audit, result.num_rows, None, ms())
    return result


# --- parça parça, iptal edilebilir arama ----------------------------------------

@dataclass
class SearchProgress:
    user: str
    days_total: int = 0
    days_done: int = 0
    rows: int = 0
    days_indexed: int = 0   # arama indeksiyle bakılan gün
    days_skipped: int = 0   # indeksin "burada yok" dediği, hiç okunmayan gün
    cancelled: threading.Event = field(default_factory=threading.Event)
    con: duckdb.DuckDBPyConnection | None = None


_active: dict[str, SearchProgress] = {}
_active_lock = threading.Lock()


def progress(search_id: str) -> SearchProgress | None:
    with _active_lock:
        return _active.get(search_id)


def cancel(search_id: str, user: str, *, admin: bool = False) -> bool:
    """Çalışan aramayı durdurur; o ana kadar bulunan satırlar döner."""
    with _active_lock:
        p = _active.get(search_id)
    if not p or (p.user != user and not admin):
        return False
    p.cancelled.set()
    if p.con is not None:
        try:
            p.con.interrupt()
        except Exception:
            pass
    return True


def day_glob(tenant: TenantConfig, source_name: str, day: dt.date) -> str:
    return f"s3://{tenant.storage.base_path()}/source={source_name}/date={day.isoformat()}/*.parquet"


def windows(days: list, first: int = 4, most: int = 64):
    """Günleri tarih sırasıyla parçalara böler; boş dönen parçadan sonra parça büyür.
    Üretece parçanın satır sayısı `send` ile bildirilir."""
    i, size = 0, first
    while i < len(days):
        n = yield days[i:i + size]
        i += size
        if n == 0:
            size = min(most, size * 2)


def run_search(tenant: TenantConfig, flt: SearchFilter, *, source_name: str | None = None,
               actor_name: str | None = None, search_id: str | None = None,
               stats: dict | None = None) -> tuple[pa.Table | None, bool]:
    """Filtreyi günleri tarih sırasıyla tarayarak çalıştırır; `flt.limit` satıra ulaşınca durur.
    (tablo, iptal_edildi_mi) döner. Tek arama kaydı yazılır."""
    who = actor_name or actor()
    sql, params = flt.to_sql()
    audit = _audit_text(sql, params)
    start = time.monotonic()
    days = catalog.archived_days(tenant.id, source_name, flt.date_from, flt.date_to)
    prog = SearchProgress(user=who, days_total=len(days))
    # Arama indeksi: IP / kullanıcı / trace id / metin kelimeleri için yalnız eşleşebilecek dosyalar okunur
    from . import searchindex
    conds = searchindex.lookups(ip=flt.ip, user=flt.user, trace_id=flt.trace_id,
                                text=None if flt.substring else flt.text)
    try:
        indexed = searchindex.valid_indexes(tenant.id, days) if conds else {}
    except Exception:
        log.exception("arama indeksi okunamadı; tam tarama yapılacak")
        indexed = {}
    if search_id:
        with _active_lock:
            _active[search_id] = prog
    parts: list[pa.Table] = []
    error = None
    try:
        if not days:
            return None, False
        with _Slot():
            con = connect(tenant, view=False)
            prog.con = con
            try:
                gen = windows(days)
                chunk = next(gen)
                while not prog.cancelled.is_set():
                    globs = []
                    here = {k: indexed[k] for k in chunk if k in indexed}
                    cands = searchindex.candidate_files(con, here, conds) if here else {}
                    for src, d in chunk:
                        g = day_glob(tenant, src, d)
                        if (src, d) not in here:
                            globs.append(g)
                            continue
                        prog.days_indexed += 1
                        names = cands.get((src, d))
                        if not names:
                            prog.days_skipped += 1
                        for name in names or []:
                            globs.append(g.rsplit("/", 1)[0] + "/" + name)
                    if not globs:
                        prog.days_done += len(chunk)
                        try:
                            chunk = gen.send(0)
                        except StopIteration:
                            break
                        continue
                    con.execute(
                        "CREATE OR REPLACE VIEW logs AS SELECT * FROM read_parquet(["
                        + ", ".join(_lit(g) for g in globs)
                        + "], hive_partitioning = true, hive_types = {'date': DATE, 'source': VARCHAR}, "
                          "union_by_name = true)")
                    part = dataclasses.replace(flt, date_from=chunk[0][1], date_to=chunk[-1][1],
                                               limit=flt.limit - prog.rows)
                    psql, pparams = part.to_sql()
                    try:
                        table = _arrow(con.sql(psql, params=pparams))
                    except duckdb.InterruptException:
                        break
                    if table.num_rows:
                        parts.append(table)
                    prog.rows += table.num_rows
                    prog.days_done += len(chunk)
                    if prog.rows >= flt.limit:
                        break
                    try:
                        chunk = gen.send(table.num_rows)
                    except StopIteration:
                        break
            finally:
                prog.con = None
                con.close()
        result = pa.concat_tables(parts, promote_options="default") if parts else None
        return result, prog.cancelled.is_set()
    except Exception as exc:
        error = str(exc)
        raise
    finally:
        if search_id:
            with _active_lock:
                _active.pop(search_id, None)
        if stats is not None:
            stats.update(days_total=prog.days_total, days_done=prog.days_done,
                         days_indexed=prog.days_indexed, days_skipped=prog.days_skipped)
        note = " -- iptal edildi" if prog.cancelled.is_set() else ""
        catalog.audit_search(who, tenant.id, audit + note, None if error else prog.rows, error,
                             int((time.monotonic() - start) * 1000))
