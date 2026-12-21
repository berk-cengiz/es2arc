"""Genel bakış (açılış) sayfasının verileri: özet, dikkat gerektirenler, çalışan işler,
proje güncelliği, son 30 gün grafikleri, büyüme tahmini ve depolama kullanımı.

ES'e giden sorgular (kaynaktaki son kayıt zamanı) 1 saat önbellekte tutulur; sayfanın tamamı
`cached_build()` ile 1 dakika önbellekte tutulur.
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import threading
import time
from zoneinfo import ZoneInfo

from . import catalog, tasks
from .scheduler import _hm, at_risk

log = logging.getLogger(__name__)

_ES_LAST: dict[tuple, tuple[float, str | None]] = {}
ES_CACHE_SECONDS = 3600
# ES'e bu kadar gündür yeni veri gelmeyen kaynak büyüme tahmininde büyümüyor sayılır
GROWTH_IDLE_DAYS = 30
# Tahmini bitiş için arşivleme hızının ölçüldüğü son gün sayısı
RATE_DAYS = 7


def _es_last_day(source) -> dict:
    """Kaynağın ES'teki en son kayıt günü (1 saat önbellek). Ulaşılamazsa error döner."""
    from .es_source import agg, make_client

    key = (source.url, source.indices, source.timestamp_field)
    hit = _ES_LAST.get(key)
    if hit and time.monotonic() - hit[0] < ES_CACHE_SECONDS:
        return {"day": hit[1], "error": None}
    try:
        es = make_client(source)
        try:
            r = es.search(index=source.indices, size=0, track_total_hits=False,
                          aggs={"mx": {"max": {"field": source.timestamp_field}}})
        finally:
            es.close()
        value = agg(r, "mx").get("value_as_string")
        day = value[:10] if value else None
    except Exception as exc:
        log.warning("ES son kayıt alınamadı (%s): %s", source.name, exc)
        return {"day": None, "error": str(exc)[:200]}
    _ES_LAST[key] = (time.monotonic(), day)
    return {"day": day, "error": None}


def _next_window(sched, now: dt.datetime) -> str | None:
    if not sched.enabled:
        return None
    tz = ZoneInfo(sched.timezone)
    local = now.astimezone(tz)
    start = dt.datetime.combine(local.date(), _hm(sched.window_start), tzinfo=tz)
    if start <= local:
        start += dt.timedelta(days=1)
    return start.astimezone(dt.timezone.utc).isoformat()


def storage_capacity() -> dict:
    with catalog.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='storage_capacity'").fetchone()
    return row["value"] if row else {"gb": None}


