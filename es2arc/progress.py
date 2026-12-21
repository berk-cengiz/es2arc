"""Overview: archiving progress per project / ES server and end-of-retention size projection.

Since only one export runs against an ES (url) at a time, the remaining time is computed per server:
    remaining records ÷ (records exported per day over the last RATE_DAYS days − new records arriving in ES per day)
Records are used instead of day counts; sources differ a lot in day size.
In a project connected to several ES servers (e.g. a project using two separate ES clusters) each server is its own row.
"""

from __future__ import annotations

import datetime as dt
import math
from collections import defaultdict
from urllib.parse import urlparse

RATE_DAYS = 7     # number of recent days over which export rate is measured
INFLOW_DAYS = 7   # number of days over which daily new records in ES are averaged (days before yesterday)


def server_label(url: str) -> str:
    return urlparse(url).hostname or url


def _group_key(tenant, source_name: str) -> tuple[str, str] | None:
    try:
        return tenant.id, tenant.source(source_name).url
    except KeyError:
        return None


def _group_meta(tenant, url: str) -> dict:
    urls = {s.url for s in tenant.sources}
    return {"tenant_id": tenant.id, "tenant_name": tenant.name, "url": url,
            "server": server_label(url) if len(urls) > 1 else None}


def progress_groups(today: dt.date, tenants: dict, counts: dict, done: dict, archived: dict,
                    recent_rows: dict, loads: dict, peak_caps: dict) -> list[dict]:
    """counts: {(tenant, source): {day: ES record count}}, done: {(tenant, source): {day}},
    archived: {(tenant, source): archived records}, recent_rows: {(tenant, source): records exported
    over the last RATE_DAYS days}, loads: es_load state (url -> state), peak_caps: {url: business-hours cap}."""
    yesterday = today - dt.timedelta(days=1)
    inflow_days = {yesterday - dt.timedelta(days=i) for i in range(1, INFLOW_DAYS + 1)}
    groups: dict[tuple[str, str], dict] = {}
    keys = set(counts) | set(archived)
    for tid, sname in keys:
        tenant = tenants.get(tid)
        gk = _group_key(tenant, sname) if tenant else None
        if gk is None:
            continue
        c = counts.get((tid, sname), {})
        dn = done.get((tid, sname), set())
        missing = sorted(d for d, n in c.items() if n and d < yesterday and d not in dn)
        rem_rows = sum(c[d] for d in missing)
        g = groups.setdefault(gk, {**_group_meta(tenant, gk[1]), "sources": []})
        g["sources"].append({
            "source_name": sname, "remaining_days": len(missing), "remaining_rows": rem_rows,
            "first_missing": missing[0].isoformat() if missing else None,
            "archived_rows": archived.get((tid, sname), 0),
            "rate_rows": recent_rows.get((tid, sname), 0) / RATE_DAYS,
            "inflow_rows": sum(c.get(d, 0) for d in inflow_days) / INFLOW_DAYS,
        })

    out = []
    for (tid, url), g in groups.items():
        src = g["sources"]
        src.sort(key=lambda s: (-s["remaining_rows"], s["source_name"]))
        rem = sum(s["remaining_rows"] for s in src)
        arch = sum(s["archived_rows"] for s in src)
        rate = sum(s["rate_rows"] for s in src)
        inflow = sum(s["inflow_rows"] for s in src)
        net = rate - inflow
        eta_days = 0 if rem == 0 else (math.ceil(rem / net) if net > 0 else None)
        top = src[0] if src and src[0]["remaining_rows"] else None
        load = loads.get(url) or {}
        out.append({
            **g,
            "remaining_rows": rem, "remaining_days": sum(s["remaining_days"] for s in src),
            "archived_rows": arch, "pct": arch / (arch + rem) if arch + rem else 1.0,
            "rate_rows": round(rate), "inflow_rows": round(inflow), "net_rows": round(net),
            "eta_days": eta_days,
            "eta": (today + dt.timedelta(days=eta_days)).isoformat() if eta_days is not None else None,
            "bottleneck": {"source_name": top["source_name"], "remaining_rows": top["remaining_rows"],
                           "share": top["remaining_rows"] / rem} if top else None,
            "load": {"reason": load.get("reason"), "status": load.get("status"), "cap": load.get("cap"),
                     "block": load.get("block"), "peak_cap": peak_caps.get(url)} if load or url in peak_caps else None,
        })
    out.sort(key=lambda g: (g["tenant_name"], g["server"] or ""))
    return out


def projection_groups(tenants: dict, groups: list[dict], current: dict) -> list[dict]:
    """End-of-retention size projection from progress_groups() output. current: {(tenant, source): (bytes, records)}.

    Using the archive size per record for each source (from the archive; else the server average):
    - caught up = current size + remaining records × record size (reached when the ES history is done)
    - end of retention = new records per day in ES × record size × 365 × retention years
      (old days whose retention expired will have dropped out of the archive by then)."""
    out = []
    for g in groups:
        tenant = tenants[g["tenant_id"]]
        years = tenant.retention.archive_years
        cur = {s["source_name"]: current.get((g["tenant_id"], s["source_name"]), (0, 0)) for s in g["sources"]}
        tb, tr = sum(b for b, _ in cur.values()), sum(r for _, r in cur.values())
        avg = tb / tr if tr else 0
        src = []
        for s in g["sources"]:
            b, r = cur[s["source_name"]]
            bpr = b / r if r else avg
            daily = s["inflow_rows"] * bpr
            src.append({"source_name": s["source_name"], "current_bytes": b, "bytes_per_row": bpr,
                        "backlog_bytes": int(s["remaining_rows"] * bpr), "daily_bytes": int(daily),
                        "caught_up_bytes": int(b + s["remaining_rows"] * bpr),
                        "projected_bytes": int(daily * 365 * years), "growing": daily > 0})
        src.sort(key=lambda s: -max(s["projected_bytes"], s["caught_up_bytes"]))
        daily = sum(s["daily_bytes"] for s in src)
        out.append({k: g[k] for k in ("tenant_id", "tenant_name", "url", "server")} | {
            "years": years, "sources": src,
            "current_bytes": tb, "caught_up_bytes": sum(s["caught_up_bytes"] for s in src),
            "projected_bytes": sum(s["projected_bytes"] for s in src),
            "daily_bytes": daily, "monthly_bytes": daily * 30})
    out.sort(key=lambda g: -max(g["projected_bytes"], g["caught_up_bytes"]))
    return out
