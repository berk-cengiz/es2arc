"""es2arc web API'si ve React arayüzünün sunulması.

Güvenlik:
- Oturum httpOnly + SameSite=Strict çerezde; veri değiştiren her istek ayrıca
  `X-Requested-With: es2arc` başlığı ister (başka siteden form ile istek atılamaz).
- Serbest SQL web'e açık değildir (DuckDB üzerinden sunucu dosyaları okunabilirdi);
  arama yalnızca yapılandırılmış filtrelerle yapılır ve her arama kişi adıyla kaydedilir.
- Arama/durum: viewer ve admin. İş başlatma, tenant/kullanıcı yönetimi, kayıtlar: yalnızca admin.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .. import __version__, accounts, catalog, storage, tasks
from ..config import TenantConfig
from .. import search as search_mod
from ..search import SearchBusy, SearchFilter, run_query, run_search

log = logging.getLogger(__name__)

COOKIE = "es2arc_session"
CSRF_HEADER = "x-requested-with"
STATIC_DIR = Path(__file__).parent / "static"
MAX_TEXT_DAYS = 31        # serbest metin her günü baştan sona okur (~1 dk/gün)
MAX_UNFILTERED_DAYS = 31  # filtresiz arama da tüm satırları tarar
MAX_LIMIT = 5000
MAX_EXPORT = 100_000
SEARCH_COLUMNS = ["ts", "date", "source", "app", "host", "level", "src_ip", "user", "action", "url",
                  "status", "trace_id", "message", "es_index", "es_id"]

# API şeması/belgeleri yayınlanmaz (uç nokta listesi dışarıya açılmasın)
app = FastAPI(title="es2arc", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)


@app.on_event("startup")
def _warm_overview() -> None:
    """Açılış sayfası verisini web başlarken arka planda hesapla; ilk ziyaret beklemesin."""
    from ..overview import _refresh_in_background
    _refresh_in_background()


# --- güvenlik ----------------------------------------------------------------

@app.middleware("http")
async def csrf_and_headers(request: Request, call_next):
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path.startswith("/api/"):
        if request.headers.get(CSRF_HEADER) != "es2arc":
            return Response('{"detail":"eksik istek başlığı"}', status_code=403,
                            media_type="application/json")
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("Content-Security-Policy", CSP)
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


# Arayüz yalnız kendi kaynaklarını kullanır; Mantine satır içi stil ürettiği için style-src 'unsafe-inline'.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "font-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")


class _LoginThrottle:
    """Aynı kullanıcı adına art arda hatalı girişte kısa süreli kilit."""

    def __init__(self, limit: int = 5, lock_seconds: int = 300):
        self.limit, self.lock_seconds = limit, lock_seconds
        self.state: dict[str, tuple[int, float]] = {}
        self.lock = threading.Lock()

    def blocked(self, username: str) -> bool:
        with self.lock:
            fails, until = self.state.get(username, (0, 0.0))
            return fails >= self.limit and time.monotonic() < until

    def fail(self, username: str) -> None:
        with self.lock:
            fails, _ = self.state.get(username, (0, 0.0))
            self.state[username] = (fails + 1, time.monotonic() + self.lock_seconds)

    def reset(self, username: str) -> None:
        with self.lock:
            self.state.pop(username, None)


throttle = _LoginThrottle()


def current_user(request: Request) -> dict:
    token = request.cookies.get(COOKIE)
    user = accounts.session_user(token) if token else None
    if not user:
        raise HTTPException(401, "oturum açın")
    return user


def require_admin(user: Annotated[dict, Depends(current_user)]) -> dict:
    if user["role"] != "admin":
        raise HTTPException(403, "bu işlem için yönetici yetkisi gerekir")
    return user


User = Annotated[dict, Depends(current_user)]
Admin = Annotated[dict, Depends(require_admin)]


def _tenant(tenant_id: str) -> TenantConfig:
    try:
        return catalog.get_tenant(tenant_id)
    except KeyError:
        raise HTTPException(404, f"tenant bulunamadı: {tenant_id}") from None


# --- oturum ------------------------------------------------------------------

class LoginBody(BaseModel):
    username: str
    password: str


@app.post("/api/auth/login")
def login(body: LoginBody, request: Request, response: Response) -> dict:
    username = body.username.strip().lower()
    if throttle.blocked(username):
        raise HTTPException(429, "çok fazla hatalı deneme, birkaç dakika sonra tekrar deneyin")
    user = accounts.authenticate(username, body.password)
    if not user:
        throttle.fail(username)
        catalog.log_activity(username or "?", "login_failed",
                             {"ip": request.client.host if request.client else None})
        raise HTTPException(401, "kullanıcı adı veya şifre hatalı")
    throttle.reset(username)
    token = accounts.create_session(user["username"])
    response.set_cookie(COOKIE, token, httponly=True, samesite="strict",
                        secure=os.environ.get("ES2ARC_COOKIE_SECURE", "0") == "1",
                        max_age=accounts.SESSION_HOURS * 3600, path="/")
    catalog.log_activity(user["username"], "login",
                         {"ip": request.client.host if request.client else None})
    return user


@app.post("/api/auth/logout")
def logout(request: Request, response: Response) -> dict:
    token = request.cookies.get(COOKIE)
    if token:
        accounts.delete_session(token)
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@app.get("/api/auth/me")
def me(user: User) -> dict:
    return user


class LayoutItem(BaseModel):
    id: str = Field(max_length=40)
    span: Literal[6, 12] = 12
    hidden: bool = False


class LayoutBody(BaseModel):
    items: list[LayoutItem] = Field(max_length=30)


@app.get("/api/me/layout/{page}")
def get_layout(page: Literal["overview"], user: User) -> dict:
    """Kullanıcının sayfa düzeni (Genel bakış kartlarının sırası, genişliği, görünürlüğü)."""
    with catalog.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=%s", (f"layout:{page}:{user['username']}",)).fetchone()
    return row["value"] if row else {"items": None}


@app.put("/api/me/layout/{page}")
def put_layout(page: Literal["overview"], body: LayoutBody, user: User) -> dict:
    from psycopg.types.json import Jsonb
    value = body.model_dump()
    with catalog.connect() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at, updated_by) VALUES (%s, %s, now(), %s)
            ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now(), updated_by=EXCLUDED.updated_by
            """,
            (f"layout:{page}:{user['username']}", Jsonb(value), user["username"]),
        )
    return value


