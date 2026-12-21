"""ES yük izleyici: zamanlayıcı her turda kaynak ES'lerin durumunu ölçer, zamanlanmış aktarımın
dilim sayısını buna göre seçer. ES zorlanıyorsa tek dilime çekilir, sakinleşince kademeli açılır.

Sinyaller:
- cluster durumu: red ya da ulaşılamıyorsa yeni aktarım başlatılmaz;
- parent circuit breaker atma sayısının artışı: son STRESS_MINUTES içinde attıysa yoğun;
- son 3 ölçümün heap ortalaması HEAP_HIGH ve üstüyse yoğun.

Sayaçlar ES'e gelen bütün istekleri kapsar: ES'i uygulamalar zorluyorsa arşivleme de geri
çekilir (bilerek; ES zorlanırken arşivleme beklemeli). Mesai saati sınırı (ScheduleConfig.peak_*)
ayrıca geçerlidir; iki sınırdan küçüğü uygulanır.
"""

from __future__ import annotations

import datetime as dt

SETTING = "es_load"
STRESS_MINUTES = 15      # son sigorta atmasından bu kadar sonra yoğunluk biter
CALM_MINUTES = 30        # sınır bu kadar sakin geçen süre sonunda iki katına çıkar
HEAP_HIGH = 85           # son 3 ölçümün heap ortalaması (%)
MAX_CAP = 16             # buna ulaşan sınır kalkar (kaynağın kendi dilim ayarı geçerli)
EVENT_HOURS = 24         # arayüz için tutulan sigorta atması geçmişi


def sample(source) -> dict:
    """ES'in anlık durumu: {status, heap (en yüksek düğüm %), trips (parent breaker toplamı)}."""
    from .es_source import make_client

    es = make_client(source).options(request_timeout=10)
    try:
        status = es.cluster.health()["status"]
        nodes = list(es.nodes.stats(metric="jvm,breaker")["nodes"].values())
        return {"status": status,
                "heap": max(n["jvm"]["mem"]["heap_used_percent"] for n in nodes),
                "trips": sum(n["breakers"]["parent"]["tripped"] for n in nodes)}
    finally:
        es.close()


def _ts(s: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(s) if s else None


def decide(prev: dict | None, s: dict, now: dt.datetime) -> dict:
    """Önceki durum + yeni ölçüm -> yeni durum. `cap`: en fazla dilim (None = sınır yok),
    `block`: yeni aktarım başlatılmasın."""
    prev = prev or {}
    at = now.isoformat()
    events = [e for e in prev.get("events", []) if now - _ts(e[0]) < dt.timedelta(hours=EVENT_HOURS)]
    base = {"at": at, "events": events, "trips": prev.get("trips"), "heaps": prev.get("heaps", []),
            "last_trip_at": prev.get("last_trip_at")}

    if s.get("status") not in ("green", "yellow"):
        # red / ulaşılamıyor: yeni iş yok; düzelince tek dilimden başlayıp kademeli açılır
        why = "ES ulaşılamıyor" if s.get("status") == "unreachable" else f"cluster {s.get('status')}"
        return {**base, "status": s.get("status"), "error": s.get("error"), "block": True, "cap": 1,
                "calm_since": None, "reason": why}

    trips = s["trips"]
    delta = trips - prev["trips"] if prev.get("trips") is not None and trips >= prev["trips"] else 0
    heaps = (prev.get("heaps", []) + [s["heap"]])[-3:]
    last_trip = now if delta > 0 else _ts(prev.get("last_trip_at"))
    if delta > 0:
        events.append([at, delta])
    heap_avg = sum(heaps) / len(heaps)
    state = {**base, "status": s["status"], "heap": s["heap"], "heaps": heaps, "trips": trips,
             "last_trip_at": last_trip.isoformat() if last_trip else None, "block": False, "error": None}

    if last_trip and now - last_trip < dt.timedelta(minutes=STRESS_MINUTES):
        return {**state, "cap": 1, "calm_since": None, "reason": "sigorta attı"}
    if len(heaps) == 3 and heap_avg >= HEAP_HIGH:
        return {**state, "cap": 1, "calm_since": None, "reason": f"heap %{heap_avg:.0f}"}

    cap = prev.get("cap")
    calm_since = _ts(prev.get("calm_since")) or now
    if cap is not None and now - calm_since >= dt.timedelta(minutes=CALM_MINUTES):
        cap = cap * 2 if cap * 2 < MAX_CAP else None
        calm_since = now
    return {**state, "cap": cap, "calm_since": calm_since.isoformat(),
            "reason": "sakin" if cap is None else "sakinleşiyor"}
