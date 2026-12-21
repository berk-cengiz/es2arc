"""ES bakımı: arşivlenmiş ve doğrulanmış indeksleri ES'ten silmek.

Silme her zaman indeks bazındadır (disk anında boşalır, compact / force merge gerekmez); belge
bazında silme (_delete_by_query) yapılmaz. Bir indeks şu koşulların hepsi sağlanınca silinebilir:

  1. Aktif (hâlâ yazılan) indeks değil: son kaydı en az ACTIVE_DAYS gün önce ve bir data stream'in
     ya da alias'ın yazılan (write) indeksi değil.
  2. Saklama süresi dolmuş: verisi olan her günü `bugün - es_days`'ten eski.
  3. Verisi olan her günü arşivde doğrulanmış ve arşivdeki kayıt sayısı o gün indeksteki kadar
     ya da fazla (gün birden fazla indekse yayılabilir).
  4. Tenant'ta WORM açıksa her günü kilitli.
  5. Geri kurma sınavı: her günden örnek belgeler arşivden geri kurulup ES'teki özgünüyle aynı
     çıkıyor (bkz. restore.py). Silmeden hemen önce çalışır; kalırsa indeks silinmez ve sınav
     yeniden geçene kadar otomatik silmede atlanır.

İndekslerin gün kapsamı (gün başına kayıt sayısı) ES'ten hesaplanıp kataloğa yazılır; eski aylar
değişmediği için yalnız belge sayısı değişen indeksler yeniden hesaplanır. Silmeden hemen önce
kapsam ES'ten yeniden okunur ve koşullar tekrar kontrol edilir.
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import logging

from psycopg.types.json import Jsonb

from . import catalog
from .config import SourceConfig, TenantConfig
from .es_source import make_client

log = logging.getLogger(__name__)

ACTIVE_DAYS = 2
DISK_WARN_PERCENT = 85


def _index_days(es, source: SourceConfig, index: str) -> dict[str, int]:
    resp = es.search(index=index, size=0, track_total_hits=False,
                     aggs={"d": {"date_histogram": {"field": source.timestamp_field, "calendar_interval": "day",
                                                    "time_zone": "UTC", "min_doc_count": 1}}})
    return {b["key_as_string"][:10]: b["doc_count"] for b in resp["aggregations"]["d"]["buckets"]}


def _cat(es, source: SourceConfig) -> list[dict]:
    rows = es.cat.indices(index=source.indices, format="json", bytes="b", s="index",
                          h="index,docs.count,pri.store.size,store.size,rep,health,status,creation.date")
    return [r for r in rows if r.get("status", "open") == "open"]


def _write_indices(es, source: SourceConfig) -> set[str]:
    """Desene uyan data stream'lerin ve alias'ların yazılan indeksleri (silinmemeli)."""
    out: set[str] = set()
    try:
        res = es.indices.resolve_index(name=source.indices, expand_wildcards="open")
        for ds in res.get("data_streams", []):
            if ds.get("backing_indices"):
                out.add(ds["backing_indices"][-1])
        for a in es.cat.aliases(format="json"):
            if str(a.get("is_write_index")).lower() == "true":
                out.add(a["index"])
    except Exception as exc:
        log.warning("yazılan indeksler belirlenemedi: %s", exc)
    return out


def _backing_indices(es, source: SourceConfig) -> set[str]:
    """Desene uyan data stream'lerin alt indeksleri (`.ds-<ad>-<tarih>-<sıra>`). Adları desene
    uymaz ama kaynağın verisini taşırlar; ES'e taze sorulur, hata olursa boş küme (silme reddedilir)."""
    try:
        res = es.indices.resolve_index(name=source.indices, expand_wildcards="open")
    except Exception as exc:
        log.warning("data stream alt indeksleri belirlenemedi: %s", exc)
        return set()
    return {i for ds in res.get("data_streams", []) for i in ds.get("backing_indices", [])}


def _cached(tenant_id: str, source_name: str) -> dict[str, dict]:
    with catalog.connect() as conn:
        rows = conn.execute("SELECT * FROM es_indices WHERE tenant_id=%s AND source_name=%s",
                            (tenant_id, source_name)).fetchall()
    return {r["index_name"]: r for r in rows}


