"""ES discovery for the new project wizard (read-only).

Groups the indices of an ES cluster into application families (dropping the trailing date / rollover
number from the name), checks whether each family fits es2arc's per-day archive and suggests source settings:

- Is there a time field, and is it set in every document (otherwise days cannot be split: not archivable / incomplete)
- Does the date in the index name match the dates of its records (spill: deletion is delayed)
- Does the index pattern also match indices of other families
- Field profile (serilog / ecs / generic) and field names of core columns such as IP, user, path
- Fields that may hold personal / secret data, ILM (does ES delete by itself), read settings by daily volume

Only cheap requests are used so as not to load the production ES (cat, mapping, min/max, _index terms).
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import re
from dataclasses import dataclass, field

from .i18n import _
from .profiles import PROFILES

# Trailing date in the name: 2024, 2024-01, 2024.01.15, 202401, 2024-01-3 (part within a month), -000001 (rollover)
_DATE_TAIL = re.compile(
    r"^(?P<prefix>.*?)(?P<sep>[-_.]+)"
    r"(?P<y>(?:19|20)\d{2})(?:(?P<s1>[-_.]?)(?P<m>0[1-9]|1[0-2])(?:(?P<s2>[-_.]?)(?P<d>0[1-9]|[12]\d|3[01]))?)?"
    r"(?P<rest>(?:[-_.]\d{1,6})*)$")
_ROLLOVER = re.compile(r"^(?P<prefix>.*?)(?P<sep>[-_.])(?P<n>\d{4,6})$")
_SKIP_NAME = re.compile(r"debug|test|tmp|temp|sandbox", re.I)
_SENSITIVE = re.compile(
    r"pass(word|wd)?|sifre|şifre|parola|authoriz|cookie|token|secret|api[_-]?key|session|"
    r"tckn|tc_?no|kimlik|identity|iban|card|kart|cvv|phone|telefon|gsm|e-?mail|adres|^address$|home_?address", re.I)
_TS_PREFERRED = ["@timestamp", "timestamp", "Timestamp", "time", "datetime", "date", "createdAt", "created_at",
                 "eventTime", "log_time"]

# Core column -> common field names outside the profiles (compared lowercased, with _ and - removed)
_CORE_HINTS: dict[str, list[str]] = {
    "src_ip": ["ipaddress", "ip", "clientip", "remoteip", "remoteipaddress", "cfconnectingip", "trueclientip",
               "xrealip", "sourceip", "srcip", "userip"],
    "user": ["username", "user", "userid", "kullaniciid", "kullaniciadi", "kullanici", "login", "account"],
    "action": ["method", "httpmethod", "action", "actionname", "operation"],
    "url": ["path", "requestpath", "url", "uri", "requesturi", "endpoint"],
    "status": ["responsestatus", "statuscode", "status", "httpstatus"],
    "trace_id": ["xrequestid", "requestid", "traceid", "correlationid", "xarrlogid"],
    "app": ["application", "applicationname", "appname", "service", "servicename"],
}


_TR = str.maketrans("ıİşŞğĞüÜöÖçÇ", "iIsSgGuUoOcC")


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


@dataclass
class Family:
    prefix: str
    pattern: str
    granularity: str                    # daily | monthly | monthly-split | yearly | rollover | none
    indices: list[dict] = field(default_factory=list)

    @property
    def docs(self) -> int:
        return sum(i["docs"] for i in self.indices)

    @property
    def pri_bytes(self) -> int:
        return sum(i["pri_bytes"] for i in self.indices)


def parse_index_name(name: str) -> tuple[str, str, str, tuple[dt.date, dt.date] | None]:
    """(family prefix, pattern, granularity, period named by the index [start, end)). Period is None without a date."""
    m = _DATE_TAIL.match(name)
    if m and m.group("prefix"):
        y, mo, d = int(m.group("y")), m.group("m"), m.group("d")
        rest = m.group("rest") or ""
        prefix, sep = m.group("prefix"), m.group("sep")
        pattern = f"{prefix}{sep}{m.group('y')[:2]}*"
        if d:
            start = dt.date(y, int(mo), int(d))
            return prefix, pattern, "daily", (start, start + dt.timedelta(days=1))
        if mo:
            start = dt.date(y, int(mo), 1)
            end = dt.date(y + (int(mo) == 12), int(mo) % 12 + 1, 1)
            return prefix, pattern, ("monthly-split" if rest else "monthly"), (start, end)
        return prefix, pattern, "yearly", (dt.date(y, 1, 1), dt.date(y + 1, 1, 1))
    r = _ROLLOVER.match(name)
    if r and r.group("prefix"):
        return r.group("prefix"), f"{r.group('prefix')}{r.group('sep')}0*", "rollover", None
    return name, name, "none", None


def group_families(indices: list[dict]) -> list[Family]:
    """Groups indices into families. `indices`: [{index, docs, pri_bytes, ...}] (excluding system indices)."""
    fams: dict[tuple[str, str], Family] = {}
    for idx in indices:
        prefix, pattern, gran, period = parse_index_name(idx["index"])
        key = (prefix, pattern)
        fam = fams.get(key)
        if fam is None:
            fam = fams[key] = Family(prefix=prefix, pattern=pattern, granularity=gran)
        elif fam.granularity != gran:
            fam.granularity = "mixed"
        fam.indices.append({**idx, "period": period})
    out = list(fams.values())
    for f in out:
        f.indices.sort(key=lambda i: i["index"])
    return sorted(out, key=lambda f: -f.pri_bytes)


def pattern_overlaps(families: list[Family]) -> dict[str, list[str]]:
    """Pattern -> indices the pattern matches that belong to another family."""
    out: dict[str, list[str]] = {}
    for f in families:
        own = {i["index"] for i in f.indices}
        others = [i["index"] for g in families if g is not f for i in g.indices
                  if fnmatch.fnmatchcase(i["index"], f.pattern) and i["index"] not in own]
        if others:
            out[f.pattern] = sorted(others)
    return out


def suggest_names(prefixes: list[str]) -> list[str]:
    """Source name suggestions: lowercase, - instead of _ and ., the common first part (e.g. 'acme-') dropped."""
    def clean(p: str) -> str:
        p = p.translate(_TR).lower()
        return re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9-]", "-", p)).strip("-")
    cleaned = [clean(p) for p in prefixes]
    # The first part shared by most families (e.g. 'acme-') is the project name; not repeated in source names
    from collections import Counter
    firsts = Counter(c.split("-", 1)[0] for c in cleaned if "-" in c)
    if len(cleaned) > 1 and firsts:
        common, n = firsts.most_common(1)[0]
        if n > len(cleaned) / 2:
            cleaned = [c.split("-", 1)[1] if c.startswith(common + "-") and len(c.split("-", 1)[1]) >= 3 else c
                       for c in cleaned]
    names, seen = [], set()
    for c in cleaned:
        base = (c or "kaynak")[:60].strip("-") or "kaynak"
        if len(base) < 2:
            base = f"{base}-src"
        name, n = base, 2
        while name in seen:
            name, n = f"{base}-{n}", n + 1
        seen.add(name)
        names.append(name)
    return names


def flatten_mapping(mapping: dict) -> dict[str, str]:
    """{field_path: type}; excluding multi-fields (text.keyword)."""
    out: dict[str, str] = {}

    def walk(prefix: str, props: dict) -> None:
        for k, v in props.items():
            if "properties" in v:
                walk(f"{prefix}{k}.", v["properties"])
            else:
                out[f"{prefix}{k}"] = v.get("type", "object")
    walk("", mapping.get("properties", {}))
    return out


def detect_profile(fields: dict[str, str]) -> str:
    names = set(fields)
    if "messageTemplate" in names or any(n.startswith("fields.") for n in names):
        return "serilog"
    if any(n in names for n in ("ecs.version", "log.level", "event.dataset", "source.ip", "user.name")):
        return "ecs"
    return "generic"


def suggest_fields(fields: dict[str, str], profile: str) -> dict[str, list[str]]:
    """Core column fields the profile will not find (only those actually in the mapping)."""
    defaults = PROFILES.get(profile, {})
    out: dict[str, list[str]] = {}
    for col, hints in _CORE_HINTS.items():
        if any(p in fields for p in defaults.get(col, [])):
            continue  # the profile already finds it
        found = []
        for hint in hints:
            for path, typ in fields.items():
                # only top-level or one-level-down fields (fields.IP_ADDRESS, source.ip); deeper fields
                # with the same name (e.g. Path inside a response body) would be misleading
                if typ in ("object", "nested", "binary") or path in found or path.count(".") > 1:
                    continue
                if _norm(path.rsplit(".", 1)[-1]) == hint:
                    found.append(path)
        if found:
            out[col] = found[:4]
    return out


def sensitive_fields(fields: dict[str, str]) -> list[str]:
    return sorted(p for p in fields if _SENSITIVE.search(p.rsplit(".", 1)[-1]))


def pick_timestamp(fields: dict[str, str]) -> tuple[str | None, list[str]]:
    dates = [p for p, t in fields.items() if t in ("date", "date_nanos")]
    for p in _TS_PREFERRED:
        if p in dates:
            return p, dates
    return (dates[0] if dates else None), dates


def read_settings(pri_bytes: int, docs: int, days: int) -> dict:
    """Suggested read settings based on daily volume."""
    per_day = pri_bytes / max(days, 1)
    avg_doc = pri_bytes / max(docs, 1)
    gb = per_day / 1e9
    slices = 1 if gb < 0.2 else 2 if gb < 2 else 4 if gb < 20 else 6
    batch = 500 if avg_doc > 5_000 else 2000 if avg_doc > 1_000 else 5000
    return {"parallel_slices": slices, "batch_size": batch, "max_file_mb": 256,
            "bytes_per_day": int(per_day), "avg_doc_bytes": int(avg_doc)}


def pick_test_day(histogram: list[tuple[dt.date, int]], today: dt.date) -> dt.date | None:
    """Test day: the newest day older than yesterday with at least half the records of the busiest recent day."""
    days = [(d, n) for d, n in histogram if d < today - dt.timedelta(days=1) and n > 0]
    if not days:
        return None
    recent = days[-7:]
    peak = max(n for _, n in recent)
    for d, n in reversed(recent):
        if n >= peak / 2:
            return d
    return recent[-1][0]


def spill_check(per_index: dict[str, tuple[dt.datetime | None, dt.datetime | None]],
                indices: list[dict]) -> list[dict]:
    """Indices whose records spill outside the period in their name (by more than 1 day)."""
    out = []
    for i in indices:
        period = i.get("period")
        mn, mx = per_index.get(i["index"], (None, None))
        if not period or mn is None or mx is None:
            continue
        start, end = period
        # Index names are often in local time (UTC+3): a 1-2 day spill at the boundary is normal
        before = (start - mn.date()).days
        after = (mx.date() - end).days + 1
        if before > 2 or after > 2:
            out.append({"index": i["index"], "first": mn.date().isoformat(), "last": mx.date().isoformat(),
                        "named": f"{start.isoformat()}..{(end - dt.timedelta(days=1)).isoformat()}"})
    return out


# --- Part that talks to ES --------------------------------------------------------

def _ts(v) -> dt.datetime | None:
    if v is None:
        return None
    return dt.datetime.fromtimestamp(v / 1000, dt.timezone.utc)


def discover(es, *, today: dt.date | None = None, max_families: int = 40) -> dict:
    today = today or dt.datetime.now(dt.timezone.utc).date()
    info = es.info()
    version = info["version"]["number"]
    cluster: dict = {"name": info.get("cluster_name"), "version": version, "warnings": []}
    try:
        h = es.cluster.health()
        cluster.update(health=h["status"], nodes=h["number_of_nodes"], unassigned=h["unassigned_shards"])
        if h["unassigned_shards"] and h["number_of_nodes"] == 1:
            cluster["warnings"].append(
                _("{n} replica shards cannot be assigned (single node). This does not affect the archive; setting replicas to 0 turns the status green.",
                  n=h['unassigned_shards']))
    except Exception:
        pass
    try:
        alloc = [a for a in es.cat.allocation(format="json", bytes="b") if a.get("disk.total")]
        if alloc:
            used = sum(int(a["disk.used"]) for a in alloc)
            total = sum(int(a["disk.total"]) for a in alloc)
            cluster.update(disk_used=used, disk_total=total)
            if total and used / total > 0.8:
                cluster["warnings"].append(_("ES disk is {pct}% full.", pct=round(100 * used / total)))
    except Exception:
        pass
    if int(version.split(".")[0]) < 7 or version.startswith("7.") and int(version.split(".")[1]) < 10:
        cluster["warnings"].append(_("ES is older than 7.10: point-in-time is not supported, export will not work."))

    rows = es.cat.indices(format="json", bytes="b", expand_wildcards="open",
                          h="index,docs.count,pri.store.size,store.size,creation.date,health,rep")
    indices = [{"index": r["index"], "docs": int(r.get("docs.count") or 0), "pri_bytes": int(r.get("pri.store.size") or 0),
                "created": int(r.get("creation.date") or 0)}
               for r in rows if not r["index"].startswith(".")]
    families = group_families(indices)
    # Data streams: backing indices are named .ds-*, the stream name is used as the pattern
    try:
        backing = {r["index"]: r for r in rows if r["index"].startswith(".ds-")}
        for ds in es.indices.get_data_stream(name="*").get("data_streams", []):
            if ds["name"].startswith("."):
                continue
            members = [{"index": b["index_name"], "docs": int(backing[b["index_name"]].get("docs.count") or 0),
                        "pri_bytes": int(backing[b["index_name"]].get("pri.store.size") or 0),
                        "created": int(backing[b["index_name"]].get("creation.date") or 0), "period": None}
                       for b in ds.get("indices", []) if b["index_name"] in backing]
            if members:
                families.append(Family(prefix=ds["name"], pattern=ds["name"], granularity="datastream", indices=members))
        families.sort(key=lambda f: -f.pri_bytes)
    except Exception:
        pass
    overlaps = pattern_overlaps(families)
    names = suggest_names([f.prefix for f in families])

    # ILM: which index is in which policy, after how many days the policy deletes
    ilm: dict[str, str] = {}
    delete_after: dict[str, int] = {}
    try:
        exp = es.ilm.explain_lifecycle(index="*", only_managed=True, filter_path="indices.*.policy")
        ilm = {k: v.get("policy") for k, v in (exp.get("indices") or {}).items() if v.get("policy")}
        for name, p in es.ilm.get_lifecycle().items():
            age = ((p.get("policy", {}).get("phases", {}).get("delete") or {}).get("min_age"))
            if age and re.fullmatch(r"\d+d", age):
                delete_after[name] = int(age[:-1])
    except Exception:
        pass

    out = []
    for fam, name in list(zip(families, names))[:max_families]:
        out.append(_family(es, fam, name, overlaps.get(fam.pattern, []), ilm, delete_after, today))
    skipped = len(families) - len(out)
    if skipped > 0:
        cluster["warnings"].append(_("{skipped} more small families; only the largest {max_families} were examined.",
                                      skipped=skipped, max_families=max_families))
    return {"cluster": cluster, "families": out}


def _family(es, fam: Family, name: str, overlap: list[str], ilm: dict, delete_after: dict, today: dt.date) -> dict:
    warnings: list[str] = []
    blocked: list[str] = []
    latest = max(fam.indices, key=lambda i: (i["created"], i["index"]))["index"]
    res = {
        "prefix": fam.prefix, "pattern": fam.pattern, "granularity": fam.granularity, "name": name,
        "index_count": len(fam.indices), "docs": fam.docs, "pri_bytes": fam.pri_bytes,
        "indices": [i["index"] for i in fam.indices][:200],
    }
    if overlap:
        warnings.append(_("The pattern also matches {n} indices of other families (e.g. {example}); narrow the pattern.",
                           n=len(overlap), example=overlap[0]))
    try:
        mapping = es.indices.get_mapping(index=latest)
        fields = flatten_mapping(next(iter(mapping.values()))["mappings"])
    except Exception as exc:
        fields = {}
        warnings.append(_("Could not read the field mapping: {error}", error=exc))
    ts, date_fields = pick_timestamp(fields)
    profile = detect_profile(fields)
    res.update(timestamp_field=ts, date_fields=date_fields[:20], profile=profile, field_count=len(fields),
               fields=suggest_fields(fields, profile), sensitive=sensitive_fields(fields)[:30])
    if len(fields) > 1000:
        warnings.append(_("There are {n} distinct fields (field explosion); stored as raw JSON in the archive, search filters only on core columns.",
                           n=len(fields)))
    if res["sensitive"]:
        warnings.append(_("There are {n} fields that may hold personal / secret data (e.g. {examples}); they are stored as is in the archive.",
                           n=len(res['sensitive']), examples=', '.join(res['sensitive'][:3])))

    first = last = None
    test_day = None
    spill: list[dict] = []
    missing = None
    if fam.docs == 0:
        blocked.append(_("The indices have no documents."))
    elif not ts:
        blocked.append(_("No date-type field: records cannot be split into days, so they cannot be archived per day."))
    else:
        try:
            r = es.search(index=fam.pattern, size=0, request_timeout=60, expand_wildcards="open",
                          aggs={"mn": {"min": {"field": ts}}, "mx": {"max": {"field": ts}},
                                "idx": {"terms": {"field": "_index", "size": 1000},
                                        "aggs": {"mn": {"min": {"field": ts}}, "mx": {"max": {"field": ts}}}}})
            a = r["aggregations"]
            first, last = _ts(a["mn"]["value"]), _ts(a["mx"]["value"])
            per_index = {b["key"]: (_ts(b["mn"]["value"]), _ts(b["mx"]["value"])) for b in a["idx"]["buckets"]}
            spill = spill_check(per_index, fam.indices)
        except Exception as exc:
            warnings.append(_("Could not read the date range: {error}", error=str(exc)[:200]))
        try:
            missing = es.count(index=fam.pattern, request_timeout=60, expand_wildcards="open",
                               query={"bool": {"must_not": {"exists": {"field": ts}}}})["count"]
        except Exception:
            warnings.append(_("Could not count documents with an empty time field."))
        if missing:
            pct = 100 * missing / max(fam.docs, 1)
            msg = _("{missing:,} documents ({pct:.2f}%) have an empty {field}: they fall on no day and are not archived.",
                    missing=missing, pct=pct, field=ts)
            (blocked if pct > 5 else warnings).append(msg)
        if last:
            try:
                start = (last - dt.timedelta(days=15)).date()
                r = es.search(index=fam.pattern, size=0, request_timeout=60, expand_wildcards="open",
                              query={"range": {ts: {"gte": start.isoformat()}}},
                              aggs={"d": {"date_histogram": {"field": ts, "calendar_interval": "day",
                                                             "time_zone": "UTC", "min_doc_count": 0}}})
                hist = [(dt.date.fromisoformat(b["key_as_string"][:10]), b["doc_count"])
                        for b in r["aggregations"]["d"]["buckets"]]
                test_day = pick_test_day(hist, today)
            except Exception:
                pass
        if spill:
            warnings.append(_(
                "Records in {n} indices spill outside the period in their name (e.g. {index}: {first} → {last}). "
                "The per-day archive splits this correctly, but an index can be deleted from ES only once its "
                "spilled days are archived too.",
                n=len(spill), index=spill[0]['index'], first=spill[0]['first'], last=spill[0]['last']))
        if (first and first.year < 2000) or (last and last.date() > today + dt.timedelta(days=2)):
            warnings.append(_("Dates have inconsistent extreme values ({first} → {last}); "
                              "records with wrong clocks may fall on unrelated days.",
                              first=first and first.date(), last=last and last.date()))
    if fam.granularity == "none":
        warnings.append(_("No date in the index name: a single index. It is archived per day, but it can be deleted "
                          "from ES only after all its days are archived and no new records arrive."))
    if fam.granularity == "mixed":
        warnings.append(_("The family has indices with different granularity (e.g. monthly and daily)."))

    days = (last.date() - first.date()).days + 1 if first and last else max(len(fam.indices), 1)
    policies = {ilm[i["index"]] for i in fam.indices if i["index"] in ilm}
    es_delete_days = min((delete_after[p] for p in policies if p in delete_after), default=None)
    active = bool(last and last.date() >= today - dt.timedelta(days=2))
    selected = not blocked and fam.docs >= 1000 and not _SKIP_NAME.search(fam.prefix)
    res.update(
        first_day=first.date().isoformat() if first else None, last_day=last.date().isoformat() if last else None,
        days=days, active=active, missing_ts=missing, spill=spill[:10], spill_count=len(spill),
        test_day=test_day.isoformat() if test_day else None,
        ilm_policies=sorted(policies), es_delete_days=es_delete_days,
        settings=read_settings(fam.pri_bytes, fam.docs, days),
        archive_estimate=int(fam.pri_bytes / 7),
        warnings=warnings, blocked=blocked,
        status="blocked" if blocked else "warn" if warnings else "ok",
        selected=selected,
    )
    return res