@app.delete("/api/me/layout/{page}")
def reset_layout(page: Literal["overview"], user: User) -> dict:
    with catalog.connect() as conn:
        conn.execute("DELETE FROM settings WHERE key=%s", (f"layout:{page}:{user['username']}",))
    return {"items": None}


@app.get("/api/meta")
def meta() -> dict:
    return {"version": __version__, "timezone": os.environ.get("ES2ARC_TZ", "UTC"),
            "max_text_days": MAX_TEXT_DAYS, "max_unfiltered_days": MAX_UNFILTERED_DAYS,
            "max_limit": MAX_LIMIT, "max_export": MAX_EXPORT, "secrets": _secrets_available()}


def _secrets_available() -> bool:
    from ..secrets import available
    return available()


@app.get("/api/archive-range")
def archive_range(user: User, tenant: str, source: str | None = None) -> dict:
    """Aramada 'tüm arşiv' / 'son gün' seçimleri için arşivin ilk ve son günü."""
    return catalog.archive_bounds(tenant, source or None)


# --- tenant'lar --------------------------------------------------------------

@app.get("/api/tenants")
def tenants(user: User) -> list[dict]:
    """Seçim kutuları için özet (tüm kullanıcılar)."""
    out = []
    for t in catalog.list_tenants():
        cfg = catalog.get_tenant(t["id"])
        out.append({**t, "source_names": [s.name for s in cfg.sources]})
    return out


@app.get("/api/tenants/{tenant_id}")
def tenant_detail(tenant_id: str, user: Admin) -> dict:
    return _tenant(tenant_id).model_dump()


def _save_tenant(cfg: TenantConfig, user: dict, action: str) -> dict:
    catalog.upsert_tenant(cfg)
    catalog.log_activity(user["username"], action, {"tenant": cfg.id,
                                                    "sources": [s.name for s in cfg.sources]})
    return catalog.get_tenant(cfg.id).model_dump()


@app.post("/api/tenants")
def tenant_create(cfg: TenantConfig, user: Admin) -> dict:
    try:
        catalog.get_tenant(cfg.id)
    except KeyError:
        return _save_tenant(cfg, user, "tenant_create")
    raise HTTPException(409, f"tenant zaten var: {cfg.id}")


@app.put("/api/tenants/{tenant_id}")
def tenant_update(tenant_id: str, cfg: TenantConfig, user: Admin) -> dict:
    if cfg.id != tenant_id:
        raise HTTPException(400, "tenant id değiştirilemez")
    existing = _tenant(tenant_id)
    removed = {s.name for s in existing.sources} - {s.name for s in cfg.sources}
    if removed:
        raise HTTPException(400, "kaynak silinemez (iş geçmişi korunur): " + ", ".join(sorted(removed)))
    return _save_tenant(cfg, user, "tenant_update")


# --- yeni proje sihirbazı: ES keşfi ve kurulum ----------------------------------

class ConnBody(BaseModel):
    url: str = Field(min_length=4, max_length=500)
    verify_certs: bool = True
    auth_type: Literal["none", "basic", "api_key"] = "basic"
    username: str | None = Field(default=None, max_length=200)
    # Şifre / API anahtarı. Boşsa (mevcut projeye kaynak eklerken) projenin bu ES için kayıtlı şifresi kullanılır.
    secret: str | None = Field(default=None, max_length=1000)
    tenant: str | None = None


def _conn_auth(c: ConnBody) -> tuple[tuple[str | None, str | None] | None, str | None, "AuthConfig | None"]:
    """(basic, api_key, mevcut AuthConfig): ES'e bağlanmak için kimlik. Değer API yanıtına hiç girmez."""
    from ..config import AuthConfig
    if c.auth_type == "none":
        return None, None, AuthConfig()
    existing = None
    if not c.secret and not c.tenant:
        raise HTTPException(400, "şifre / API anahtarı gerekli")
    if not c.secret and c.tenant:
        t = _tenant(c.tenant)
        url = c.url.rstrip("/")
        existing = next((s.auth for s in t.sources if s.url.rstrip("/") == url and s.auth.type == c.auth_type), None)
        if existing is None:
            raise HTTPException(400, "bu ES için projede kayıtlı şifre yok; şifreyi girin")
    try:
        if c.auth_type == "basic":
            pw = c.secret or existing.password()
            return ((c.username or existing.username), pw), None, existing
        return None, (c.secret or existing.api_key()), existing
    except RuntimeError as exc:
        raise HTTPException(400, str(exc))


_discoveries: dict[str, dict] = {}
_discoveries_lock = threading.Lock()


