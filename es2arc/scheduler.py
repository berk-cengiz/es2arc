"""Gece otomatik arşivleme ve "ES'ten silinmek üzere" uyarısı.

Kurallar (kaynağın `schedule` ayarı açıksa):
- Yalnızca pencere içinde (ör. 01:00-06:00, kaynağın saat diliminde) yeni aktarım başlatılır.
- Aynı ES'ten (url) aynı anda tek aktarım: kuyrukta / çalışan aktarım varsa yenisi eklenmez.
- Sıra: önce dün; dün arşivliyse ES'te hâlâ duran en eski arşivlenmemiş gün (ilk geçiş).
- Aktarılan her gün ardından yeniden sıkıştırılır (+ WORM açıksa kilitlenir).
- Son 12 saatte başarısız olan gün hemen tekrar denenmez (sonsuz döngü olmasın).
- Pencere dolduktan sonra başlamamış zamanlanmış aktarım iptal edilir (bkz. tasks.py).

Silinme uyarısı: ES günü `gün + es_days`'te siler (ILM). Bu tarihe 7 günden az kalan ve
doğrulanmamış her gün uyarıdır.
"""

from __future__ import annotations

import datetime as dt
import logging
import time
from zoneinfo import ZoneInfo

from . import catalog, es_load, tasks
from .config import ScheduleConfig

log = logging.getLogger(__name__)

SCHEDULER = "zamanlayıcı"
# expired: saklama süresi dolup arşivden silinmiş gün; ES'te dursa da yeniden aktarılmaz
DONE = ("verified", "empty", "expired")
RETRY_AFTER = dt.timedelta(hours=12)
# ILM bir günün indekslerini silerken yarım kalmış günü aktarmamak için ES'teki en eski
# günün 1 gün sonrasından başlanır.
SAFETY_DAYS = 1
WARN_DAYS = 7
# Küçük günler tek işte toplanır (her gün için ayrı iş + tur beklemesi ES'i boşta bırakıyordu).
# Toplam ES kaydı BATCH_ROWS'u, gün sayısı BATCH_DAYS'i aşmaz; ilk gün her zaman alınır.
BATCH_ROWS = 2_000_000
BATCH_DAYS = 50
# ES yük ölçümü en fazla bu aralıkla yapılır (zamanlayıcı turu daha sık dönse de)
LOAD_SAMPLE_SECONDS = 55
# Geri basınç: kuyrukta bu kadar recompact günü birikince zamanlayıcı geçmiş günleri aktarmayı
# bırakır, yalnız dünü aktarır (recompact bitip gün kilitlenene kadar gün WORM'suz kalır;
# aktarım recompact'tan hızlıyken kilitsiz gün sayısı sınırsız büyüyordu). Belgeleri aktarımda
# nota çeviren kaynaklar (blobs.when=export) tek geçişte son hâlinde yazıldığı için muaftır:
# onların recompact'ı yalnız kilit + arama indeksi.
RECOMPACT_BACKLOG_LIMIT = 300
_backpressure = False


def single_pass(source) -> bool:
    """Aktarım günü son hâlinde mi yazıyor (recompact yalnız kilitleyip indeksleyecek)?"""
    return source.blobs.mode != "note" or source.blobs.when == "export"


def export_level(source) -> int:
    """Tek geçişte aktarım doğrudan recompact seviyesinde yazar; yoksa hızlı seviye (9)."""
    return source.recompact_level if single_pass(source) else 9


def recompact_backlog() -> int:
    with catalog.connect() as conn:
        return conn.execute("SELECT count(*) AS n FROM tasks WHERE kind='recompact' AND status='queued'"
                            " AND NOT coalesce((options->>'light')::boolean, false)").fetchone()["n"]


def _hm(s: str) -> dt.time:
    h, m = s.split(":")
    return dt.time(int(h), int(m))


