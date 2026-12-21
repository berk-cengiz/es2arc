"""Bir (tenant, kaynak, gün) birimini ES'ten okuyup arşive yazar, manifest üretir ve doğrular.

Hız: gün `parallel_slices` zaman penceresine bölünür (saatlik kayıt sayılarına göre dengeli),
her pencere aynı PIT ile ayrı süreçte okunur. (ES "slice" shard'a göre böldüğünden az shard'lı
indekslerde işe yaramıyor.)
Her dilim içinde ES'ten sonraki sayfa arka planda istenirken önceki sayfa dönüştürülür, Parquet
dosyası da arka planda sıkıştırılıp yüklenir. Belgeleri nota çevirme varsayılan olarak
recompact aşamasına bırakılır (blobs.when).
"""

from __future__ import annotations

import datetime as dt
import logging
import multiprocessing as mp
import os
import queue
import time
from dataclasses import dataclass
from typing import Any, Callable

from . import __version__, catalog, storage
from .blobs import BlobNoter
from .config import SourceConfig, TenantConfig
from .es_source import (Pacer, close_pit, count_day, day_query, estimate_es_bytes, hourly_counts,
                        iter_day_batches, make_client, open_pit, prefetch, split_day)
from .profiles import resolve_mapping
from .transform import SCHEMA_VERSION, hit_to_row
from .verify import verify_day
from .writer import DayWriter

log = logging.getLogger(__name__)


@dataclass
class ExportResult:
    day: dt.date
    status: str
    es_count: int = 0
    rows: int = 0
    bytes: int = 0
    files: int = 0
    skipped: bool = False
    slowdowns: int = 0
    error: str | None = None


def make_noter(source: SourceConfig) -> BlobNoter | None:
    if source.blobs.mode != "note":
        return None
    return BlobNoter(keep_kinds=source.blobs.keep_kinds, min_length=source.blobs.min_length)


def blob_section(source: SourceConfig, noter: BlobNoter | None, stats: dict | None = None) -> dict:
    """Manifest'in belge bölümü. `applied`: belgeler bu nesilde nota çevrildi mi."""
    section: dict[str, Any] = {"policy": source.blobs.model_dump(),
                               "applied": noter is not None or stats is not None}
    if stats is not None:
        section.update(stats)
    elif noter is not None:
        section.update(noter.stats.to_dict())
    return section


def export_noter(source: SourceConfig) -> BlobNoter | None:
    """Aktarım sırasında kullanılacak not çevirici (blobs.when=recompact ise yok)."""
    return make_noter(source) if source.blobs.when == "export" else None


class SliceError(RuntimeError):
    """Dilim sürecindeki hata. Asıl istisna (ör. elasticsearch ApiError) süreçler arasında
    pickle ile geri yüklenemeyebiliyor; o zaman havuzun sonuç iş parçacığı ölür ve iş sonsuza
    kadar bekler. Bu yüzden ana sürece hep düz metin taşıyan bu hata gider."""


def _slice_worker_init(level: int) -> None:
    """spawn ile açılan dilim süreçlerinde log ayarı yok; uyarılar (429 vb.) konteyner loguna düşsün."""
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def _export_slice_safe(job: dict) -> dict:
    try:
        return _export_slice(job)
    except BaseException as exc:
        log.exception("dilim %s hata verdi", job.get("slice_id"))
        raise SliceError(f"dilim {job.get('slice_id')}: {type(exc).__name__}: {exc}") from None