@app.post("/api/discover")
def discover_start(body: ConnBody, user: Admin) -> dict:
    """ES keşfini arka planda başlatır (büyük kümelerde 1-2 dk sürebilir); sonucu GET ile alınır."""
    import secrets as pysecrets
    from ..discover import discover
    from ..es_source import connect_es
    basic, api_key, _ = _conn_auth(body)
    job = pysecrets.token_urlsafe(12)
    state = {"id": job, "status": "running", "started_at": dt.datetime.now(dt.timezone.utc), "user": user["username"],
             "url": body.url}
    with _discoveries_lock:
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
        for k in [k for k, v in _discoveries.items() if v["started_at"] < cutoff]:
            _discoveries.pop(k, None)
        _discoveries[job] = state

    def run() -> None:
        from elasticsearch import AuthenticationException, AuthorizationException
        from elasticsearch import ConnectionError as EsConnectionError
        es = connect_es(body.url, verify_certs=body.verify_certs, basic=basic, api_key=api_key,
                        request_timeout=90, max_retries=1)
        try:
            state["result"] = discover(es)
            state["status"] = "done"
        except AuthenticationException:
            state.update(status="failed", error="Kullanıcı adı ya da şifre hatalı (ES girişi reddetti).")
        except AuthorizationException as exc:
            state.update(status="failed", error=f"Kullanıcının yetkisi yetmiyor: {exc.message}")
        except EsConnectionError as exc:
            state.update(status="failed", error=f"ES'e ulaşılamadı: {str(exc)[:300]}")
        except Exception as exc:
            log.exception("keşif başarısız: %s", body.url)
            state.update(status="failed", error=str(exc)[:500])
        finally:
            state["finished_at"] = dt.datetime.now(dt.timezone.utc)
            es.close()

    catalog.log_activity(user["username"], "es_discover", {"url": body.url, "tenant": body.tenant})
    threading.Thread(target=run, daemon=True, name=f"discover-{job}").start()
    return {"id": job}


@app.get("/api/discover/{job}")
def discover_status(job: str, user: Admin) -> dict:
    state = _discoveries.get(job)
    if not state:
        raise HTTPException(404, "keşif bulunamadı (süresi dolmuş olabilir)")
    return {k: v for k, v in state.items() if k != "user"}


class WizardSource(BaseModel):
    name: str
    indices: str = Field(min_length=1, max_length=300)
    timestamp_field: str = "@timestamp"
    profile: Literal["ecs", "serilog", "generic"] = "generic"
    fields: dict[str, list[str]] = Field(default_factory=dict)
    parallel_slices: int = Field(default=1, ge=1, le=16)
    batch_size: int = Field(default=2000, ge=50, le=10000)
    max_file_mb: int = Field(default=256, ge=16, le=2048)
    test_day: dt.date | None = None


class WizardBody(BaseModel):
    connection: ConnBody
    tenant_id: str
    new_tenant: bool
    tenant_name: str | None = None
    notes: str = Field(default="", max_length=10_000)
    archive_years: int = Field(default=5, ge=1, le=50)
    lock: Literal["none", "governance", "compliance"] = "governance"
    es_deletes: bool = False
    es_days: int = Field(default=90, ge=1, le=3650)
    sources: list[WizardSource] = Field(min_length=1, max_length=50)
    run_tests: bool = True


@app.post("/api/wizard/apply")
def wizard_apply(body: WizardBody, user: Admin) -> dict:
    """Sihirbazın son adımı: şifreyi şifreli saklar, kaynakları (gece arşivleme kapalı) oluşturur ve
    istenirse her kaynak için bir deneme günü aktarımı (ardından sıkıştırma + kilit) başlatır."""
    from .. import secrets
    from ..config import AuthConfig, SourceConfig
    c = body.connection
    tid = body.tenant_id
    if body.new_tenant:
        try:
            catalog.get_tenant(tid)
            raise HTTPException(409, f"proje zaten var: {tid}")
        except KeyError:
            pass
        templates = catalog.list_tenants()
        if not templates:
            raise HTTPException(400, "ilk proje Projeler ekranından (depolama ayarlarıyla) oluşturulmalı")
        base = catalog.get_tenant(templates[0]["id"]).storage
        tenant_dict = {
            "id": tid, "name": body.tenant_name or tid, "notes": body.notes,
            "storage": {**base.model_dump(), "bucket": f"arc-{tid}", "prefix": ""},
            "retention": {"es_days": body.es_days, "es_deletes": body.es_deletes,
                          "archive_years": body.archive_years, "lock": body.lock},
            "sources": [],
        }
    else:
        tenant_dict = _tenant(tid).model_dump()
    existing_names = {s["name"] for s in tenant_dict["sources"]}
    names = [s.name for s in body.sources]
    dup = sorted({n for n in names if names.count(n) > 1} | (set(names) & existing_names))
    if dup:
        raise HTTPException(400, "kaynak adı zaten kullanılıyor: " + ", ".join(dup))
    today = dt.datetime.now(dt.timezone.utc).date()
    bad = [s.name for s in body.sources if s.test_day and s.test_day >= today]
    if bad:
        raise HTTPException(400, "deneme günü dünden eski olmalı (UTC): " + ", ".join(bad))

    # Kimlik: yeni girilen şifre katalogda şifreli saklanır; boşsa projedeki kayıtlı kimlik kullanılır
    basic, api_key, existing_auth = _conn_auth(c)
    _check_overlaps(c, basic, api_key, body.sources, tenant_dict["sources"])
    if c.auth_type == "none":
        auth = AuthConfig()
    elif c.secret:
        if not secrets.available():
            raise HTTPException(400, "sunucuda ES2ARC_SECRET_KEY tanımlı değil: şifre saklanamaz")
        ref = secrets.es_name(tid, c.url)
        secrets.put(ref, c.secret, user["username"])
        auth = (AuthConfig(type="basic", username=c.username, password_secret=ref) if c.auth_type == "basic"
                else AuthConfig(type="api_key", api_key_secret=ref))
    else:
        auth = existing_auth

    for s in body.sources:
        tenant_dict["sources"].append(SourceConfig.model_validate({
            "name": s.name, "url": c.url.rstrip("/"), "auth": auth.model_dump(), "indices": s.indices,
            "timestamp_field": s.timestamp_field, "profile": s.profile, "fields": s.fields,
            "verify_certs": c.verify_certs, "batch_size": s.batch_size, "max_file_mb": s.max_file_mb,
            "parallel_slices": s.parallel_slices,
            "blobs": {"mode": "note", "when": "recompact", "keep_kinds": []},
            # Deneme sonuçları görülene kadar gece arşivleme kapalı; açılınca ES'teki en eski günden başlar
            "schedule": {"enabled": False, "window_start": "01:00", "window_end": "06:00",
                         "timezone": "Europe/Istanbul", "weekend_start": "00:00", "weekend_end": "23:59",
                         "backfill_all": True, "weekly_deep_verify": True},
            "maintenance": {"auto_delete": False, "grace_days": 7},
        }).model_dump())
    try:
        cfg = TenantConfig.model_validate(tenant_dict)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    catalog.upsert_tenant(cfg)
    catalog.log_activity(user["username"], "wizard_apply", {"tenant": tid, "new": body.new_tenant,
                                                           "sources": names, "url": c.url})
    created = []
    if body.run_tests:
        for s in body.sources:
            if s.test_day:
                task_id = tasks.create_task("export", tid, s.name, s.test_day, s.test_day,
                                            {"then": ["recompact"]}, user["username"])
                created.append({"source": s.name, "day": s.test_day.isoformat(), "task_id": task_id})
    return {"tenant": tid, "tasks": created}