def _window(now: dt.datetime, sched: ScheduleConfig) -> tuple[str, str]:
    """O günün penceresi: cumartesi/pazar için hafta sonu penceresi tanımlıysa o."""
    local = now.astimezone(ZoneInfo(sched.timezone))
    if local.weekday() >= 5 and sched.weekend_start and sched.weekend_end:
        return sched.weekend_start, sched.weekend_end
    return sched.window_start, sched.window_end


def _in_range(local: dt.time, ws: str, we: str) -> bool:
    start, end = _hm(ws), _hm(we)
    if start <= end:
        return start <= local < end
    return local >= start or local < end  # gece yarısını aşan pencere (ör. 22:00-04:00)


def in_window(now: dt.datetime, sched: ScheduleConfig) -> bool:
    local = now.astimezone(ZoneInfo(sched.timezone)).time()
    return _in_range(local, *_window(now, sched))


def in_peak(now: dt.datetime, sched: ScheduleConfig) -> bool:
    """Hafta içi mesai saatlerinde mi (tanımlıysa)."""
    if not (sched.peak_start and sched.peak_end):
        return False
    local = now.astimezone(ZoneInfo(sched.timezone))
    return local.weekday() < 5 and _in_range(local.time(), sched.peak_start, sched.peak_end)


def window_end(now: dt.datetime, sched: ScheduleConfig) -> dt.datetime:
    """İçinde bulunulan pencerenin bitiş anı (UTC)."""
    tz = ZoneInfo(sched.timezone)
    local = now.astimezone(tz)
    end = dt.datetime.combine(local.date(), _hm(_window(now, sched)[1]), tzinfo=tz)
    if end <= local:
        end += dt.timedelta(days=1)
    return end.astimezone(dt.timezone.utc)


def candidate_days(today: dt.date, es_days: int) -> list[dt.date]:
    """Öncelik sırasıyla: dün, sonra ES'te duran en eski günden ileriye."""
    yesterday = today - dt.timedelta(days=1)
    oldest = today - dt.timedelta(days=es_days - SAFETY_DAYS)
    backfill = [oldest + dt.timedelta(days=i) for i in range((yesterday - oldest).days)]
    return [yesterday, *backfill]


def es_day_counts(tenant_id: str, source_name: str) -> dict[dt.date, int]:
    """ES bakımı önbelleğine göre günlük kayıt sayıları (yalnız verisi olan günler)."""
    with catalog.connect() as conn:
        rows = conn.execute("SELECT days FROM es_indices WHERE tenant_id=%s AND source_name=%s",
                            (tenant_id, source_name)).fetchall()
    counts: dict[dt.date, int] = {}
    for r in rows:
        for d, n in (r["days"] or {}).items():
            if n:
                day = dt.date.fromisoformat(d)
                counts[day] = counts.get(day, 0) + n
    return counts


def es_data_days(tenant_id: str, source_name: str) -> list[dt.date]:
    """ES bakımı önbelleğine göre ES'te verisi olan günler (eskiden yeniye)."""
    return sorted(es_day_counts(tenant_id, source_name))


def _eligible(job: dict | None, now: dt.datetime) -> bool:
    if not job:
        return True
    if job["status"] in DONE or job["status"] in ("running", "written"):
        return False
    if job["status"] == "failed" and job.get("finished_at") and now - job["finished_at"] < RETRY_AFTER:
        return False
    return True


def next_day(today: dt.date, es_days: int, jobs: dict[dt.date, dict], now: dt.datetime,
             candidates: list[dt.date] | None = None) -> dt.date | None:
    for day in candidates if candidates is not None else candidate_days(today, es_days):
        if _eligible(jobs.get(day), now):
            return day
    return None


def batch_days(first: dt.date, candidates: list[dt.date], jobs: dict[dt.date, dict], now: dt.datetime,
               counts: dict[dt.date, int], yesterday: dt.date) -> list[dt.date]:
    """`first` ile başlayıp aday sırasıyla, toplamı BATCH_ROWS'u aşmayan uygun günler. Dün tek başına
    gider (gecenin asıl işi); sayısı bilinmeyen gün toplanmaz. Yayılım tasks.MAX_DAYS'i aşmaz."""
    days = [first]
    if first == yesterday or first not in counts:
        return days
    total = counts[first]
    for d in candidates[candidates.index(first) + 1:]:
        if len(days) >= BATCH_DAYS:
            break
        if d == yesterday or d in days or not _eligible(jobs.get(d), now) or d not in counts:
            continue
        if total + counts[d] > BATCH_ROWS:
            break
        if (max(days + [d]) - min(days + [d])).days >= tasks.MAX_DAYS:
            break
        days.append(d)
        total += counts[d]
    return sorted(days)