def _export_slice(job: dict) -> dict:
    """Bir dilimi okuyup Parquet dosyalarını yazar. Ayrı süreçte de çalışır (argümanlar düz veri)."""
    tenant = TenantConfig.model_validate(job["tenant"])
    source = SourceConfig.model_validate(job["source"])
    day = dt.date.fromisoformat(job["day"])
    progress_q = job.get("progress_q")
    on_batch = job.get("on_batch")  # aynı süreçte çalışırken doğrudan geri çağırma
    mapping = resolve_mapping(source.profile, source.fields)  # manifest'e yazılır
    es = make_client(source)
    s3 = storage.open_fs(tenant.storage)
    writer = DayWriter(s3, storage.day_dir(tenant.storage, source.name, day),
                       rows_per_file=source.rows_per_file, max_buffer_bytes=source.max_file_mb * 1024 * 1024,
                       zstd_level=job["zstd_level"], sort_by=source.sort_by,
                       name_prefix=f"part-s{job['slice_id']:02d}-" if job["slice_max"] > 1 else "part-")
    noter = export_noter(source)
    pacer = Pacer(source)
    read = 0
    try:
        window = tuple(dt.datetime.fromisoformat(x) for x in job["window"]) if job.get("window") else None
        batches = iter_day_batches(es, source, day, pacer=pacer, pit_id=job["pit_id"], window=window)
        for hits in prefetch(batches):
            writer.add([hit_to_row(h, mapping, source.timestamp_field, noter) for h in hits])
            read += len(hits)
            if progress_q is not None:
                progress_q.put((job["slice_id"], read, pacer.slowdowns))
            if on_batch is not None:
                on_batch(job["slice_id"], read, pacer.slowdowns)
        files = writer.close()
    finally:
        es.close()
    return {"slice_id": job["slice_id"], "window": job.get("window"), "files": files, "read": read,
            "slowdowns": pacer.slowdowns,
            "batch_size": pacer.batch_size, "throttle_ms": pacer.throttle_ms,
            "byte_shrinks": pacer.byte_shrinks, "largest_page": pacer.largest_page,
            "blob_stats": noter.stats.to_dict() if noter is not None else None}


def _merge_blob_stats(parts: list[dict | None]) -> dict | None:
    from .blobs import BlobStats
    if all(p is None for p in parts):
        return None
    total = BlobStats()
    for p in parts:
        if p:
            total.merge(BlobStats(noted=p["noted"], chars_removed=p["chars_removed"], by_kind=dict(p["by_kind"])))
    return total.to_dict()


def _pool_pids(pool) -> set[int]:
    return {p.pid for p in getattr(pool, "_pool", [])}


def _pool_lost_worker(pool, pids: set[int]) -> bool:
    """Havuzdaki bir süreç öldü mü (çıkış kodu var ya da Pool onu yenisiyle değiştirdi)?"""
    procs = list(getattr(pool, "_pool", []))
    return any(p.exitcode is not None for p in procs) or {p.pid for p in procs} != pids