def _check_overlaps(c: ConnBody, basic, api_key, new: list[WizardSource], existing: list[dict]) -> None:
    """Yeni kaynakların desenleri, aynı ES'teki mevcut ya da birbirlerinin indekslerini kapsamamalı:
    aynı veri iki kaynakta iki kez arşivlenir (desen metni farklı olsa da, ör. `x-*` ile `x-20*`)."""
    from ..es_source import connect_es
    url = c.url.rstrip("/")
    same_es = [(s["name"], s["indices"]) for s in existing if s["url"].rstrip("/") == url]
    es = connect_es(url, verify_certs=c.verify_certs, basic=basic, api_key=api_key, request_timeout=60, max_retries=1)
    try:
        owners: dict[str, str] = {}
        for name, pattern in same_es:
            for r in es.cat.indices(index=pattern, h="index", format="json", expand_wildcards="open"):
                owners.setdefault(r["index"], name)
        problems = []
        for s in new:
            rows = es.cat.indices(index=s.indices, h="index", format="json", expand_wildcards="open")
            hit = sorted({owners[r["index"]] for r in rows if r["index"] in owners})
            if hit:
                problems.append(f"{s.name} ({s.indices}): indeksleri zaten {', '.join(hit)} kaynağında")
            for r in rows:
                owners.setdefault(r["index"], s.name)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"ES'te desenler denetlenemedi: {str(exc)[:300]}")
    finally:
        es.close()
    if problems:
        raise HTTPException(409, "Aynı veri iki kez arşivlenirdi: " + "; ".join(problems))


class EsSecretBody(BaseModel):
    url: str
    kind: Literal["password", "api_key"] = "password"
    value: str = Field(min_length=1, max_length=1000)


@app.post("/api/tenants/{tenant_id}/es-secret")
def tenant_es_secret(tenant_id: str, body: EsSecretBody, user: Admin) -> dict:
    """Projenin bir ES'inin şifresini (ya da API anahtarını) değiştirir; o ES'i kullanan bütün kaynaklar
    katalogdaki şifreli kayda bağlanır. Değer geri okunamaz."""
    from .. import secrets
    if not secrets.available():
        raise HTTPException(400, "sunucuda ES2ARC_SECRET_KEY tanımlı değil: şifre saklanamaz")
    cfg = _tenant(tenant_id)
    url = body.url.rstrip("/")
    want = "basic" if body.kind == "password" else "api_key"
    targets = [s for s in cfg.sources if s.url.rstrip("/") == url and s.auth.type == want]
    if not targets:
        raise HTTPException(400, "bu adresi ve kimlik türünü kullanan kaynak yok")
    ref = secrets.es_name(tenant_id, url)
    secrets.put(ref, body.value, user["username"])
    for s in targets:
        if want == "basic":
            s.auth.password_secret, s.auth.password_env = ref, None
        else:
            s.auth.api_key_secret, s.auth.api_key_env = ref, None
    return _save_tenant(cfg, user, "tenant_es_secret")


# --- durum -------------------------------------------------------------------

@app.get("/api/summary")
def summary(user: User) -> list[dict]:
    return catalog.archive_summary()


@app.get("/api/overview")
def overview(user: User) -> dict:
    """Açılış sayfası: özet, dikkat gerektirenler, çalışan işler, güncellik, grafik, depolama."""
    from ..overview import cached_build
    return cached_build()


@app.get("/api/resources")
def resources(user: User, days: int = Query(7, ge=1, le=90)) -> dict:
    """Konteynerlerin bellek / CPU geçmişi (saatlik) ve bellek eğilimi."""
    from ..resources import series
    return series(days)