def _last_exports() -> dict[tuple[str, str], dt.datetime]:
    """Kaynak başına son aktarım işinin oluşturulma zamanı (ES sırasını adil dağıtmak için)."""
    with catalog.connect() as conn:
        rows = conn.execute(
            "SELECT tenant_id, source_name, max(created_at) AS at FROM tasks WHERE kind='export' GROUP BY 1, 2"
        ).fetchall()
    return {(r["tenant_id"], r["source_name"]): r["at"] for r in rows}


def _active_exports() -> list[dict]:
    with catalog.connect() as conn:
        return conn.execute(
            "SELECT tenant_id, source_name FROM tasks WHERE kind='export' AND status IN ('queued','running','paused')"
        ).fetchall()


def _load_states(tenants: dict, now: dt.datetime) -> dict[str, dict]:
    """Zamanlaması açık kaynakların ES'lerini ölçer, yük durumunu günceller ve kaydeder."""
    urls: dict[str, object] = {}
    for tenant in tenants.values():
        for source in tenant.sources:
            if source.schedule.enabled:
                urls.setdefault(source.url, source)
    prev = _setting(es_load.SETTING)
    # Tur birkaç saniyede bir döner; ES'i her turda ölçmeye gerek yok
    if urls and all(url in prev and prev[url].get("at")
                    and (now - dt.datetime.fromisoformat(prev[url]["at"])).total_seconds() < LOAD_SAMPLE_SECONDS
                    for url in urls):
        return prev
    states = {}
    for url, source in urls.items():
        try:
            s = es_load.sample(source)
        except Exception as exc:
            s = {"status": "unreachable", "error": str(exc)[:200]}
        old = prev.get(url) or {}
        states[url] = new = es_load.decide(old, s, now)
        if (old.get("cap"), old.get("block")) != (new["cap"], new["block"]):
            log.warning("zamanlayıcı: %s yük durumu: %s -> en fazla %s dilim%s", url, new["reason"],
                        new["cap"] or "sınırsız", ", yeni aktarım yok" if new["block"] else "")
    _set_setting(es_load.SETTING, states)
    return states