def _read_day(tenant: TenantConfig, source: SourceConfig, day: dt.date, es, zstd_level: int, es_count: int,
              progress: Callable[[int, int], None] | None,
              slice_limit: Callable[[], int] | None = None) -> list[dict]:
    """Günü dilimlere bölüp okur; dilim sonuçlarını döner. `progress` hata yükseltirse
    (hemen durdur) tüm dilimler kesilir. `slice_limit` verilirse aynı anda en fazla o kadar dilim
    okunur (her saniye yeniden sorulur; ör. mesai bitince artar). Başlamış dilim kesilmez."""
    wanted = max(1, min(source.parallel_slices, os.cpu_count() or 1))
    windows = split_day(day, hourly_counts(es, source, day), wanted) if wanted > 1 else [None]
    slices = len(windows)
    pit_id = open_pit(es, source, day)
    base = {"tenant": tenant.model_dump(mode="json"), "source": source.model_dump(mode="json"),
            "day": day.isoformat(), "pit_id": pit_id, "slice_max": slices, "zstd_level": zstd_level}

    def job(i: int) -> dict:
        w = windows[i]
        return {**base, "slice_id": i, "window": [w[0].isoformat(), w[1].isoformat()] if w else None}

    try:
        if slices == 1:
            def on_batch(_sid: int, read: int, _slow: int) -> None:
                if progress:
                    progress(read, es_count)
            return [_export_slice({**job(0), "on_batch": on_batch})]

        ctx = mp.get_context("spawn")  # iş parçacıklı süreçte fork güvenli değil
        with ctx.Manager() as manager:
            q = manager.Queue()
            pool = ctx.Pool(processes=slices, initializer=_slice_worker_init,
                            initargs=(logging.getLogger().getEffectiveLevel(),))
            try:
                pending: list = []

                def launch() -> None:
                    cap = max(1, slice_limit()) if slice_limit else slices
                    while len(pending) < slices and sum(not r.ready() for r in pending) < cap:
                        pending.append(pool.apply_async(_export_slice_safe,
                                                        ({**job(len(pending)), "progress_q": q},)))

                launch()
                done_by_slice = [0] * slices
                last = 0.0
                pids = _pool_pids(pool)
                while len(pending) < slices or not all(r.ready() for r in pending):
                    if _pool_lost_worker(pool, pids):
                        # Ölen dilimin (ör. bellek sınırı/OOM) sonucu hiç gelmez; Pool yerine yenisini
                        # açar ama işi yeniden çalıştırmaz. Beklemek işi sonsuza dek asılı bırakırdı.
                        raise RuntimeError("dilim süreci beklenmedik biçimde sonlandı (bellek sınırı/OOM olabilir)")
                    try:
                        sid, read, _slow = q.get(timeout=1)
                        done_by_slice[sid] = read
                    except queue.Empty:
                        pass
                    if any(r.ready() and not r.successful() for r in pending):
                        break  # bir dilim hata verdi: kalanları başlatma, hata aşağıda yükselir
                    launch()
                    now = time.monotonic()
                    if progress and now - last >= 1:
                        last = now
                        progress(sum(done_by_slice), es_count)  # TaskAborted burada yükselebilir
                for r in pending:
                    if r.ready() and not r.successful():
                        r.get()  # hatalı dilimin hatası (diğerlerini beklemeden)
                results = [r.get() for r in pending]  # bir dilimde hata varsa burada yükselir
                pool.close()
                return results
            except BaseException:
                pool.terminate()
                raise
            finally:
                pool.join()
    finally:
        close_pit(es, pit_id)