@app.get("/api/es-load")
def es_load_status(user: User) -> list[dict]:
    """Zamanlayıcının ölçtüğü ES yükü ve uyguladığı dilim sınırı (ES başına)."""
    from ..es_load import SETTING
    from ..scheduler import _setting
    users: dict[str, set[str]] = {}
    for t in catalog.list_tenants():
        for s in catalog.get_tenant(t["id"]).sources:
            users.setdefault(s.url, set()).add(t["name"])
    out = []
    for url, st in sorted(_setting(SETTING).items()):
        out.append({"url": url, "tenants": sorted(users.get(url, ())), "status": st.get("status"),
                    "heap": st.get("heap"), "cap": st.get("cap"), "block": st.get("block", False),
                    "reason": st.get("reason"), "error": st.get("error"), "at": st.get("at"),
                    "last_trip_at": st.get("last_trip_at"),
                    "trips_24h": sum(n for _, n in st.get("events", []))})
    return out


class IntegrityBody(BaseModel):
    tenant: str
    source: str
    month: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    format: Literal["json", "csv"] = "json"


@app.post("/api/reports/integrity", response_model=None)
def integrity_report(body: IntegrityBody, user: User) -> dict | StreamingResponse:
    """Aylık bütünlük raporu (JSON ya da CSV). Rapor alınması etkinlik kaydına yazılır."""
    from ..report import COLUMNS, integrity
    t, src = _source_of(body.tenant, body.source)
    rep = integrity(t, src, body.month)
    catalog.log_activity(user["username"], "integrity_report",
                         {"tenant": t.id, "source": src.name, "month": body.month, "format": body.format})
    if body.format == "json":
        return rep
    buf = io.StringIO()
    buf.write("\ufeff")  # Excel'in UTF-8'i tanıması için
    w = csv.writer(buf)
    s = rep["summary"]
    w.writerow(["es2arc bütünlük raporu", f"{rep['tenant_name']} / {rep['source']}", rep["month"]])
    w.writerow(["oluşturma", rep["generated_at"], "WORM", rep["lock_policy"], "saklama (yıl)", rep["archive_years"]])
    w.writerow(["eksiksiz", "evet" if s["complete"] else "hayır", "verisi olan gün", s["days_with_data"],
                "doğrulanmış", s["verified"], "kilitli", s["locked"], "arşivlenmemiş", s["not_archived"],
                "hatalı", s["failed"], "sayı uyuşmazlığı", s["count_mismatch"], "SHA-256 tamam", s["deep_ok"]])
    w.writerow([])
    w.writerow(COLUMNS)
    for r in rep["rows"]:
        w.writerow(["" if r[c] is None else r[c] for c in COLUMNS])
    name = f"es2arc-butunluk-{t.id}-{src.name}-{body.month}.csv"
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


class CapacityBody(BaseModel):
    gb: float | None = Field(default=None, ge=0)


@app.put("/api/settings/storage-capacity")
def storage_capacity(body: CapacityBody, user: Admin) -> dict:
    from ..overview import invalidate, set_storage_capacity
    catalog.log_activity(user["username"], "storage_capacity", {"gb": body.gb})
    result = set_storage_capacity(body.gb, user["username"])
    invalidate()
    return result


# --- ES bakımı ----------------------------------------------------------------

def _source_of(tenant_id: str, source_name: str):
    t = _tenant(tenant_id)
    try:
        return t, t.source(source_name)
    except KeyError:
        raise HTTPException(404, f"kaynak bulunamadı: {source_name}") from None


@app.get("/api/maintenance")
def maintenance_report(user: Admin, tenant: str, source: str) -> dict:
    from .. import maintenance
    t, src = _source_of(tenant, source)
    indices = maintenance.report(t, src)
    try:
        disk, disk_error = maintenance.cluster_disk(src), None
    except Exception as exc:
        disk, disk_error = [], str(exc)[:200]
    return {
        "indices": indices,
        "deletable_bytes": sum(i["pri_bytes"] for i in indices if i["deletable"]),
        "deletable_count": sum(1 for i in indices if i["deletable"]),
        "disk": disk, "disk_error": disk_error, "disk_warn_percent": maintenance.DISK_WARN_PERCENT,
        "deletions": maintenance.deletions(tenant, 50),
        "settings": src.maintenance.model_dump(), "es_days": t.retention.es_days, "lock": t.retention.lock,
        "pattern": src.indices,
    }


class MaintSource(BaseModel):
    tenant: str
    source: str


@app.post("/api/maintenance/refresh")
def maintenance_refresh(body: MaintSource, user: Admin) -> dict:
    from .. import maintenance
    t, src = _source_of(body.tenant, body.source)
    try:
        n = maintenance.refresh(t, src)
    except Exception as exc:
        raise HTTPException(502, f"ES'ten okunamadı: {exc}") from None
    return {"recomputed": n}


class MaintDelete(MaintSource):
    index: str
    confirm: str


@app.post("/api/maintenance/delete")
def maintenance_delete(body: MaintDelete, user: Admin) -> dict:
    from .. import maintenance
    if body.confirm != body.index:
        raise HTTPException(400, "onay için indeks adını aynen yazın")
    t, src = _source_of(body.tenant, body.source)
    try:
        ev = maintenance.delete_index(t, src, body.index, user["username"])
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"ok": True, "freed_bytes": ev["pri_bytes"]}


class MaintReplicas(MaintSource):
    replicas: int = Field(default=0, ge=0, le=5)


@app.post("/api/maintenance/replicas")
def maintenance_replicas(body: MaintReplicas, user: Admin) -> dict:
    from .. import maintenance
    t, src = _source_of(body.tenant, body.source)
    return {"indices": maintenance.set_replicas(t, src, body.replicas, user["username"])}


@app.get("/api/alerts")
def alerts(user: User) -> list[dict]:
    """ES'ten silinmesine 7 günden az kalmış, arşivlenmemiş günler."""
    from ..scheduler import at_risk
    return at_risk()