def set_storage_capacity(gb: float | None, actor: str) -> dict:
    from psycopg.types.json import Jsonb
    with catalog.connect() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at, updated_by) VALUES ('storage_capacity', %s, now(), %s)
            ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now(), updated_by=EXCLUDED.updated_by
            """,
            (Jsonb({"gb": gb}), actor),
        )
    return storage_capacity()


def _redone(task: dict, task_list: list[dict]) -> bool:
    """Başarısız iş, sonradan aynı tür, kaynak ve günler için başarıyla bitmiş bir işle telafi
    edildiyse artık dikkat gerektirmez (iş geçmişte kalır, uyarı vermez)."""
    return any(o["id"] > task["id"] and o["status"] == "done" and o["kind"] == task["kind"]
               and o["tenant_id"] == task["tenant_id"] and o["source_name"] == task["source_name"]
               and o["date_from"] <= task["date_from"] and o["date_to"] >= task["date_to"]
               and not (o.get("days_failed") or 0)
               for o in task_list)


def build(with_es: bool = True) -> dict:
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date()
    summary = catalog.archive_summary()
    with catalog.connect() as conn:
        tot = conn.execute(
            """
            SELECT coalesce(sum(bytes_written) FILTER (WHERE status='verified'), 0)::bigint AS bytes,
                   coalesce(sum(rows_written) FILTER (WHERE status='verified'), 0)::bigint AS rows,
                   coalesce(sum(es_bytes_est) FILTER (WHERE status='verified' AND es_bytes_est IS NOT NULL), 0)::bigint AS es_bytes,
                   coalesce(sum(bytes_written) FILTER (WHERE status='verified' AND es_bytes_est IS NOT NULL), 0)::bigint AS bytes_with_es,
                   count(*) FILTER (WHERE status='verified') AS days,
                   count(*) FILTER (WHERE status='failed') AS failed_days,
                   count(*) FILTER (WHERE locked_until > now()) AS locked_days
              FROM export_jobs
            """
        ).fetchone()
        # Son 30 gün: işin bittiği güne göre arşive eklenen veri
        daily = conn.execute(
            """
            SELECT (coalesce(verified_at, finished_at) AT TIME ZONE 'UTC')::date AS on_day,
                   count(*) AS days, sum(rows_written)::bigint AS rows, sum(bytes_written)::bigint AS bytes,
                   sum(es_bytes_est)::bigint AS es_bytes
              FROM export_jobs
             WHERE status='verified' AND coalesce(verified_at, finished_at) >= now() - interval '30 days'
             GROUP BY 1 ORDER BY 1
            """
        ).fetchall()
        # Büyüme tahmini: kaynak başına arşivlenmiş bir günün ortalama boyutu (dolu günler)
        per_day = conn.execute(
            """
            SELECT tenant_id, source_name, avg(bytes_written)::bigint AS avg_bytes, count(*) AS days
              FROM export_jobs WHERE status='verified' AND rows_written > 0
             GROUP BY 1, 2
            """
        ).fetchall()

    tenants = {t["id"]: catalog.get_tenant(t["id"]) for t in catalog.list_tenants()}

    # Proje / kaynak güncelliği. "Geride" yalnız son arşivlenen günden sonrasını ölçer; aradaki
    # boşluklar için ES bakımı önbelleğindeki (verisi olan) günlerden arşivlenmemiş olanlar sayılır.
    from .scheduler import es_data_days
    with catalog.connect() as conn:
        done_days = {(r["tenant_id"], r["source_name"], r["day"]) for r in conn.execute(
            "SELECT tenant_id, source_name, day FROM export_jobs WHERE status IN ('verified','empty','expired')").fetchall()}
        # Arşivleme hızı: son RATE_DAYS günde biten (doğrulanan/boş) gün sayısı
        recent = {(r["tenant_id"], r["source_name"]): r["n"] for r in conn.execute(
            """
            SELECT tenant_id, source_name, count(*) AS n FROM export_jobs
             WHERE status IN ('verified','empty') AND coalesce(verified_at, finished_at) >= now() - %s * interval '1 day'
             GROUP BY 1, 2
            """, (RATE_DAYS,)).fetchall()}
    freshness = []
    data_last: dict[tuple[str, str], dt.date | None] = {}
    for s in summary:
        t = tenants.get(s["tenant_id"])
        try:
            src = t.source(s["source_name"]) if t else None
        except KeyError:
            src = None
        es_last = _es_last_day(src) if (with_es and src) else {"day": None, "error": None}
        bounds = catalog.archive_bounds(s["tenant_id"], s["source_name"])  # yalnız doğrulanmış günler
        es_days = es_data_days(s["tenant_id"], s["source_name"])
        data_last[(s["tenant_id"], s["source_name"])] = es_days[-1] if es_days else None
        yesterday = today - dt.timedelta(days=1)
        missing = [d for d in es_days if d < yesterday and (s["tenant_id"], s["source_name"], d) not in done_days]
        # Tüm arşivin ilerlemesi: ES'te verisi olan günlerden kaçı arşivde; kalan / son hız = tahmini bitiş
        # (ES'ten silinmiş ama arşivde olan günler de toplama dahil)
        src_done = {d for (ti, sn, d) in done_days if ti == s["tenant_id"] and sn == s["source_name"]}
        target = {d for d in es_days if d < yesterday} | src_done
        rate = recent.get((s["tenant_id"], s["source_name"]), 0) / RATE_DAYS
        eta = (today + dt.timedelta(days=math.ceil(len(missing) / rate))).isoformat() if missing and rate else None
        last = bounds["last_day"]
        behind = None
        if es_last["day"] and last:
            behind = (dt.date.fromisoformat(es_last["day"]) - last).days
        elif es_last["day"] and not last:
            behind = None
        freshness.append({
            "tenant_id": s["tenant_id"], "tenant_name": t.name if t else s["tenant_id"],
            "source_name": s["source_name"], "first_day": bounds["first_day"], "last_day": last,
            "verified_days": s["verified_days"], "failed_days": s["failed_days"], "bytes": s["bytes"],
            "es_last_day": es_last["day"], "es_error": es_last["error"], "days_behind": behind,
            "missing_days": len(missing), "first_missing": missing[0].isoformat() if missing else None,
            "es_first_day": es_days[0].isoformat() if es_days else None,
            "data_first_day": min(target).isoformat() if target else None,
            "es_data_last_day": es_days[-1].isoformat() if es_days else None,
            "target_days": len(target), "done_days": len(target) - len(missing),
            "rate_per_day": round(rate, 2), "eta": eta,
            "scheduled": bool(src and src.schedule.enabled),
            "next_window": _next_window(src.schedule, now) if src else None,
        })

    # Dikkat gerektirenler
    queue = tasks.global_pause_state()
    workers = tasks.list_workers()
    task_list = tasks.list_tasks(200)
    alive_kinds = {k for w in workers if w["alive"] for k in w["kinds"]}
    attention = []
    if queue.get("paused"):
        attention.append({"kind": "global_pause", "by": queue.get("updated_by"), "at": queue.get("updated_at")})
    risky = at_risk(today) if with_es else []
    if risky:
        attention.append({"kind": "at_risk", "days": len(risky),
                          "soonest": min(r["days_left"] for r in risky)})
    problem_tasks = [t for t in task_list if (t["status"] == "failed"
                     or (t["status"] == "paused" and t["pause_reason"] in ("error", "stale")))
                     and not _redone(t, task_list)]
    if problem_tasks:
        attention.append({"kind": "failed_tasks", "count": len(problem_tasks),
                          "ids": [t["id"] for t in problem_tasks[:10]]})
    if tot["failed_days"]:
        attention.append({"kind": "failed_days", "count": tot["failed_days"]})
    from .backup import STALE, last_backup
    bk = last_backup()
    if not bk or not bk.get("ok") or dt.datetime.now(dt.timezone.utc) - bk["at"] > STALE:
        attention.append({"kind": "catalog_backup", "at": bk["at"] if bk else None,
                          "error": (bk or {}).get("error")})
    waiting_kinds = {t["kind"] for t in task_list if t["status"] == "queued"} - alive_kinds
    if waiting_kinds and not queue.get("paused"):
        attention.append({"kind": "no_worker", "kinds": sorted(waiting_kinds)})
    # Yalnızca bir iş türünü çalıştıracak hiç canlı worker kalmadıysa uyar (eski kayıtlar değil)
    dead_kinds = {k for w in workers if not w["alive"] for k in w["kinds"]} - alive_kinds
    dead = [w["id"] for w in workers if not w["alive"] and set(w["kinds"]) & dead_kinds]
    if dead:
        attention.append({"kind": "worker_down", "workers": dead, "kinds": sorted(dead_kinds)})

    # Büyüme tahmini: (kaynağın ortalama gün boyutu) × 365 × saklama yılı. ES'e GROWTH_IDLE_DAYS
    # gündür yeni veri gelmeyen kaynak büyümez: tahmini, bugünkü boyutu (+ ES'te kalan, henüz
    # arşivlenmemiş günler) olur.
    projection = []
    by_source = {(s["tenant_id"], s["source_name"]): s for s in summary}
    fresh_by = {(f["tenant_id"], f["source_name"]): f for f in freshness}
    for r in per_day:
        key = (r["tenant_id"], r["source_name"])
        t = tenants.get(r["tenant_id"])
        years = t.retention.archive_years if t else 5
        last_data = data_last.get(key)
        growing = last_data is None or (today - last_data).days <= GROWTH_IDLE_DAYS
        if growing:
            projected = int(r["avg_bytes"] * 365 * years)
        else:
            pending = (fresh_by.get(key) or {}).get("missing_days") or 0
            projected = int((by_source.get(key) or {}).get("bytes", 0) + r["avg_bytes"] * pending)
        projection.append({"tenant_id": r["tenant_id"], "source_name": r["source_name"],
                           "avg_day_bytes": r["avg_bytes"], "sample_days": r["days"], "years": years,
                           "growing": growing, "last_data_day": last_data.isoformat() if last_data else None,
                           "projected_bytes": projected})

    # Proje / ES sunucusu bazında ilerleme ve tahmin (bkz. progress.py)
    from . import es_load, progress
    from .scheduler import _setting, in_peak
    with catalog.connect() as conn:
        counts: dict = {}
        for r in conn.execute("SELECT tenant_id, source_name, days FROM es_indices").fetchall():
            c = counts.setdefault((r["tenant_id"], r["source_name"]), {})
            for d, n in (r["days"] or {}).items():
                if n:
                    day = dt.date.fromisoformat(d)
                    c[day] = c.get(day, 0) + n
        recent_rows = {(r["tenant_id"], r["source_name"]): int(r["rows"]) for r in conn.execute(
            """
            SELECT tenant_id, source_name, coalesce(sum(rows_written), 0) AS rows FROM export_jobs
             WHERE status IN ('verified','empty') AND coalesce(verified_at, finished_at) >= now() - %s * interval '1 day'
             GROUP BY 1, 2
            """, (progress.RATE_DAYS,)).fetchall()}
    done_by: dict = {}
    for ti, sn, d in done_days:
        done_by.setdefault((ti, sn), set()).add(d)
    peak_caps: dict = {}
    for t in tenants.values():
        for src in t.sources:
            if src.schedule.enabled and in_peak(now, src.schedule):
                peak_caps[src.url] = min(peak_caps.get(src.url, 99), src.schedule.peak_slices)
    progress_groups = progress.progress_groups(
        today, tenants, counts, done_by, {k: int(s["rows"]) for k, s in by_source.items()},
        recent_rows, _setting(es_load.SETTING), peak_caps)
    projection_groups = progress.projection_groups(
        tenants, progress_groups, {k: (int(s["bytes"]), int(s["rows"])) for k, s in by_source.items()})

    cap = storage_capacity()
    active = tasks.active_tasks(5)
    return {
        "progress_groups": progress_groups,
        "projection_groups": projection_groups,
        "generated_at": now.isoformat(),
        "totals": {**tot, "ratio": (tot["es_bytes"] / tot["bytes_with_es"]) if tot["bytes_with_es"] else None},
        "attention": attention,
        "running": active[0],
        "active_counts": active[1],
        "workers": workers,
        "freshness": freshness,
        "daily": daily,
        "projection": projection,
        "storage": {"used_bytes": tot["bytes"], "capacity_gb": cap.get("gb"),
                    # arşivden süresi dolan gün silinmediği için: geçmiş + saklama yılı boyunca gelecek yeni veri
                    "projected_bytes": sum(g["caught_up_bytes"] + g["projected_bytes"] for g in projection_groups)},
    }


# --- Açılış sayfası önbelleği -------------------------------------------------
# build() kaynak sayısıyla doğrusal büyür (onlarca kaynakta 10+ sn). Sonuç bellekte tutulur:
# CACHE_SECONDS içinde gelen istek hazır sonucu alır; daha eskiyse eski sonuç hemen döner ve
# arka planda yenisi hesaplanır. Yalnız hiç sonuç yokken istek hesabı bekler (eşzamanlı istekler
# tek hesabı paylaşır).
CACHE_SECONDS = 60
_CACHE: dict = {"data": None, "at": 0.0, "gen": 0}
_BUILD_LOCK = threading.Lock()


def _refresh() -> dict:
    gen = _CACHE["gen"]
    with catalog.shared_connection():
        data = build()
    if _CACHE["gen"] == gen:  # hesap sürerken invalidate() geldiyse eski sonucu saklama
        _CACHE.update(data=data, at=time.monotonic())
    return data


def _refresh_in_background() -> None:
    if not _BUILD_LOCK.acquire(blocking=False):
        return  # zaten hesaplanıyor

    def run() -> None:
        try:
            _refresh()
        except Exception:
            log.exception("açılış sayfası verisi yenilenemedi")
        finally:
            _BUILD_LOCK.release()

    threading.Thread(target=run, name="overview-refresh", daemon=True).start()


def cached_build() -> dict:
    data, at = _CACHE["data"], _CACHE["at"]
    if data is not None:
        if time.monotonic() - at >= CACHE_SECONDS:
            _refresh_in_background()
        return data
    with _BUILD_LOCK:
        if _CACHE["data"] is not None:  # beklerken başka istek hesapladı
            return _CACHE["data"]
        return _refresh()


def invalidate() -> None:
    """Sayfadaki bir değer değiştiğinde (ör. kapasite) sonraki istek taze hesap bekler."""
    _CACHE.update(data=None, at=0.0, gen=_CACHE["gen"] + 1)