def tick(now: dt.datetime | None = None) -> list[int]:
    """Bir tur: uygun kaynaklar için birer aktarım işi kuyruğa ekler; eklenen iş no'larını döner."""
    now = now or dt.datetime.now(dt.timezone.utc)
    today = now.date()
    if tasks.global_pause_state().get("paused"):
        return []
    active = _active_exports()
    busy_urls: set[str] = set()
    tenants = {t["id"]: catalog.get_tenant(t["id"]) for t in catalog.list_tenants()}
    for a in active:
        t = tenants.get(a["tenant_id"])
        try:
            busy_urls.add(t.source(a["source_name"]).url if t else "")
        except KeyError:
            pass
    loads = _load_states(tenants, now)
    global _backpressure
    backlog = recompact_backlog()
    pressure = backlog >= RECOMPACT_BACKLOG_LIMIT
    if pressure != _backpressure:
        _backpressure = pressure
        log.warning("zamanlayıcı: recompact kuyruğu %d gün; %s", backlog,
                    "geçmiş günlerin aktarımı duraklatıldı (yalnız dün)" if pressure else "geçmiş günlerin aktarımı sürüyor")

    # Her ES'e aynı anda tek aktarım açılır. Önce her kaynağın sıradaki gününü bul, sonra ES başına
    # birini seç: dünü eksik olan önce, sonra en uzun süredir aktarım almayan. Sabit liste sırası
    # arkadaki kaynakları aç bırakıyordu (öndeki birikmişini bitirene dek dün bile aktarılmıyordu).
    plans: dict[str, list[tuple]] = {}
    for tenant in tenants.values():
        for source in tenant.sources:
            sched = source.schedule
            if not sched.enabled or not in_window(now, sched) or source.url in busy_urls:
                continue
            load = loads.get(source.url) or {}
            if load.get("block"):
                continue
            first = today - dt.timedelta(days=tenant.retention.es_days)
            yesterday = today - dt.timedelta(days=1)
            candidates = None
            counts: dict[dt.date, int] = {}
            if sched.backfill_all:
                counts = es_day_counts(tenant.id, source.name)
                old = [d for d in sorted(counts) if d < yesterday]
                if old:  # önbellek yoksa (henüz hesaplanmadıysa) son es_days ile devam
                    candidates = [yesterday, *old]
                    first = min(first, old[0])
            jobs = {j["day"]: j for j in catalog.jobs_between(tenant.id, source.name, first, today)}
            if pressure and not single_pass(source):
                candidates = [yesterday]
            day = next_day(today, tenant.retention.es_days, jobs, now, candidates)
            if day is None:
                continue
            days = batch_days(day, candidates, jobs, now, counts, yesterday) if candidates else [day]
            plans.setdefault(source.url, []).append((tenant, source, load, days, yesterday))

    last = _last_exports() if plans else {}
    never = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    created = []
    for url, options in plans.items():
        tenant, source, load, days, yesterday = min(
            options, key=lambda o: (o[3][0] != o[4], last.get((o[0].id, o[1].name)) or never))
        sched = source.schedule
        opts = {"force": False, "zstd_level": export_level(source), "then": ["recompact"],
                "scheduled": True, "not_after": window_end(now, sched).isoformat()}
        peak_cap = sched.peak_slices if in_peak(now, sched) else None
        caps = [c for c in (peak_cap, load.get("cap")) if c]
        if caps and min(caps) < source.parallel_slices:
            opts["max_slices"] = min(caps)
            after = min(c for c in (load.get("cap"), source.parallel_slices) if c)
            if peak_cap and after > opts["max_slices"]:
                # Mesaide açılan iş mesai bitince gece dilim sayısına çıkabilsin (büyük gün
                # yoksa gece boyunca tek dilimde kalıyordu).
                opts["after_peak_slices"] = after
        if len(days) > 1:
            opts["days"] = [d.isoformat() for d in days]
        task_id = tasks.create_task("export", tenant.id, source.name, days[0], days[-1], opts, SCHEDULER)
        created.append(task_id)
        if len(days) > 1:
            log.info("zamanlayıcı: %s/%s %d gün (%s..%s) aktarımı kuyruğa alındı (iş %s)", tenant.id,
                     source.name, len(days), days[0], days[-1], task_id)
        else:
            log.warning("zamanlayıcı: %s/%s %s aktarımı kuyruğa alındı (iş %s)", tenant.id, source.name, days[0], task_id)
    return created


_COUNT_CACHE: dict[tuple, tuple[float, dict | None]] = {}
COUNT_CACHE_SECONDS = 3600


def _es_counts(source, first: dt.date, last: dt.date) -> dict[dt.date, int] | None:
    """ES'teki günlük kayıt sayıları (1 saat önbellekli). ES'e ulaşılamazsa None."""
    from .es_source import daily_counts, make_client

    key = (source.url, source.indices, source.timestamp_field, first, last)
    hit = _COUNT_CACHE.get(key)
    if hit and time.monotonic() - hit[0] < COUNT_CACHE_SECONDS:
        return hit[1]
    try:
        es = make_client(source)
        try:
            counts = daily_counts(es, source, first, last)
        finally:
            es.close()
    except Exception as exc:
        log.warning("uyarı için ES sayımı alınamadı (%s): %s", source.name, exc)
        counts = None
    _COUNT_CACHE[key] = (time.monotonic(), counts)
    return counts