@app.get("/api/calendar")
def calendar(user: User, tenant: str, date_from: dt.date, date_to: dt.date,
             source: str | None = None) -> list[dict]:
    # Günde bir satır, hafif sorgu; takvimin "Tümü" görünümü kaynağın ilk gününden bugüne ister.
    if (date_to - date_from).days > 3700:
        raise HTTPException(400, "en fazla ~10 yıllık aralık")
    return catalog.jobs_between(tenant, source, date_from, date_to)


@app.get("/api/es-days")
def es_days(user: User, tenant: str, source: str) -> dict[str, int]:
    """ES'te verisi olan günler ve kayıt sayıları (ES bakımı önbelleğinden; ES'e sorgu atılmaz).
    Takvim, arşivlenmemiş günleri "ES'te veri yok" günlerinden bununla ayırır."""
    with catalog.connect() as conn:
        rows = conn.execute("SELECT days FROM es_indices WHERE tenant_id=%s AND source_name=%s",
                            (tenant, source)).fetchall()
    out: dict[str, int] = {}
    for r in rows:
        for d, n in (r["days"] or {}).items():
            if n:
                out[d] = out.get(d, 0) + int(n)
    return out


@app.get("/api/jobs/{job_id}")
def job_detail(job_id: int, user: User) -> dict:
    job = catalog.get_job_by_id(job_id)
    if not job:
        raise HTTPException(404, "iş bulunamadı")
    files = catalog.job_files(job_id)
    manifest = None
    manifest_error = None
    if job["manifest_path"]:
        try:
            t = _tenant(job["tenant_id"])
            manifest = storage.read_json(storage.open_fs(t.storage), job["manifest_path"])
            manifest.pop("files", None)  # dosyalar zaten katalogda
        except Exception as exc:  # depolama erişilemezse sayfa yine açılsın
            manifest_error = str(exc)
    return {"job": job, "files": files, "manifest": manifest, "manifest_error": manifest_error}


# --- arama -------------------------------------------------------------------

class SearchBody(BaseModel):
    tenant: str
    source: str | None = None
    date_from: dt.date | None = None  # boş: arşivin ilk günü
    date_to: dt.date | None = None    # boş: arşivin son günü
    ip: str | None = None
    ip_prefix: str | None = None
    user: str | None = None
    action: str | None = None
    app: str | None = None
    level: str | None = None
    trace_id: str | None = None
    url_prefix: str | None = None
    status_min: int | None = None
    status_max: int | None = None
    text: str | None = Field(default=None, max_length=500)
    substring: bool = False  # metni kelime içinde de ara (indeks kullanılmaz)
    ts_from: dt.datetime | None = None
    ts_to: dt.datetime | None = None
    limit: int = Field(default=500, ge=1, le=MAX_LIMIT)
    # İstemcinin verdiği kimlik: ilerleme (/api/search/progress) ve iptal (/api/search/cancel) için
    search_id: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9-]+$")

    def to_filter(self, limit: int) -> SearchFilter:
        values = {k: (v.strip() or None) if isinstance(v, str) else v
                  for k, v in self.model_dump(exclude={"tenant", "source", "limit", "search_id"}).items()}
        if values["date_from"] is None or values["date_to"] is None:
            bounds = catalog.archive_bounds(self.tenant, self.source or None)
            if not bounds["first_day"]:
                raise HTTPException(404, "bu proje / kaynak için henüz arşivlenmiş gün yok")
            values["date_from"] = values["date_from"] or bounds["first_day"]
            values["date_to"] = values["date_to"] or bounds["last_day"]
        dfrom, dto = values["date_from"], values["date_to"]
        if dto < dfrom:
            raise HTTPException(400, "bitiş günü başlangıçtan önce olamaz")
        span = (dto - dfrom).days + 1
        if values["text"] and span > MAX_TEXT_DAYS and not self._indexed_enough(dfrom, dto, values["substring"]):
            raise HTTPException(400, f"serbest metin en fazla {MAX_TEXT_DAYS} günde aranabilir ({span} gün seçildi); "
                                     "önce IP / RequestId / URL gibi bir filtreyle daraltın ya da aralığı kısaltın")
        filters = {k: v for k, v in values.items() if k not in ("date_from", "date_to", "text", "substring")}
        if span > MAX_UNFILTERED_DAYS and not values["text"] and all(v is None for v in filters.values()):
            raise HTTPException(400, f"{MAX_UNFILTERED_DAYS} günden uzun aralıkta en az bir filtre girin "
                                     "(IP, RequestId, URL, seviye...)")
        return SearchFilter(**values, columns=SEARCH_COLUMNS, limit=limit)

    def _indexed_enough(self, dfrom: dt.date, dto: dt.date, substring: bool) -> bool:
        """Kelime araması uzun aralıkta da serbest: indekssiz (baştan sona okunacak) gün sınırı aşmıyorsa."""
        if substring:
            return False
        from .. import searchindex
        days = catalog.archived_days(self.tenant, self.source or None, dfrom, dto)
        return len(days) - len(searchindex.valid_indexes(self.tenant, days)) <= MAX_TEXT_DAYS


def _jsonable(v: Any) -> Any:
    if isinstance(v, (dt.datetime, dt.date)):
        return v.isoformat()
    return v


def _run(body: SearchBody, user: dict, limit: int):
    t = _tenant(body.tenant)
    if body.source:
        try:
            t.source(body.source)
        except KeyError:
            raise HTTPException(404, f"kaynak bulunamadı: {body.source}") from None
    flt = body.to_filter(limit)
    try:
        stats: dict = {}
        table, cancelled = run_search(t, flt, source_name=body.source, actor_name=user["username"],
                                      search_id=body.search_id, stats=stats)
        flt.stats = stats  # type: ignore[attr-defined]
        return flt, table, cancelled
    except SearchBusy as exc:
        raise HTTPException(429, str(exc)) from None
    except Exception as exc:
        log.exception("arama başarısız")
        raise HTTPException(500, f"arama başarısız: {exc}") from None