def export_day(tenant: TenantConfig, source: SourceConfig, day: dt.date, *,
               force: bool = False, zstd_level: int = 9,
               progress: Callable[[int, int], None] | None = None,
               slice_limit: Callable[[], int] | None = None) -> ExportResult:
    today = dt.datetime.now(dt.timezone.utc).date()
    if day >= today:
        raise ValueError(f"{day} henüz tamamlanmamış bir gün (UTC); yalnızca geçmiş günler arşivlenir")

    existing = catalog.get_job(tenant.id, source.name, day)
    if existing and existing.get("locked_until") and existing["locked_until"] > dt.datetime.now(dt.timezone.utc):
        return ExportResult(day=day, status=existing["status"], es_count=existing["es_count"] or 0,
                            rows=existing["rows_written"] or 0, bytes=existing["bytes_written"] or 0,
                            skipped=True, error=f"gün kilitli (WORM, {existing['locked_until']:%Y-%m-%d} tarihine kadar)")
    if existing and existing["status"] in ("verified", "empty") and not force:
        return ExportResult(day=day, status=existing["status"], es_count=existing["es_count"] or 0,
                            rows=existing["rows_written"] or 0, bytes=existing["bytes_written"] or 0,
                            skipped=True)

    mapping = resolve_mapping(source.profile, source.fields)
    es = make_client(source)
    s3 = storage.open_fs(tenant.storage)
    storage.ensure_bucket(s3, tenant.storage, object_lock=tenant.retention.lock != "none")
    remote_dir = storage.day_dir(tenant.storage, source.name, day)
    manifest_path = storage.manifest_path(tenant.storage, source.name, day)

    job_id = catalog.start_job(tenant.id, source.name, day)
    try:
        # Yeniden çalıştırmada eski/yarım dosyalar temizlenir; işlem idempotent'tir.
        # Sürümlü (Object Lock) bucket'ta eski sürümler de silinir, yoksa yer boşalmaz.
        storage.purge(tenant.storage, remote_dir + "/")

        es_count = count_day(es, source, day)
        es_bytes = estimate_es_bytes(es, source, day) if es_count else 0
        if es_count:
            from .restore import save_day_index_meta
            try:  # geri yazmada indeksi aynı eşlemeyle kurmak için (silmeden önce de denenir)
                save_day_index_meta(es, tenant, source, day)
            except Exception as exc:
                log.warning("indeks eşlemesi arşive yazılamadı: %s", exc)
        started = time.monotonic()
        parts = _read_day(tenant, source, day, es, zstd_level, es_count, progress, slice_limit) if es_count else []
        files = sorted((f for p in parts for f in p["files"]), key=lambda f: f["name"])
        slowdowns = sum(p["slowdowns"] for p in parts)
        rows = sum(f["rows"] for f in files)
        total_bytes = sum(f["bytes"] for f in files)

        manifest = {
            "es2arc_version": __version__,
            "schema_version": SCHEMA_VERSION,
            "tenant": tenant.id,
            "source": source.name,
            "day": day.isoformat(),
            "timezone": "UTC",
            "es": {"url": source.url, "indices": source.indices,
                   "timestamp_field": source.timestamp_field, "query": day_query(source, day),
                   "slices": [p["window"] for p in parts] if len(parts) > 1 else len(parts),
                   "slowdowns": slowdowns,
                   "final_batch_size": min((p["batch_size"] for p in parts), default=source.batch_size),
                   "final_throttle_ms": max((p["throttle_ms"] for p in parts), default=source.throttle_ms),
                   "page_byte_shrinks": sum(p.get("byte_shrinks", 0) for p in parts),
                   "largest_page_mb": max((p.get("largest_page", 0) for p in parts), default=0) >> 20,
                   "read_seconds": round(time.monotonic() - started, 1), "bytes_est": es_bytes},
            "mapping": {"profile": source.profile, "fields": mapping},
            "es_count": es_count,
            "generation": 0,
            "compression": {"codec": "zstd", "level": zstd_level},
            "sort_by": source.sort_by,
            "blobs": blob_section(source, export_noter(source),
                                  _merge_blob_stats([p["blob_stats"] for p in parts])),
            "rows": rows,
            "bytes": total_bytes,
            "files": [{k: f[k] for k in ("name", "rows", "bytes", "sha256", "min_ts", "max_ts")}
                      for f in files],
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        storage.write_json(s3, manifest_path, manifest)

        if rows != es_count:
            raise RuntimeError(f"kayıt sayısı uyuşmuyor: ES={es_count}, arşiv={rows}")

        catalog.finish_job(job_id, status="written", es_count=es_count, rows_written=rows,
                           bytes_written=total_bytes, manifest_path=manifest_path, files=files)
        catalog.set_job_es_bytes(job_id, es_bytes)

        problems = verify_day(tenant, source, day, s3=s3)
        if problems:
            raise RuntimeError("doğrulama başarısız: " + "; ".join(problems))
        status = "verified" if es_count else "empty"
        catalog.set_job_status(job_id, status)
        return ExportResult(day=day, status=status, es_count=es_count, rows=rows,
                            bytes=total_bytes, files=len(files), slowdowns=slowdowns)
    except Exception as exc:
        log.exception("export başarısız: %s/%s %s", tenant.id, source.name, day)
        catalog.set_job_status(job_id, "failed", error=str(exc))
        return ExportResult(day=day, status="failed", error=str(exc))
    finally:
        es.close()
