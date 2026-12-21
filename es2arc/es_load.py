"""ES load monitor: on every round the scheduler measures the state of the source ES clusters and
picks the slice count of scheduled exports accordingly. Under stress it drops to one slice; once
calm it opens up gradually.

Signals:
- cluster status: red or unreachable -> no new export starts;
- increase in parent circuit breaker trips: busy if it tripped within the last STRESS_MINUTES;
- busy if the average heap of the last 3 samples is HEAP_HIGH or above.

The counters cover all requests to ES: if applications are stressing ES, archiving backs off too
(on purpose; archiving should wait while ES is under stress). The business-hours limit
(ScheduleConfig.peak_*) applies as well; the smaller of the two limits wins.
"""

from __future__ import annotations

import datetime as dt

SETTING = "es_load"
STRESS_MINUTES = 15      # busy state ends this long after the last breaker trip
CALM_MINUTES = 30        # the limit doubles after this much calm time
HEAP_HIGH = 85           # average heap of the last 3 samples (%)
MAX_CAP = 16             # a limit reaching this is lifted (the source's own slice setting applies)
EVENT_HOURS = 24         # breaker trip history kept for the UI


def sample(source) -> dict:
    """Current ES state: {status, heap (highest node %), trips (parent breaker total)}."""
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
    """Previous state + new sample -> new state. `cap`: max slices (None = no limit),
    `block`: do not start new exports."""
    prev = prev or {}
    at = now.isoformat()
    events = [e for e in prev.get("events", []) if now - _ts(e[0]) < dt.timedelta(hours=EVENT_HOURS)]
    base = {"at": at, "events": events, "trips": prev.get("trips"), "heaps": prev.get("heaps", []),
            "last_trip_at": prev.get("last_trip_at")}

    if s.get("status") not in ("green", "yellow"):
        # red / unreachable: no new jobs; once recovered, start from one slice and open up gradually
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