@app.post("/api/search")
def search(body: SearchBody, user: User) -> dict:
    start = time.monotonic()
    # Bir fazla satır isteyip sonucun kesilip kesilmediğini anlarız.
    flt, table, cancelled = _run(body, user, body.limit + 1)
    rows = table.to_pylist() if table is not None else []
    truncated = len(rows) > body.limit
    rows = rows[: body.limit]
    return {
        "date_from": flt.date_from.isoformat(), "date_to": flt.date_to.isoformat(),
        "columns": SEARCH_COLUMNS,
        "rows": [[_jsonable(r[c]) for c in SEARCH_COLUMNS] for r in rows],
        "truncated": truncated,
        "cancelled": cancelled,
        "scan": getattr(flt, "stats", None),
        "elapsed_ms": int((time.monotonic() - start) * 1000),
    }


@app.get("/api/search/progress")
def search_progress(search_id: str, user: User) -> dict:
    p = search_mod.progress(search_id)
    if not p or p.user != user["username"]:
        return {"running": False}
    return {"running": True, "days_done": p.days_done, "days_total": p.days_total, "rows": p.rows,
            "days_indexed": p.days_indexed, "days_skipped": p.days_skipped}


class CancelBody(BaseModel):
    search_id: str


@app.post("/api/search/cancel")
def search_cancel(body: CancelBody, user: User) -> dict:
    return {"cancelled": search_mod.cancel(body.search_id, user["username"], admin=user["role"] == "admin")}


@app.post("/api/search/export")
def search_export(body: SearchBody, user: User) -> StreamingResponse:
    flt, table, _cancelled = _run(body, user, MAX_EXPORT)
    rows = table.to_pylist() if table is not None else []
    catalog.log_activity(user["username"], "search_export",
                         {"tenant": body.tenant, "rows": len(rows)})

    def gen():
        buf = io.StringIO()
        w = csv.writer(buf)
        buf.write("﻿")  # Excel'in UTF-8'i tanıması için
        w.writerow(SEARCH_COLUMNS)
        for i, r in enumerate(rows):
            w.writerow([_jsonable(r[c]) for c in SEARCH_COLUMNS])
            if i % 1000 == 0:
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate()
        yield buf.getvalue()

    name = f"es2arc-{body.tenant}-{flt.date_from}-{flt.date_to}.csv"
    return StreamingResponse(gen(), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/record")
def record(user: User, tenant: str, source: str, date: dt.date, es_id: str,
           es_index: str | None = None) -> dict:
    """Tek kaydın tamamı (raw dahil). Bu erişim de arama kaydına yazılır."""
    t = _tenant(tenant)
    sql = "SELECT * EXCLUDE (source) FROM logs WHERE date = ? AND es_id = ?"
    params: list = [date, es_id]
    if es_index:
        sql += " AND es_index = ?"
        params.append(es_index)
    sql += " LIMIT 2"
    table = run_query(t, sql, params, source_name=source, actor_name=user["username"], days=[date])
    rows = table.to_pylist() if table is not None else []
    if not rows:
        raise HTTPException(404, "kayıt bulunamadı")
    row = {k: _jsonable(v) for k, v in rows[0].items()}
    raw = row.pop("raw", None)
    try:
        row["raw"] = json.loads(raw) if raw else None
    except ValueError:
        row["raw"] = raw
    return row


# --- işler -------------------------------------------------------------------

class TaskBody(BaseModel):
    kind: Literal["export", "recompact", "verify", "lock", "restore", "index"]
    tenant: str
    source: str
    date_from: dt.date
    date_to: dt.date
    force: bool = False
    deep: bool = False
    zstd_level: int | None = Field(default=None, ge=1, le=22)
    workers: int | None = Field(default=None, ge=1, le=16)  # None: kaynağın recompact_workers ayarı
    then_recompact: bool = True  # aktarımdan sonra yeniden sıkıştır (+ WORM açıksa kilitle)
    on_error: Literal["continue", "pause"] = "continue"  # hata: kaydet ve devam et | işi duraklat
    retries: int = Field(default=2, ge=0, le=5)          # her gün için otomatik yeniden deneme
    target: str | None = None  # geri yazma: None = kaynağın kendi ES'i, yoksa kaynağın restore_targets'ından biri
    index_prefix: str = Field(default="", max_length=60, pattern=r"^([a-z0-9][a-z0-9._-]*)?$")


@app.get("/api/tasks")
def task_list(user: User, limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0),
              group: Literal["all", "active", "failed", "done"] = "all") -> dict:
    """Sayfalı iş listesi; counts her süzgeçteki toplamı verir."""
    counts = tasks.count_tasks()
    return {"items": tasks.list_tasks(limit, offset, None if group == "all" else group),
            "total": counts[group], "counts": counts}


@app.get("/api/queue")
def queue_state(user: User) -> dict:
    """Tümünü duraklat durumu ve worker'ların canlılığı."""
    return {"global_pause": tasks.global_pause_state(), "workers": tasks.list_workers()}


class PauseBody(BaseModel):
    paused: bool


@app.post("/api/queue/pause")
def queue_pause(body: PauseBody, user: Admin) -> dict:
    state = tasks.set_global_pause(body.paused, user["username"])
    catalog.log_activity(user["username"], "queue_pause" if body.paused else "queue_resume", {})
    return state


