"""Süreçlerin kaynak kullanımı: bellek sızıntısı gibi yavaş sorunları görmek için uzun dönem örnekler.

Her es2arc konteyneri (web, zamanlayıcı, worker'lar) kendi cgroup'unu 5 dakikada bir okur ve
kataloğa yazar. cgroup konteynerin tamamını kapsar: aktarım/sıkıştırma için açılan alt süreçler de dahildir.
Bellek eğilimi "anon" bellekten (süreçlerin kendi belleği; disk önbelleği hariç) hesaplanır.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from pathlib import Path

from . import catalog

log = logging.getLogger(__name__)

CGROUP = Path("/sys/fs/cgroup")
SAMPLE_SECONDS = 300
KEEP_DAYS = 90

ROLES = ("web", "scheduler", "worker:export", "worker:recompact")


def read_cgroup() -> tuple[int, int | None, int] | None:
    """(bellek, anon bellek, toplam CPU mikrosaniye) ya da cgroup v2 yoksa None (ör. Windows'ta geliştirme)."""
    try:
        mem = int((CGROUP / "memory.current").read_text())
        stat = dict(line.split() for line in (CGROUP / "memory.stat").read_text().splitlines())
        cpu = dict(line.split() for line in (CGROUP / "cpu.stat").read_text().splitlines())
        return mem, int(stat["anon"]) if "anon" in stat else None, int(cpu["usage_usec"])
    except (OSError, ValueError, KeyError):
        return None


def start_sampler(role: str) -> None:
    """Arka planda örneklemeye başlar; cgroup okunamıyorsa hiçbir şey yapmaz."""
    if read_cgroup() is None:
        log.info("kaynak örnekleme kapalı (cgroup v2 yok)")
        return
    threading.Thread(target=_loop, args=(role,), daemon=True, name="resource-sampler").start()


def _loop(role: str) -> None:
    host = socket.gethostname()
    prev = None
    n = 0
    time.sleep(10)
    while True:
        sample = read_cgroup()
        now = time.monotonic()
        if sample:
            mem, anon, usec = sample
            if prev:
                # Bir çekirdeğin yüzdesi (8 çekirdek tam dolu = %800)
                cpu = (usec - prev[1]) / ((now - prev[0]) * 1e6) * 100
                try:
                    with catalog.connect() as conn:
                        conn.execute("INSERT INTO resource_samples (role, host, mem_bytes, anon_bytes, cpu_pct) "
                                     "VALUES (%s, %s, %s, %s, %s)", (role, host, mem, anon, round(cpu, 2)))
                        if n % 288 == 0:  # günde bir eski örnekleri temizle
                            conn.execute("DELETE FROM resource_samples WHERE at < now() - make_interval(days => %s)",
                                         (KEEP_DAYS,))
                    n += 1
                except Exception as exc:  # veritabanı geçici olarak yoksa örnek atlanır
                    log.warning("kaynak örneği yazılamadı: %s", str(exc).splitlines()[0])
            prev = (now, usec)
        time.sleep(SAMPLE_SECONDS if prev else 10)


def series(days: int) -> dict:
    """Saatlik ortalamalar ve her rolün şu anki konteyneri için bellek eğilimi (MB/gün)."""
    with catalog.connect() as conn:
        points = conn.execute(
            """
            SELECT date_trunc('hour', at) AS at, role,
                   avg(coalesce(anon_bytes, mem_bytes))::bigint AS anon, max(mem_bytes) AS mem_max,
                   round(avg(cpu_pct)::numeric, 1)::float AS cpu, round(max(cpu_pct)::numeric, 1)::float AS cpu_max
              FROM resource_samples WHERE at >= now() - make_interval(days => %s)
             GROUP BY 1, 2 ORDER BY 1, 2
            """,
            (days,),
        ).fetchall()
        # Konteyner yeniden oluşunca bellek sıfırlanır; eğilim yalnız son konteynerin örneklerinden hesaplanır
        trends = conn.execute(
            """
            WITH cur AS (SELECT DISTINCT ON (role) role, host FROM resource_samples ORDER BY role, at DESC)
            SELECT s.role, count(*) AS samples, min(s.at) AS since,
                   regr_slope(coalesce(s.anon_bytes, s.mem_bytes), extract(epoch FROM s.at)) * 86400 AS bytes_per_day,
                   (array_agg(coalesce(s.anon_bytes, s.mem_bytes) ORDER BY s.at DESC))[1] AS last_bytes
              FROM resource_samples s JOIN cur ON cur.role = s.role AND cur.host = s.host
             GROUP BY s.role
            """
        ).fetchall()
    return {"points": points, "trends": trends, "sample_seconds": SAMPLE_SECONDS}
