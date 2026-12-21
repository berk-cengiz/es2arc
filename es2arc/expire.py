"""Saklama süresi dolan arşiv günlerini siler.

Bir gün, `gün + archive_years` (WORM kilit bitişiyle aynı tarih) üstüne GRACE_DAYS geçince
silinir: günün Parquet dosyaları ve manifest'i (bütün sürümleriyle, yer açılsın diye) ve arama
indeksi dosyası. Kilit hâlâ sürüyorsa (ör. elle uzatılmış) S3 reddeder, gün olduğu gibi kalır.

Katalogda iz kalır: iş satırı `expired` olur (kayıt / bayt sayıları ve `expired_at` korunur),
dosya listesi ve arama indeksi kaydı silinir, etkinlik günlüğüne yazılır. `expired` gün
zamanlayıcı tarafından yeniden aktarılmaz (ES'te hâlâ duruyor olsa bile).

Tenant'ta `retention.delete_expired` kapalıysa hiçbir şey silinmez. Zamanlayıcı günde bir kez
çalıştırır; bir turda en fazla MAX_PER_RUN gün silinir.
"""

from __future__ import annotations

import datetime as dt
import logging

from . import catalog, storage
from .lock import lock_until

log = logging.getLogger(__name__)

GRACE_DAYS = 30
MAX_PER_RUN = 500
SETTING = "expire_last_day"
ACTOR = "zamanlayıcı"


def expires_at(day: dt.date, years: int) -> dt.datetime:
    return lock_until(day, years) + dt.timedelta(days=GRACE_DAYS)


def _busy_sources() -> set[tuple[str, str]]:
    with catalog.connect() as conn:
        return {(r["tenant_id"], r["source_name"]) for r in conn.execute(
            "SELECT tenant_id, source_name FROM tasks WHERE status IN ('queued','running','paused')").fetchall()}


def due(now: dt.datetime, limit: int = MAX_PER_RUN) -> list[tuple]:
    """Silinmesi gereken (tenant, kaynak, iş) üçlüleri, en eskiden. Üzerinde iş olan kaynak atlanır."""
    busy = _busy_sources()
    out = []
    for t in catalog.list_tenants():
        tenant = catalog.get_tenant(t["id"])
        ret = tenant.retention
        if not ret.delete_expired:
            continue
        # Kaba üst sınır SQL'de, kesin tarih Python'da (29 Şubat vb.)
        bound = (now - dt.timedelta(days=GRACE_DAYS)).date()
        try:
            bound = bound.replace(year=bound.year - ret.archive_years)
        except ValueError:
            bound = bound.replace(year=bound.year - ret.archive_years, day=28)
        with catalog.connect() as conn:
            jobs = conn.execute(
                """
                SELECT * FROM export_jobs WHERE tenant_id=%s AND status='verified' AND day <= %s
                   AND (locked_until IS NULL OR locked_until <= %s)
                 ORDER BY day, source_name
                """, (tenant.id, bound, now)).fetchall()
        for job in jobs:
            if (tenant.id, job["source_name"]) in busy or expires_at(job["day"], ret.archive_years) > now:
                continue
            try:
                source = tenant.source(job["source_name"])
            except KeyError:
                source = None  # kaynak yapılandırmadan kalkmış; yol yalnız ada bağlı
            out.append((tenant, source, job))
    out.sort(key=lambda x: x[2]["day"])
    return out[:limit]


def expire_job(tenant, source_name: str, job: dict, actor: str = ACTOR) -> int:
    """Günün nesnelerini siler ve katalogda işaretler; silinen nesne (sürüm) sayısını döner."""
    from .searchindex import index_path
    st = tenant.storage
    n = storage.purge(st, storage.day_dir(st, source_name, job["day"]) + "/")
    n += storage.purge(st, index_path(st, source_name, job["day"]))
    catalog.mark_expired(job["id"])
    catalog.log_activity(actor, "archive_expire", {
        "tenant": tenant.id, "source": source_name, "day": job["day"].isoformat(),
        "rows": job["rows_written"], "bytes": job["bytes_written"], "objects": n})
    return n


def run(now: dt.datetime | None = None, actor: str = ACTOR, dry_run: bool = False) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    jobs = due(now)
    res = {"due": len(jobs), "expired": 0, "bytes": 0, "failed": []}
    if dry_run:
        res["days"] = [(t.id, j["source_name"], j["day"].isoformat()) for t, _, j in jobs]
        return res
    for tenant, source, job in jobs:
        try:
            expire_job(tenant, source.name if source else job["source_name"], job, actor)
            res["expired"] += 1
            res["bytes"] += job["bytes_written"] or 0
        except Exception as exc:
            log.exception("süresi dolan gün silinemedi: %s/%s %s", tenant.id, job["source_name"], job["day"])
            res["failed"].append({"tenant": tenant.id, "source": job["source_name"],
                                  "day": job["day"].isoformat(), "error": str(exc)[:300]})
    if res["expired"] or res["failed"]:
        log.warning("saklama süresi dolan %d gün silindi (%d bayt), %d başarısız",
                    res["expired"], res["bytes"], len(res["failed"]))
    return res


def run_daily(now: dt.datetime | None = None) -> dict | None:
    """Günde bir kez (UTC) çalışır; o gün zaten çalıştıysa None."""
    from .scheduler import _set_setting, _setting
    now = now or dt.datetime.now(dt.timezone.utc)
    if _setting(SETTING).get("day") == now.date().isoformat():
        return None
    res = run(now)
    _set_setting(SETTING, {"day": now.date().isoformat(), "at": now.isoformat(),
                           "expired": res["expired"], "failed": len(res["failed"])})
    return res