def refresh(tenant: TenantConfig, source: SourceConfig, *, force: bool = False) -> int:
    """İndeks listesini ve gün kapsamını günceller; yeniden hesaplanan indeks sayısını döner."""
    es = make_client(source)
    try:
        current = _cat(es, source)
        writes = _write_indices(es, source)
        cache = _cached(tenant.id, source.name)
        recomputed = 0
        with catalog.connect() as conn:
            names = [r["index"] for r in current]
            conn.execute("DELETE FROM es_indices WHERE tenant_id=%s AND source_name=%s AND NOT (index_name = ANY(%s))",
                         (tenant.id, source.name, names))
            for r in current:
                docs = int(r.get("docs.count") or 0)
                c = cache.get(r["index"])
                days = c["days"] if c and c["docs"] == docs and not force else None
                if days is None:
                    days = _index_days(es, source, r["index"])
                    recomputed += 1
                conn.execute(
                    """
                    INSERT INTO es_indices (tenant_id, source_name, index_name, docs, pri_bytes, store_bytes,
                                            replicas, health, created_at, days, first_day, last_day, is_write,
                                            computed_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s, to_timestamp(%s / 1000.0), %s, %s, %s, %s, now())
                    ON CONFLICT (tenant_id, source_name, index_name) DO UPDATE SET
                        is_write=EXCLUDED.is_write, docs=EXCLUDED.docs, pri_bytes=EXCLUDED.pri_bytes, store_bytes=EXCLUDED.store_bytes,
                        replicas=EXCLUDED.replicas, health=EXCLUDED.health, days=EXCLUDED.days,
                        first_day=EXCLUDED.first_day, last_day=EXCLUDED.last_day,
                        computed_at=CASE WHEN es_indices.days = EXCLUDED.days THEN es_indices.computed_at ELSE now() END
                    """,
                    (tenant.id, source.name, r["index"], docs, int(r.get("pri.store.size") or 0),
                     int(r.get("store.size") or 0), int(r.get("rep") or 0), r.get("health"),
                     int(r.get("creation.date") or 0), Jsonb(days),
                     min(days) if days else None, max(days) if days else None, r["index"] in writes),
                )
        from .restore import save_index_meta
        for r in current:  # geri yazma için eşleme kaydı; indeks silinmeden önce mutlaka olmalı
            try:
                save_index_meta(es, tenant, source, r["index"])
            except Exception as exc:
                log.warning("indeks eşlemesi arşive yazılamadı (%s): %s", r["index"], exc)
        return recomputed
    finally:
        es.close()


def _evaluate(tenant: TenantConfig, source: SourceConfig, idx: dict, jobs: dict, today: dt.date) -> dict:
    days: dict[str, int] = idx["days"] or {}
    cutoff = today - dt.timedelta(days=tenant.retention.es_days)
    reasons = []
    last = dt.date.fromisoformat(max(days)) if days else None
    if idx.get("is_write") or (last and last >= today - dt.timedelta(days=ACTIVE_DAYS)):
        reasons.append("active")
    young = [d for d in days if dt.date.fromisoformat(d) > cutoff]
    if young:
        reasons.append("retention")
    not_archived, short, unlocked = [], [], []
    archived_rows = 0
    for d, n in days.items():
        j = jobs.get(dt.date.fromisoformat(d))
        if not j or j["status"] != "verified":
            not_archived.append(d)
            continue
        archived_rows += min(n, j["rows_written"] or 0)
        if (j["rows_written"] or 0) < n:
            short.append(d)
        if tenant.retention.lock != "none" and not (j["locked_until"] and j["locked_until"] > dt.datetime.now(dt.timezone.utc)):
            unlocked.append(d)
    if not_archived:
        reasons.append("not_archived")
    if short:
        reasons.append("count_mismatch")
    if unlocked:
        reasons.append("not_locked")
    check = idx.get("check")
    if check is not None and not check["ok"]:
        reasons.append("roundtrip_failed")
    verified_at = [jobs[dt.date.fromisoformat(d)]["verified_at"] for d in days
                   if jobs.get(dt.date.fromisoformat(d)) and jobs[dt.date.fromisoformat(d)]["verified_at"]]
    return {
        "index": idx["index_name"], "docs": idx["docs"], "pri_bytes": idx["pri_bytes"],
        "store_bytes": idx["store_bytes"], "replicas": idx["replicas"], "health": idx["health"],
        "first_day": idx["first_day"], "last_day": idx["last_day"], "days": len(days),
        "archived_days": len(days) - len(not_archived), "locked_days": len(days) - len(not_archived) - len(unlocked),
        "archived_rows": archived_rows, "not_archived": sorted(not_archived)[:10], "not_archived_count": len(not_archived),
        "short_days": sorted(short)[:10], "young_days": len(young), "computed_at": idx["computed_at"],
        "last_verified_at": max(verified_at) if verified_at else None,
        "check": {"ok": check["ok"], "checked_at": check["checked_at"], **(check["totals"] or {}),
                  "examples": check["examples"] or []} if check else None,
        "reasons": reasons, "deletable": not reasons and bool(days),
    }