def _es_oldest(source) -> dt.date | None:
    """ES'teki en eski kaydın günü (1 saat önbellekli). Alınamazsa None (uyarı yine gösterilir)."""
    from .es_source import make_client, oldest_day

    key = ("oldest", source.url, source.indices, source.timestamp_field)
    hit = _COUNT_CACHE.get(key)
    if hit and time.monotonic() - hit[0] < COUNT_CACHE_SECONDS:
        return hit[1]
    try:
        es = make_client(source)
        try:
            day = oldest_day(es, source)
        finally:
            es.close()
        if not isinstance(day, dt.date):
            day = None
    except Exception as exc:
        log.warning("uyarı için ES'teki en eski gün alınamadı (%s): %s", source.name, exc)
        day = None
    _COUNT_CACHE[key] = (time.monotonic(), day)
    return day


def _setting(key: str) -> dict:
    with catalog.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=%s", (key,)).fetchone()
    return row["value"] if row else {}


def _set_setting(key: str, value: dict) -> None:
    from psycopg.types.json import Jsonb
    with catalog.connect() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at, updated_by) VALUES (%s, %s, now(), %s)
            ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now(), updated_by=EXCLUDED.updated_by
            """,
            (key, Jsonb(value), SCHEDULER),
        )


def span_chunks(days: list[dt.date], max_span: int) -> list[list[dt.date]]:
    """Sıralı günleri, her parçanın ilk ve son günü arası en fazla `max_span` gün olacak şekilde böler."""
    parts: list[list[dt.date]] = []
    for d in sorted(days):
        if parts and (d - parts[-1][0]).days + 1 <= max_span:
            parts[-1].append(d)
        else:
            parts.append([d])
    return parts


def weekly_deep_verify(now: dt.datetime | None = None) -> list[int]:
    """Pazar günü pencere içinde, haftada bir kez: her kaynaktan rastgele doğrulanmış günler için
    derin (SHA-256) doğrulama işi açar."""
    import random
    now = now or dt.datetime.now(dt.timezone.utc)
    created = []
    week = now.strftime("%G-W%V")
    done = _setting("deep_verify_weeks")
    for t in catalog.list_tenants():
        tenant = catalog.get_tenant(t["id"])
        for source in tenant.sources:
            sched = source.schedule
            key = f"{tenant.id}/{source.name}"
            if not (sched.enabled and sched.weekly_deep_verify) or done.get(key) == week:
                continue
            local = now.astimezone(ZoneInfo(sched.timezone))
            if local.weekday() != 6 or not in_window(now, sched):
                continue
            with catalog.connect() as conn:
                days = [r["day"] for r in conn.execute(
                    "SELECT day FROM export_jobs WHERE tenant_id=%s AND source_name=%s AND status='verified' AND rows_written > 0",
                    (tenant.id, source.name)).fetchall()]
            if days:
                sample = sorted(random.sample(days, min(sched.deep_verify_sample, len(days))))
                # Bir iş en fazla tasks.MAX_DAYS günlük aralık kapsar; yıllara yayılan örneklem parçalanır.
                # Bir kaynaktaki hata diğer kaynakları durdurmaz ve her dakika yeniden denenmez.
                try:
                    for part in span_chunks(sample, tasks.MAX_DAYS):
                        task_id = tasks.create_task("verify", tenant.id, source.name, part[0], part[-1],
                                                    {"deep": True, "days": [d.isoformat() for d in part],
                                                     "scheduled": True}, SCHEDULER)
                        created.append(task_id)
                        log.warning("zamanlayıcı: %s haftalık derin doğrulama (%d gün, iş %s)", key, len(part), task_id)
                except Exception:
                    log.exception("zamanlayıcı: %s haftalık derin doğrulama işi açılamadı", key)
            done[key] = week
            _set_setting("deep_verify_weeks", done)
    return created


# ES'teki en eski kayıt, saklama sınırından bu kadar gün daha eskiyse ES o kaynağı silmiyor sayılır
KEEP_MARGIN_DAYS = 7


def at_risk(today: dt.date | None = None) -> list[dict]:
    """ES'ten silinmesine WARN_DAYS'ten az kalmış, ES'te verisi olan ve arşivlenmemiş günler.

    `retention.es_deletes` kapalıysa (ES silmiyor) kaynak atlanır; açık olsa da ES'te saklama
    sınırından `KEEP_MARGIN_DAYS` gün daha eski kayıt varsa o kaynak silinmiyor demektir, atlanır.
    ES'e ulaşılamazsa gün yine
    gösterilir (es_count=None: kontrol edilemedi), risk gözden kaçmasın diye.
    """
    today = today or dt.datetime.now(dt.timezone.utc).date()
    out = []
    for t in catalog.list_tenants():
        tenant = catalog.get_tenant(t["id"])
        if not tenant.retention.es_deletes:
            continue
        es_days = tenant.retention.es_days
        first = today - dt.timedelta(days=es_days)
        last = first + dt.timedelta(days=WARN_DAYS - 1)
        for source in tenant.sources:
            jobs = {j["day"]: j for j in catalog.jobs_between(tenant.id, source.name, first, last)}
            pending = [first + dt.timedelta(days=i) for i in range(WARN_DAYS)]
            pending = [d for d in pending if not (jobs.get(d) and jobs[d]["status"] in DONE)]
            if not pending:
                continue
            counts = _es_counts(source, first, last)
            # ES saklama süresinden epey eski veriyi hâlâ tutuyorsa bu kaynakta silmiyor demektir
            # (ILM yok ya da daha uzun): "silinmek üzere" uyarısı yanlış alarm olur
            if counts is not None:
                oldest = _es_oldest(source)
                if oldest is not None and oldest < first - dt.timedelta(days=KEEP_MARGIN_DAYS):
                    continue
            for day in pending:
                es_count = counts.get(day, 0) if counts is not None else None
                if es_count == 0:
                    continue  # ES'te o gün veri yok: silinecek bir şey de yok
                job = jobs.get(day)
                out.append({
                    "tenant_id": tenant.id, "source_name": source.name, "day": day,
                    "deletes_on": day + dt.timedelta(days=es_days),
                    "days_left": (day + dt.timedelta(days=es_days) - today).days,
                    "status": job["status"] if job else "missing",
                    "es_count": es_count,
                    "scheduled": source.schedule.enabled,
                })
    return out


def run_scheduler(interval_seconds: float = 5.0, once: bool = False) -> None:
    catalog.wait_ready()
    catalog.init_schema()
    from .resources import start_sampler
    start_sampler("scheduler")
    log.warning("zamanlayıcı başladı (her %.0f sn)", interval_seconds)
    last_maintenance = 0.0
    while True:
        try:
            tick()
            if not tasks.global_pause_state().get("paused"):
                weekly_deep_verify()
        except Exception:
            log.exception("zamanlayıcı turu başarısız")
        try:
            from .backup import maybe_backup
            maybe_backup()  # günde bir katalog yedeği
        except Exception:
            log.exception("katalog yedeği kontrolü başarısız")
        # ES bakımı saatte bir: en eskiden arşivleyen kaynakların indeks kapsamı tazelenir,
        # otomatik silme açık kaynaklarda silinebilir indeksler silinir
        if time.monotonic() - last_maintenance >= 3600:
            last_maintenance = time.monotonic()
            try:
                if not tasks.global_pause_state().get("paused"):
                    from .maintenance import auto_delete, refresh
                    for t in catalog.list_tenants():
                        tenant = catalog.get_tenant(t["id"])
                        for source in tenant.sources:
                            if source.schedule.enabled and source.schedule.backfill_all and not source.maintenance.auto_delete:
                                refresh(tenant, source)
                    auto_delete()
            except Exception:
                log.exception("ES bakımı turu başarısız")
            try:
                if not tasks.global_pause_state().get("paused"):
                    from .expire import run_daily
                    run_daily()  # günde bir kez: saklama süresi dolan arşiv günleri
            except Exception:
                log.exception("süresi dolan arşiv günleri silinemedi")
        if once:
            return
        time.sleep(interval_seconds)
