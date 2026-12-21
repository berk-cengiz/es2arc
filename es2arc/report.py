"""Aylık bütünlük raporu: bir kaynağın ayındaki her gün için arşiv, doğrulama ve WORM kilidi durumu.

Denetimde "bu ayın logları eksiksiz, değiştirilemez biçimde saklanıyor mu?" sorusunun kanıtı:
ES'teki kayıt sayısı ile arşivdeki sayı, dosya sayısı/boyutu, son doğrulama ve SHA-256 ile
derin doğrulama zamanı, kilit modu ve bitiş tarihi.
"""

from __future__ import annotations

import calendar
import datetime as dt

from . import catalog, storage
from .config import SourceConfig, TenantConfig

COLUMNS = ["day", "state", "es_count", "rows", "rows_match", "files", "bytes", "generation", "zstd",
           "lock_mode", "locked_until", "verified_at", "deep_verified_at", "deep_result", "error"]


def _deep_verifications(tenant_id: str, source_name: str, first: dt.date, last: dt.date) -> dict[str, tuple]:
    """Gün → (zaman, sonuç) — SHA-256 ile yapılan en son derin doğrulama."""
    out: dict[str, tuple] = {}
    with catalog.connect() as conn:
        rows = conn.execute(
            """
            SELECT finished_at, results FROM tasks
             WHERE kind = 'verify' AND tenant_id = %s AND source_name = %s AND (options->>'deep')::boolean
               AND date_to >= %s AND date_from <= %s AND finished_at IS NOT NULL
             ORDER BY finished_at
            """,
            (tenant_id, source_name, first, last),
        ).fetchall()
    for r in rows:
        for res in r["results"] or []:
            if res.get("day") and res.get("status") in ("ok", "failed"):
                out[res["day"]] = (r["finished_at"], res["status"])
    return out


def integrity(tenant: TenantConfig, source: SourceConfig, month: str) -> dict:
    first = dt.date.fromisoformat(month + "-01")
    last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
    with catalog.connect() as conn:
        jobs = {j["day"]: j for j in conn.execute(
            "SELECT * FROM export_jobs WHERE tenant_id=%s AND source_name=%s AND day BETWEEN %s AND %s",
            (tenant.id, source.name, first, last)).fetchall()}
        # ES bakımı önbelleği: ES'te verisi olup henüz arşivlenmemiş günleri de göstermek için
        es_days: dict[str, int] = {}
        for r in conn.execute("SELECT days FROM es_indices WHERE tenant_id=%s AND source_name=%s",
                              (tenant.id, source.name)).fetchall():
            for d, n in (r["days"] or {}).items():
                es_days[d] = es_days.get(d, 0) + n
    # ES bakımı önbelleği bu ayı hiç kapsamıyorsa "ES'te veri yok" denemez: durum bilinmiyor
    es_known = any(first.isoformat() <= d <= last.isoformat() for d in es_days)
    deep = _deep_verifications(tenant.id, source.name, first, last)
    fs = storage.open_fs(tenant.storage)
    now = dt.datetime.now(dt.timezone.utc)

    rows = []
    day = first
    while day <= last:
        key = day.isoformat()
        j = jobs.get(day)
        m: dict = {}
        if j and j["status"] == "verified" and j["manifest_path"]:
            try:
                m = storage.read_json(fs, j["manifest_path"])
            except Exception:  # manifest okunamazsa satır yine de çıkar, hata sütununda görünür
                m = {"_error": "manifest okunamadı"}
        es_count = j["es_count"] if j and j["es_count"] is not None else es_days.get(key)
        if j:
            state = j["status"]
        elif es_count:
            state = "not_archived"
        elif day >= now.date():
            state = "future"
        else:
            state = "no_data" if es_known else "unknown"
        lock = m.get("lock") or {}
        dv = deep.get(key)
        rows.append({
            "day": key, "state": state, "es_count": es_count,
            "rows": j["rows_written"] if j else None,
            "rows_match": (j["rows_written"] or 0) >= es_count if j and es_count is not None and state == "verified" else None,
            "files": len(m.get("files", [])) if m else None,
            "bytes": j["bytes_written"] if j else None,
            "generation": m.get("generation"), "zstd": (m.get("compression") or {}).get("level"),
            "lock_mode": lock.get("mode"),
            "locked_until": j["locked_until"].isoformat() if j and j["locked_until"] else None,
            "verified_at": j["verified_at"].isoformat() if j and j["verified_at"] else None,
            "deep_verified_at": dv[0].isoformat() if dv else None, "deep_result": dv[1] if dv else None,
            "error": (j["error"] if j else None) or m.get("_error"),
        })
        day += dt.timedelta(days=1)

    data_days = [r for r in rows if r["state"] not in ("no_data", "future", "unknown")]
    verified = [r for r in rows if r["state"] in ("verified", "empty")]
    summary = {
        "days_with_data": len(data_days),
        "verified": len(verified),
        "not_archived": sum(r["state"] == "not_archived" for r in rows),
        "failed": sum(r["state"] == "failed" for r in rows),
        "count_mismatch": sum(r["rows_match"] is False for r in rows),
        "locked": sum(bool(r["locked_until"]) and r["locked_until"] > now.isoformat() for r in rows),
        "deep_ok": sum(r["deep_result"] == "ok" for r in rows),
        "deep_failed": sum(r["deep_result"] == "failed" for r in rows),
        "rows": sum(r["rows"] or 0 for r in rows),
        "bytes": sum(r["bytes"] or 0 for r in rows),
    }
    summary["complete"] = (summary["days_with_data"] > 0 and summary["not_archived"] == 0 and summary["failed"] == 0
                           and summary["count_mismatch"] == 0 and summary["deep_failed"] == 0
                           and (tenant.retention.lock == "none" or summary["locked"] == len([r for r in verified if r["state"] == "verified"])))
    return {
        "tenant": tenant.id, "tenant_name": tenant.name, "source": source.name, "month": month,
        "generated_at": now.isoformat(), "lock_policy": tenant.retention.lock,
        "archive_years": tenant.retention.archive_years, "bucket": tenant.storage.bucket,
        "summary": summary, "rows": rows, "es_known": es_known,
    }