def report(tenant: TenantConfig, source: SourceConfig) -> list[dict]:
    today = dt.datetime.now(dt.timezone.utc).date()
    cache = _cached(tenant.id, source.name)
    if not cache:
        return []
    first = min((c["first_day"] for c in cache.values() if c["first_day"]), default=today)
    jobs = {j["day"]: j for j in catalog.jobs_between(tenant.id, source.name, first, today)}
    from .restore import last_checks
    checks = last_checks(tenant.id, source.name)
    return [_evaluate(tenant, source, {**c, "check": checks.get(c["index_name"])}, jobs, today)
            for c in sorted(cache.values(), key=lambda c: c["index_name"])]


def cluster_disk(source: SourceConfig) -> list[dict]:
    es = make_client(source)
    try:
        out = []
        for n in es.cat.allocation(format="json", bytes="b"):
            if n.get("node") == "UNASSIGNED" or not n.get("disk.total"):
                continue
            out.append({"node": n["node"], "used": int(n["disk.used"]), "total": int(n["disk.total"]),
                        "percent": int(n["disk.percent"]), "indices": int(n["disk.indices"] or 0)})
        return out
    finally:
        es.close()


def delete_index(tenant: TenantConfig, source: SourceConfig, index: str, actor: str) -> dict:
    """Koşulları ES'ten taze veriyle yeniden kontrol edip indeksi siler."""
    if any(ch in index for ch in "*?,") or index.startswith("-"):
        raise ValueError(f"geçersiz indeks adı: {index}")
    refresh(tenant, source)
    es = make_client(source)
    try:
        if not fnmatch.fnmatchcase(index, source.indices) and index not in _backing_indices(es, source):
            raise ValueError(f"indeks bu kaynağın deseniyle eşleşmiyor: {index}")
        if index in _write_indices(es, source):
            raise ValueError(f"silinemez: {index} şu an yazılan indeks")
        days = _index_days(es, source, index)  # silmeden hemen önce taze kapsam
        # Zaman alanı boş belgeler hiçbir güne düşmez: arşivde yoktur, gün sayımında da görünmez.
        # İndeksteki belge sayısı günlerin toplamını aşıyorsa indeks silinmez (veri kaybı olurdu).
        total = int(es.count(index=index)["count"])
        if total != sum(days.values()):
            raise ValueError(f"silinemez: indekste {total:,} belge var ama günlere düşen {sum(days.values()):,}; "
                             f"{source.timestamp_field} alanı boş belgeler arşivlenmemiş olabilir")
        cache = _cached(tenant.id, source.name)
        if index not in cache:
            raise ValueError(f"indeks bulunamadı: {index}")
        idx = {**cache[index], "days": days}
        today = dt.datetime.now(dt.timezone.utc).date()
        first = min((dt.date.fromisoformat(d) for d in days), default=today)
        jobs = {j["day"]: j for j in catalog.jobs_between(tenant.id, source.name, first, today)}
        ev = _evaluate(tenant, source, idx, jobs, today)  # önceki sınav sonucu yok sayılır; aşağıda tazesi
        if not ev["deletable"]:
            raise ValueError(f"silinemez: {', '.join(ev['reasons'])}")
        from .restore import roundtrip_index, save_index_meta
        save_index_meta(es, tenant, source, index)  # hata verirse silinmez
        check = roundtrip_index(tenant, source, index, [d for d, n in days.items() if n])
        if not check["ok"]:
            raise ValueError(f"silinemez: geri kurma sınavı kaldı ({check['mismatch']} farklı belge, "
                             f"{check['sampled']} örnek)")
        ev["check"] = check
        es.indices.delete(index=index, expand_wildcards="none")
    finally:
        es.close()
    with catalog.connect() as conn:
        conn.execute(
            """
            INSERT INTO es_index_deletions (tenant_id, source_name, index_name, docs, pri_bytes, first_day, last_day,
                                            days, deleted_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (tenant.id, source.name, index, ev["docs"], ev["pri_bytes"], ev["first_day"], ev["last_day"],
             ev["days"], actor),
        )
        conn.execute("DELETE FROM es_indices WHERE tenant_id=%s AND source_name=%s AND index_name=%s",
                     (tenant.id, source.name, index))
    catalog.log_activity(actor, "es_index_delete", {"tenant": tenant.id, "source": source.name, "index": index,
                                                    "docs": ev["docs"], "pri_bytes": ev["pri_bytes"]})
    log.warning("ES indeksi silindi: %s (%s doc, %s bayt) - %s", index, ev["docs"], ev["pri_bytes"], actor)
    return ev


def set_replicas(tenant: TenantConfig, source: SourceConfig, replicas: int, actor: str) -> int:
    """Kaynağın indekslerinin kopya sayısını ayarlar (tek düğümlü kümede 0)."""
    es = make_client(source)
    try:
        es.indices.put_settings(index=source.indices, settings={"index": {"number_of_replicas": replicas}},
                                expand_wildcards="open")
        current = _cat(es, source)
    finally:
        es.close()
    n = len(current)
    # Rapor önbellekten okunur: yeni kopya sayısı yazılmazsa uyarı bir sonraki yenilemeye kadar geri gelir
    with catalog.connect() as conn:
        for r in current:
            conn.execute("UPDATE es_indices SET replicas=%s, health=%s WHERE tenant_id=%s AND source_name=%s AND index_name=%s",
                         (int(r.get("rep") or 0), r.get("health"), tenant.id, source.name, r["index"]))
    catalog.log_activity(actor, "es_replicas", {"tenant": tenant.id, "source": source.name, "replicas": replicas,
                                                "indices": n})
    return n


def deletions(tenant_id: str | None = None, limit: int = 100) -> list[dict]:
    with catalog.connect() as conn:
        return conn.execute(
            """
            SELECT * FROM es_index_deletions WHERE (%s::text IS NULL OR tenant_id=%s)
             ORDER BY deleted_at DESC LIMIT %s
            """,
            (tenant_id, tenant_id, limit),
        ).fetchall()


def auto_delete(now: dt.datetime | None = None) -> list[str]:
    """Otomatik silme açık kaynaklarda, son günü en az `grace_days` önce doğrulanmış silinebilir
    indeksleri siler (zamanlayıcıdan saatte bir çağrılır)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    deleted = []
    for t in catalog.list_tenants():
        tenant = catalog.get_tenant(t["id"])
        for source in tenant.sources:
            m = source.maintenance
            if not m.auto_delete:
                continue
            try:
                refresh(tenant, source)
                for ev in report(tenant, source):
                    if not ev["deletable"] or not ev["last_verified_at"]:
                        continue
                    if now - ev["last_verified_at"] < dt.timedelta(days=m.grace_days):
                        continue
                    delete_index(tenant, source, ev["index"], "otomatik silme")
                    deleted.append(ev["index"])
            except Exception:
                log.exception("otomatik silme başarısız: %s/%s", tenant.id, source.name)
    return deleted