@app.get("/api/tasks/{task_id}")
def task_detail(task_id: int, user: User) -> dict:
    task = tasks.get_task(task_id)
    if not task:
        raise HTTPException(404, "iş bulunamadı")
    return task


@app.post("/api/tasks")
def task_create(body: TaskBody, user: Admin) -> dict:
    if body.kind == "export" and body.date_to >= dt.datetime.now(dt.timezone.utc).date():
        raise HTTPException(400, "yalnızca tamamlanmış (dünden eski, UTC) günler aktarılabilir")
    options: dict[str, Any] = {"force": body.force}
    if body.kind == "verify":
        options = {"deep": body.deep}
    elif body.kind == "lock":
        options = {}
    elif body.kind == "index":
        options = {"force": body.force, "workers": body.workers}
    elif body.kind == "restore":
        try:
            src = catalog.get_tenant(body.tenant).source(body.source)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from None
        if body.target and body.target not in {t.name for t in src.restore_targets}:
            raise HTTPException(400, f"geri yazma hedefi yok: {body.target}")
        options = {"target": body.target or None, "index_prefix": body.index_prefix}
    elif body.kind == "recompact":
        options.update(zstd_level=body.zstd_level, workers=body.workers)  # None: kaynağın recompact_level'ı
    else:
        options.update(zstd_level=body.zstd_level or 9, workers=body.workers,
                       then=["recompact"] if body.then_recompact else [])
    options.update(on_error=body.on_error, retries=body.retries)
    try:
        task_id = tasks.create_task(body.kind, body.tenant, body.source, body.date_from,
                                    body.date_to, options, user["username"])
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    catalog.log_activity(user["username"], "task_create",
                         {"task": task_id, **body.model_dump(mode="json")})
    return {"id": task_id}


@app.delete("/api/tasks/{task_id}")
def task_delete(task_id: int, user: Admin) -> dict:
    try:
        row = tasks.delete_task(task_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    catalog.log_activity(user["username"], "task_delete", jsonable_encoder({**row, "task": task_id}))
    return {"ok": True}


@app.post("/api/tasks/{task_id}/duplicate")
def task_duplicate(task_id: int, user: Admin) -> dict:
    try:
        new_id = tasks.duplicate(task_id, user["username"])
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    catalog.log_activity(user["username"], "task_create", {"task": new_id, "copy_of": task_id})
    return {"id": new_id}


@app.post("/api/tasks/{task_id}/{action}")
def task_control(task_id: int, action: Literal["pause", "resume", "abort", "cancel", "retry"], user: Admin) -> dict:
    try:
        status = tasks.control(task_id, action, user["username"])
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    catalog.log_activity(user["username"], f"task_{action}", {"task": task_id})
    return {"status": status}


# --- kayıtlar (denetim) ------------------------------------------------------

@app.get("/api/audit/searches")
def audit_searches(user: Admin, actor: str | None = None, tenant: str | None = None,
                   date_from: dt.date | None = None, date_to: dt.date | None = None,
                   limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)) -> dict:
    items, total = catalog.list_search_audit(actor=actor or None, tenant_id=tenant or None,
                                             date_from=date_from, date_to=date_to, limit=limit, offset=offset)
    return {"items": items, "total": total}


@app.get("/api/audit/activity")
def audit_activity(user: Admin, actor: str | None = None,
                   limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)) -> dict:
    items, total = catalog.list_activity(actor=actor or None, limit=limit, offset=offset)
    return {"items": items, "total": total}


# --- kullanıcılar ------------------------------------------------------------

class NewUser(BaseModel):
    username: str
    password: str
    role: Literal["viewer", "admin"] = "viewer"


class UserPatch(BaseModel):
    password: str | None = None
    role: Literal["viewer", "admin"] | None = None
    active: bool | None = None


@app.get("/api/users")
def users(user: Admin) -> list[dict]:
    return accounts.list_users()


@app.post("/api/users")
def user_create(body: NewUser, user: Admin) -> dict:
    try:
        accounts.create_user(body.username.strip().lower(), body.password, body.role)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    catalog.log_activity(user["username"], "user_create", {"username": body.username, "role": body.role})
    return {"ok": True}


@app.patch("/api/users/{username}")
def user_update(username: str, body: UserPatch, user: Admin) -> dict:
    demotes = body.role == "viewer" or body.active is False
    if username == user["username"] and demotes:
        raise HTTPException(400, "kendi yönetici yetkinizi kaldıramaz / hesabınızı kapatamazsınız")
    if demotes and accounts.count_admins() <= 1:
        target = [u for u in accounts.list_users() if u["username"] == username]
        if target and target[0]["role"] == "admin":
            raise HTTPException(400, "son yönetici kaldırılamaz")
    try:
        accounts.update_user(username, password=body.password, role=body.role, active=body.active)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    detail = body.model_dump(exclude_none=True)
    if "password" in detail:
        detail["password"] = "değiştirildi"
    catalog.log_activity(user["username"], "user_update", {"username": username, **detail})
    return {"ok": True}


# --- React arayüzü -------------------------------------------------------------

if (STATIC_DIR / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=STATIC_DIR / "assets"), name="assets")


@app.get("/{path:path}", include_in_schema=False)
def spa(path: str):
    if path.startswith("api/"):
        raise HTTPException(404)
    index = STATIC_DIR / "index.html"
    if not index.exists():
        return Response("Arayüz derlenmemiş: web/ klasöründe `npm run build` çalıştırın.",
                        media_type="text/plain; charset=utf-8", status_code=503)
    target = (STATIC_DIR / path).resolve()
    if path and target.is_file() and STATIC_DIR.resolve() in target.parents:
        return FileResponse(target)
    return FileResponse(index, headers={"Cache-Control": "no-cache"})
