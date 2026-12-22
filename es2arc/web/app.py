"""es2arc web API and serving of the React UI.

Security:
- The session is in an httpOnly + SameSite=Strict cookie; every request that changes data also
  requires the `X-Requested-With: es2arc` header (no requests via forms from other sites).
- Free SQL is not exposed to the web (server files could be read through DuckDB);
  search uses only structured filters, and every search is logged with the user's name.
- Search/status: viewer and admin. Starting jobs, tenant/user management, logs: admin only.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import logging
import os
import re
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
from ..i18n import _, current_lang, set_request_lang, use_lang
from .. import search as search_mod
from ..search import SearchBusy, SearchFilter, run_query, run_search

log = logging.getLogger(__name__)

COOKIE = "es2arc_session"
CSRF_HEADER = "x-requested-with"
STATIC_DIR = Path(__file__).parent / "static"
MAX_TEXT_DAYS = 31        # free text reads every day from start to end (~1 min/day)
MAX_UNFILTERED_DAYS = 31  # a search without filters also scans all rows
MAX_LIMIT = 5000
MAX_EXPORT = 100_000
SEARCH_COLUMNS = ["ts", "date", "source", "app", "host", "level", "src_ip", "user", "action", "url",
                  "status", "trace_id", "message", "es_index", "es_id"]

# The API schema/docs are not published (do not expose the endpoint list)
app = FastAPI(title="es2arc", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)


@app.on_event("startup")
def _warm_overview() -> None:
    """Compute the home page data in the background when the web starts, so the first visit does not wait."""
    from ..overview import _refresh_in_background
    _refresh_in_background()


# --- security ----------------------------------------------------------------

class _TrustedProxy:
    """Takes the client IP and scheme from X-Forwarded-* only when the request comes from a trusted
    proxy (ES2ARC_TRUSTED_PROXIES: IPs, networks or host names such as the Traefik container's).

    Host names are resolved again every minute, because a container's address changes when it is
    recreated; uvicorn's FORWARDED_ALLOW_IPS only takes fixed addresses, and "*" would let anyone on
    the network pick the IP that the login lockout and the audit log see."""

    def __init__(self, app, spec: str | None = None):
        import ipaddress
        self.app = app
        self.nets, self.names = [], []
        for item in filter(None, (x.strip() for x in (spec if spec is not None else
                                                     os.environ.get("ES2ARC_TRUSTED_PROXIES", "")).split(","))):
            try:
                self.nets.append(ipaddress.ip_network(item, strict=False))
            except ValueError:
                self.names.append(item)
        self.resolved: set[str] = set()
        # Not 0: monotonic() counts from boot, so for the first minute after one names stayed unresolved.
        self.resolved_at = float("-inf")

    def trusted(self, ip: str) -> bool:
        import ipaddress
        import socket
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        if any(addr in n for n in self.nets):
            return True
        if self.names and time.monotonic() - self.resolved_at > 60:
            found: set[str] = set()
            for name in self.names:
                try:
                    found |= {i[4][0] for i in socket.getaddrinfo(name, None)}
                except OSError:
                    pass
            self.resolved, self.resolved_at = found, time.monotonic()
        return ip in self.resolved

    async def __call__(self, scope, receive, send):
        client = scope.get("client")
        if scope["type"] in ("http", "websocket") and client and (self.nets or self.names) and self.trusted(client[0]):
            headers = dict(scope["headers"])
            fwd = headers.get(b"x-forwarded-for", b"").decode("latin-1")
            # The proxy appends the address it saw last, so the rightmost entry is the one to trust.
            ip = fwd.split(",")[-1].strip() if fwd else ""
            proto = headers.get(b"x-forwarded-proto", b"").decode("latin-1").strip().lower()
            # Changed in place, as uvicorn's own proxy middleware does, so its access log shows the
            # real client too.
            if ip:
                scope["client"] = (ip, 0)
            if proto in ("http", "https"):
                scope["scheme"] = proto if scope["type"] == "http" else {"http": "ws", "https": "wss"}[proto]
        await self.app(scope, receive, send)


app.add_middleware(_TrustedProxy)


@app.middleware("http")
async def csrf_and_headers(request: Request, call_next):
    # Message language of this request: the UI sends its own language (see es2arc/i18n.py).
    set_request_lang(request.headers.get("x-es2arc-lang"))
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path.startswith("/api/"):
        if request.headers.get(CSRF_HEADER) != "es2arc":
            return Response(json.dumps({"detail": _("missing request header")}), status_code=403,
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


# The UI only uses its own resources; style-src 'unsafe-inline' because Mantine generates inline styles.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "font-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")


class _LoginThrottle:
    """Short lockout after repeated failed logins.

    Counted per (username, client IP) - 5 tries - and per client IP across all usernames (limits
    password spraying). A looser limit per username across all addresses (20 tries) stops guessing
    from many IPs; that one can be used to keep a user out for a while, so it is set well above what
    a person mistyping reaches. Every attempt is
    counted *before* the password is checked, so parallel requests cannot slip past the limit;
    a successful login clears that (username, IP) counter."""

    def __init__(self, limit: int = 5, ip_limit: int = 20, user_limit: int = 20, lock_seconds: int = 300,
                 max_keys: int = 10_000):
        self.limit, self.ip_limit, self.user_limit = limit, ip_limit, user_limit
        self.lock_seconds, self.max_keys = lock_seconds, max_keys
        self.state: dict[tuple[str, str], tuple[int, float]] = {}
        self.lock = threading.Lock()

    def _bump(self, key: tuple[str, str], limit: int, now: float) -> bool:
        fails, until = self.state.get(key, (0, 0.0))
        if now >= until:
            fails = 0  # the window has passed
        if fails >= limit:
            return False
        self.state[key] = (fails + 1, now + self.lock_seconds)
        return True

    def attempt(self, username: str, ip: str) -> bool:
        """Records an attempt; False if this user/IP or this IP is currently locked out."""
        now = time.monotonic()
        with self.lock:
            if len(self.state) > self.max_keys:  # drop expired entries so the map cannot grow forever
                self.state = {k: v for k, v in self.state.items() if v[1] > now}
            return (self._bump(("ip", ip), self.ip_limit, now)
                    and self._bump(("user", username), self.user_limit, now)
                    and self._bump((username, ip), self.limit, now))

    def success(self, username: str, ip: str) -> None:
        with self.lock:
            self.state.pop((username, ip), None)
            self.state.pop(("user", username), None)
            fails, until = self.state.get(("ip", ip), (0, 0.0))
            if fails:
                self.state[("ip", ip)] = (fails - 1, until)  # a successful login does not count against the IP


throttle = _LoginThrottle()


def current_user(request: Request) -> dict:
    token = request.cookies.get(COOKIE)
    user = accounts.session_user(token) if token else None
    if not user:
        raise HTTPException(401, _("please sign in"))
    return user


def require_admin(user: Annotated[dict, Depends(current_user)]) -> dict:
    if user["role"] != "admin":
        raise HTTPException(403, _("admin rights are required for this operation"))
    return user


User = Annotated[dict, Depends(current_user)]
Admin = Annotated[dict, Depends(require_admin)]


def _tenant(tenant_id: str) -> TenantConfig:
    try:
        return catalog.get_tenant(tenant_id)
    except KeyError:
        raise HTTPException(404, _("tenant not found: {tenant}", tenant=tenant_id)) from None


# --- session ------------------------------------------------------------------

class LoginBody(BaseModel):
    username: str = Field(max_length=128)
    password: str = Field(max_length=1024)


def _cookie_secure(request: Request) -> bool:
    """ES2ARC_COOKIE_SECURE=1/0 forces it; otherwise Secure whenever the request came over HTTPS."""
    forced = os.environ.get("ES2ARC_COOKIE_SECURE")
    if forced in ("0", "1"):
        return forced == "1"
    return request.url.scheme == "https"


@app.post("/api/auth/login")
def login(body: LoginBody, request: Request, response: Response) -> dict:
    username = body.username.strip().lower()
    ip = request.client.host if request.client else "?"
    if not throttle.attempt(username, ip):
        raise HTTPException(429, _("too many failed attempts, try again in a few minutes"))
    user = accounts.authenticate(username, body.password)
    if not user:
        catalog.log_activity(username[:64] or "?", "login_failed", {"ip": ip})
        raise HTTPException(401, _("wrong username or password"))
    throttle.success(username, ip)
    token = accounts.create_session(user["username"])
    response.set_cookie(COOKIE, token, httponly=True, samesite="strict", secure=_cookie_secure(request),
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
    """The user's page layout (order, width and visibility of the Overview cards)."""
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
    """First and last day of the archive, for the 'whole archive' / 'last day' choices in search."""
    return catalog.archive_bounds(tenant, source or None)


# --- tenants --------------------------------------------------------------

@app.get("/api/tenants")
def tenants(user: User) -> list[dict]:
    """Summary for select boxes (all users)."""
    out = []
    for t in catalog.list_tenants():
        cfg = catalog.get_tenant(t["id"])
        out.append({**t, "source_names": [s.name for s in cfg.sources]})
    return out


@app.get("/api/tenants/{tenant_id}")
def tenant_detail(tenant_id: str, user: Admin) -> dict:
    return _tenant(tenant_id).model_dump()


# Environment variables an admin may not name as ES/S3 credentials: es2arc's own infrastructure
# secrets. Otherwise an app admin could point a source at their own host and receive, say,
# ES2ARC_SECRET_KEY in the Basic-Auth header.
_FORBIDDEN_ENV_PREFIXES = ("ES2ARC_", "DATABASE_URL", "POSTGRES", "PG", "MINIO_ROOT", "ARCHIVE_ROOT")
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


def _check_credentials(cfg: TenantConfig, fresh: frozenset[str] = frozenset()) -> None:
    """Credentials in a tenant config must not be redirectable to another host.

    - A stored secret (password_secret / api_key_secret) only works with the URL it was stored for
      (`secrets.es_name`), so changing a source's URL cannot send that password elsewhere.
    - *_env names must look like environment variable names and must not be es2arc's own secrets.
    - An *_env credential is bound to the address it is used with: the web UI may keep a
      (variable, address) pair that a saved project already uses, or one that the server operator
      allows in ES2ARC_CREDENTIAL_ENV ("NAME=url, ..."), but not send a variable to a new address.
    - A stored secret must not be sent with weaker TLS than the saved project uses it with (http
      instead of https, certificate checks off, another CA), unless it was entered again just now
      (`fresh`): otherwise someone who can intercept the traffic could read it.
    - Every address must parse the same way for us and for the clients (see secrets.endpoint)."""
    from .. import secrets
    conns = _conns(cfg)
    for url, _auth in conns:
        try:
            secrets.endpoint(url)
        except ValueError:
            raise HTTPException(400, _("invalid address (credentials, spaces, ? and # are not allowed): {url}",
                                       url=url)) from None
    if cfg.storage.endpoint:
        try:
            secrets.endpoint(cfg.storage.endpoint, 443)
        except ValueError:
            raise HTTPException(400, _("invalid address (credentials, spaces, ? and # are not allowed): {url}",
                                       url=cfg.storage.endpoint)) from None
    for url, auth in conns:
        for ref in (auth.password_secret, auth.api_key_secret):
            if ref and ref != secrets.es_name(cfg.id, url):
                raise HTTPException(400, _("the stored password belongs to another address; enter the password again for {url}",
                                           url=url))
    try:
        saved = _tls_by_secret(catalog.get_tenant(cfg.id))
    except KeyError:
        saved = {}
    for ref, settings in _tls_by_secret(cfg).items():
        if ref in fresh or ref not in saved:
            continue
        for url, tls in settings:
            if not any(_tls_at_least(tls, old) for _u, old in saved[ref]):
                raise HTTPException(400, _("TLS settings for {url} are weaker than before; enter the password again",
                                           url=url))
    bindings = _env_bindings(cfg)
    for name, _key in bindings:
        if not _ENV_NAME.match(name) or name.upper().startswith(_FORBIDDEN_ENV_PREFIXES):
            raise HTTPException(400, _("this environment variable cannot be used as a credential: {name}", name=name))
    new = bindings - _allowed_env_bindings()
    if new:
        name, key = sorted(new)[0]
        raise HTTPException(400, _("{name} is not allowed for {url}; the server operator must allow it "
                                   "(ES2ARC_CREDENTIAL_ENV) or enter a password instead", name=name, url=key))


def _tls_by_secret(cfg: TenantConfig) -> dict[str, list[tuple[str, tuple[str, bool, str | None]]]]:
    """Stored secret -> [(url, (scheme, verify_certs, ca_certs))] for every connection that sends it."""
    out: dict[str, list] = {}
    for c in [*cfg.sources, *(r for s in cfg.sources for r in s.restore_targets)]:
        tls = (c.url.split(":", 1)[0].lower(), bool(c.verify_certs), c.ca_certs or None)
        for ref in {c.auth.password_secret, c.auth.api_key_secret} - {None}:
            out.setdefault(ref, []).append((c.url, tls))
    return out


def _tls_at_least(new: tuple[str, bool, str | None], old: tuple[str, bool, str | None]) -> bool:
    """True if `new` protects a password at least as well as `old`."""
    (scheme, verify, ca), (old_scheme, old_verify, old_ca) = new, old
    if old_scheme == "https" and scheme != "https":
        return False
    if old_verify and not verify:
        return False
    # Another CA file could trust any certificate; the system CAs (None) are always fine.
    return not verify or ca is None or ca == old_ca


def _conns(cfg: TenantConfig) -> list:
    return [(s.url, s.auth) for s in cfg.sources] + \
        [(r.url, r.auth) for s in cfg.sources for r in s.restore_targets]


def _env_bindings(cfg: TenantConfig) -> set[tuple[str, str]]:
    """(environment variable, 'scheme://host:port') pairs whose value this config sends somewhere."""
    from .. import secrets

    def key(url: str | None, port: int) -> str:
        if not url:
            return "s3://aws"
        try:
            return secrets.endpoint_key(url, port)
        except ValueError:
            return f"invalid://{url}"

    out = set()
    for url, auth in _conns(cfg):
        for name in (auth.password_env, auth.api_key_env):
            if name:
                out.add((name, key(url, 9200)))
    for name in (cfg.storage.access_key_env, cfg.storage.secret_key_env):
        if name:
            out.add((name, key(cfg.storage.endpoint, 443)))
    return out


def _allowed_env_bindings() -> set[tuple[str, str]]:
    from .. import secrets
    allowed: set[tuple[str, str]] = set()
    for row in catalog.list_tenants():
        try:
            allowed |= _env_bindings(catalog.get_tenant(row["id"]))
        except KeyError:
            pass
    for item in filter(None, (x.strip() for x in os.environ.get("ES2ARC_CREDENTIAL_ENV", "").split(","))):
        name, _sep, url = item.partition("=")
        try:
            allowed.add((name.strip(), secrets.endpoint_key(url.strip()) if url.strip() else "s3://aws"))
        except ValueError:
            log.warning("ES2ARC_CREDENTIAL_ENV: invalid entry ignored: %s", name.strip())
    return allowed


def _save_tenant(cfg: TenantConfig, user: dict, action: str) -> dict:
    _check_credentials(cfg)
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
    raise HTTPException(409, _("tenant already exists: {tenant}", tenant=cfg.id))


@app.put("/api/tenants/{tenant_id}")
def tenant_update(tenant_id: str, cfg: TenantConfig, user: Admin) -> dict:
    if cfg.id != tenant_id:
        raise HTTPException(400, _("tenant id cannot be changed"))
    existing = _tenant(tenant_id)
    removed = {s.name for s in existing.sources} - {s.name for s in cfg.sources}
    if removed:
        raise HTTPException(400, _("sources cannot be deleted (job history is kept): {names}",
                                    names=", ".join(sorted(removed))))
    return _save_tenant(cfg, user, "tenant_update")


# --- new project wizard: ES discovery and setup ----------------------------------

class ConnBody(BaseModel):
    url: str = Field(min_length=4, max_length=500)
    verify_certs: bool = True
    auth_type: Literal["none", "basic", "api_key"] = "basic"
    username: str | None = Field(default=None, max_length=200)
    # Password / API key. If empty (when adding sources to an existing project), the project's stored password for this ES is used.
    secret: str | None = Field(default=None, max_length=1000)
    tenant: str | None = None


def _conn_auth(c: ConnBody) -> tuple[tuple[str | None, str | None] | None, str | None, "AuthConfig | None"]:
    """(basic, api_key, existing AuthConfig): credentials to connect to ES. The value never enters an API response."""
    from ..config import AuthConfig
    if c.auth_type == "none":
        return None, None, AuthConfig()
    existing = None
    if not c.secret and not c.tenant:
        raise HTTPException(400, _("password / API key required"))
    if not c.secret and c.tenant:
        t = _tenant(c.tenant)
        url = c.url.rstrip("/")
        matches = [s for s in t.sources if s.url.rstrip("/") == url and s.auth.type == c.auth_type]
        if not matches:
            raise HTTPException(400, _("no stored password for this ES in the project; enter the password"))
        if not c.verify_certs and any(s.verify_certs for s in matches):
            raise HTTPException(400, _("TLS settings for {url} are weaker than before; enter the password again",
                                       url=url))
        existing = matches[0].auth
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
    """Starts ES discovery in the background (may take 1-2 min on large clusters); the result is fetched with GET."""
    import secrets as pysecrets
    from ..discover import discover
    from ..es_source import connect_es
    basic, api_key, _auth = _conn_auth(body)
    lang = current_lang()  # the thread does not inherit the request's language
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
            with use_lang(lang):
                state.update(status="failed", error=_("Wrong username or password (ES rejected the login)."))
        except AuthorizationException as exc:
            with use_lang(lang):
                state.update(status="failed", error=_("The user lacks the required privileges: {message}",
                                                      message=exc.message))
        except EsConnectionError as exc:
            with use_lang(lang):
                state.update(status="failed", error=_("Could not reach ES: {error}", error=str(exc)[:300]))
        except Exception as exc:
            log.exception("discovery failed: %s", body.url)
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
        raise HTTPException(404, _("discovery not found (it may have expired)"))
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
    """Last step of the wizard: stores the password encrypted, creates the sources (nightly archiving off) and,
    if requested, starts a test-day export for each source (followed by compaction + lock)."""
    from .. import secrets
    from ..config import AuthConfig, SourceConfig
    c = body.connection
    tid = body.tenant_id
    if body.new_tenant:
        try:
            catalog.get_tenant(tid)
            raise HTTPException(409, _("project already exists: {tenant}", tenant=tid))
        except KeyError:
            pass
        templates = catalog.list_tenants()
        if not templates:
            raise HTTPException(400, _("the first project must be created on the Projects screen (with storage settings)"))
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
        raise HTTPException(400, _("source name already in use: {names}", names=", ".join(dup)))
    today = dt.datetime.now(dt.timezone.utc).date()
    bad = [s.name for s in body.sources if s.test_day and s.test_day >= today]
    if bad:
        raise HTTPException(400, _("test day must be before today (UTC): {names}", names=", ".join(bad)))

    # Credentials: a newly entered password is stored encrypted in the catalog; if empty, the project's stored credentials are used
    basic, api_key, existing_auth = _conn_auth(c)
    _check_overlaps(c, basic, api_key, body.sources, tenant_dict["sources"])
    if c.auth_type == "none":
        auth = AuthConfig()
    elif c.secret:
        if not secrets.available():
            raise HTTPException(400, _("ES2ARC_SECRET_KEY is not set on the server: passwords cannot be stored"))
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
            # Nightly archiving stays off until the test results are seen; once enabled it starts from the oldest day in ES
            "schedule": {"enabled": False, "window_start": "01:00", "window_end": "06:00",
                         "timezone": "Europe/Istanbul", "weekend_start": "00:00", "weekend_end": "23:59",
                         "backfill_all": True, "weekly_deep_verify": True},
            "maintenance": {"auto_delete": False, "grace_days": 7},
        }).model_dump())
    try:
        cfg = TenantConfig.model_validate(tenant_dict)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    _check_credentials(cfg, frozenset({auth.password_secret, auth.api_key_secret} - {None}) if c.secret
                       else frozenset())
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
    """The new sources' patterns must not cover indices of existing sources on the same ES or of each other:
    the same data would be archived twice by two sources (even if the pattern text differs, e.g. `x-*` and `x-20*`)."""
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
                problems.append(_("{source} ({indices}): its indices already belong to source {owners}",
                                   source=s.name, indices=s.indices, owners=", ".join(hit)))
            for r in rows:
                owners.setdefault(r["index"], s.name)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, _("Could not check the patterns on ES: {error}", error=str(exc)[:300]))
    finally:
        es.close()
    if problems:
        raise HTTPException(409, _("The same data would be archived twice: {problems}", problems="; ".join(problems)))


class EsSecretBody(BaseModel):
    url: str
    kind: Literal["password", "api_key"] = "password"
    value: str = Field(min_length=1, max_length=1000)


@app.post("/api/tenants/{tenant_id}/es-secret")
def tenant_es_secret(tenant_id: str, body: EsSecretBody, user: Admin) -> dict:
    """Changes the password (or API key) of one of the project's ES clusters; all sources using that ES
    are linked to the encrypted record in the catalog. The value cannot be read back."""
    from .. import secrets
    if not secrets.available():
        raise HTTPException(400, _("ES2ARC_SECRET_KEY is not set on the server: passwords cannot be stored"))
    cfg = _tenant(tenant_id)
    url = body.url.rstrip("/")
    want = "basic" if body.kind == "password" else "api_key"
    targets = [s for s in cfg.sources if s.url.rstrip("/") == url and s.auth.type == want]
    if not targets:
        raise HTTPException(400, _("no source uses this address and credential type"))
    ref = secrets.es_name(tenant_id, url)
    secrets.put(ref, body.value, user["username"])
    for s in targets:
        if want == "basic":
            s.auth.password_secret, s.auth.password_env = ref, None
        else:
            s.auth.api_key_secret, s.auth.api_key_env = ref, None
    return _save_tenant(cfg, user, "tenant_es_secret")


# --- status -------------------------------------------------------------------

@app.get("/api/summary")
def summary(user: User) -> list[dict]:
    return catalog.archive_summary()


@app.get("/api/overview")
def overview(user: User) -> dict:
    """Home page: summary, items needing attention, running jobs, freshness, chart, storage."""
    from ..overview import cached_build
    return cached_build()


@app.get("/api/resources")
def resources(user: User, days: int = Query(7, ge=1, le=90)) -> dict:
    """Memory / CPU history of the containers (hourly) and the memory trend."""
    from ..resources import series
    return series(days)


@app.get("/api/es-load")
def es_load_status(user: User) -> list[dict]:
    """ES load measured by the scheduler and the slice limit it applies (per ES)."""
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
    """Monthly integrity report (JSON or CSV). Taking a report is written to the activity log."""
    from ..report import COLUMNS, integrity
    t, src = _source_of(body.tenant, body.source)
    rep = integrity(t, src, body.month)
    catalog.log_activity(user["username"], "integrity_report",
                         {"tenant": t.id, "source": src.name, "month": body.month, "format": body.format})
    if body.format == "json":
        return rep
    buf = io.StringIO()
    buf.write("\ufeff")  # so that Excel recognizes UTF-8
    w = _csv_writer(buf)
    s = rep["summary"]
    w.writerow([_("es2arc integrity report"), f"{rep['tenant_name']} / {rep['source']}", rep["month"]])
    w.writerow([_("generated at"), rep["generated_at"], "WORM", rep["lock_policy"], _("retention (years)"),
                rep["archive_years"]])
    w.writerow([_("no gaps"), _("yes") if s["complete"] else _("no"), _("days with data"), s["days_with_data"],
                _("verified days"), s["verified"], _("locked days"), s["locked"], _("days not archived"),
                s["not_archived"], _("failed days"), s["failed"], _("count mismatches"), s["count_mismatch"],
                _("SHA-256 OK"), s["deep_ok"]])
    w.writerow([])
    w.writerow(COLUMNS)
    for r in rep["rows"]:
        w.writerow(["" if r[c] is None else r[c] for c in COLUMNS])
    name = _("es2arc-integrity-{tenant}-{source}-{month}.csv", tenant=t.id, source=src.name, month=body.month)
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


# --- ES maintenance ----------------------------------------------------------------

def _source_of(tenant_id: str, source_name: str):
    t = _tenant(tenant_id)
    try:
        return t, t.source(source_name)
    except KeyError:
        raise HTTPException(404, _("source not found: {source}", source=source_name)) from None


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
        raise HTTPException(502, _("Could not read from ES: {error}", error=exc)) from None
    return {"recomputed": n}


class MaintDelete(MaintSource):
    index: str
    confirm: str


@app.post("/api/maintenance/delete")
def maintenance_delete(body: MaintDelete, user: Admin) -> dict:
    from .. import maintenance
    if body.confirm != body.index:
        raise HTTPException(400, _("type the index name exactly to confirm"))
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
    """Days not archived yet that are less than 7 days away from deletion in ES."""
    from ..scheduler import at_risk
    return at_risk()


@app.get("/api/calendar")
def calendar(user: User, tenant: str, date_from: dt.date, date_to: dt.date,
             source: str | None = None) -> list[dict]:
    # One row per day, a light query; the calendar's "All" view asks from the source's first day to today.
    if (date_to - date_from).days > 3700:
        raise HTTPException(400, _("range is at most ~10 years"))
    return catalog.jobs_between(tenant, source, date_from, date_to)


@app.get("/api/es-days")
def es_days(user: User, tenant: str, source: str) -> dict[str, int]:
    """Days that have data in ES and their record counts (from the ES maintenance cache; ES is not queried).
    The calendar uses this to tell days not archived apart from "no data in ES" days."""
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
        raise HTTPException(404, _("job not found"))
    files = catalog.job_files(job_id)
    manifest = None
    manifest_error = None
    if job["manifest_path"]:
        try:
            t = _tenant(job["tenant_id"])
            manifest = storage.read_json(storage.open_fs(t.storage), job["manifest_path"])
            manifest.pop("files", None)  # the files are already in the catalog
        except Exception as exc:  # if storage is unreachable, the page still opens
            manifest_error = str(exc)
    return {"job": job, "files": files, "manifest": manifest, "manifest_error": manifest_error}


# --- search -------------------------------------------------------------------

class SearchBody(BaseModel):
    tenant: str
    source: str | None = None
    date_from: dt.date | None = None  # empty: first day of the archive
    date_to: dt.date | None = None    # empty: last day of the archive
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
    substring: bool = False  # also match the text inside words (the index is not used)
    ts_from: dt.datetime | None = None
    ts_to: dt.datetime | None = None
    limit: int = Field(default=500, ge=1, le=MAX_LIMIT)
    # ID given by the client: for progress (/api/search/progress) and cancel (/api/search/cancel)
    search_id: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9-]+$")

    def to_filter(self, limit: int) -> SearchFilter:
        values = {k: (v.strip() or None) if isinstance(v, str) else v
                  for k, v in self.model_dump(exclude={"tenant", "source", "limit", "search_id"}).items()}
        if values["date_from"] is None or values["date_to"] is None:
            bounds = catalog.archive_bounds(self.tenant, self.source or None)
            if not bounds["first_day"]:
                raise HTTPException(404, _("no archived days yet for this project / source"))
            values["date_from"] = values["date_from"] or bounds["first_day"]
            values["date_to"] = values["date_to"] or bounds["last_day"]
        dfrom, dto = values["date_from"], values["date_to"]
        if dto < dfrom:
            raise HTTPException(400, _("the end day cannot be before the start day"))
        span = (dto - dfrom).days + 1
        if values["text"] and span > MAX_TEXT_DAYS and not self._indexed_enough(dfrom, dto, values["substring"]):
            raise HTTPException(400, _("free text can be searched over at most {max_days} days ({span} days selected); "
                                       "narrow it down with a filter such as IP / RequestId / URL first, "
                                       "or shorten the range", max_days=MAX_TEXT_DAYS, span=span))
        filters = {k: v for k, v in values.items() if k not in ("date_from", "date_to", "text", "substring")}
        if span > MAX_UNFILTERED_DAYS and not values["text"] and all(v is None for v in filters.values()):
            raise HTTPException(400, _("for ranges longer than {max_days} days, enter at least one filter "
                                       "(IP, RequestId, URL, level...)", max_days=MAX_UNFILTERED_DAYS))
        return SearchFilter(**values, columns=SEARCH_COLUMNS, limit=limit)

    def _indexed_enough(self, dfrom: dt.date, dto: dt.date, substring: bool) -> bool:
        """Word search is allowed on long ranges too, as long as the unindexed days (read from start to end) stay within the limit."""
        if substring:
            return False
        from .. import searchindex
        days = catalog.archived_days(self.tenant, self.source or None, dfrom, dto)
        return len(days) - len(searchindex.valid_indexes(self.tenant, days)) <= MAX_TEXT_DAYS


_CSV_FORMULA = ("=", "+", "-", "@", "\t", "\r")


class _csv_writer:
    """csv.writer that neutralizes spreadsheet formulas: log fields are written by outsiders, and a
    cell such as =HYPERLINK(...) would otherwise run when an analyst opens the export in Excel."""

    def __init__(self, buf):
        self._w = csv.writer(buf)

    def writerow(self, row) -> None:
        self._w.writerow(["'" + v if isinstance(v, str) and v.startswith(_CSV_FORMULA) else v for v in row])


def _jsonable(v: Any) -> Any:
    if isinstance(v, (dt.datetime, dt.date)):
        return v.isoformat()
    return v


# One search at a time per user: the global limit (ES2ARC_SEARCH_CONCURRENCY) is small, and one
# user looping exports must not keep everyone else out.
_user_searches: set[str] = set()
_user_searches_lock = threading.Lock()


def _run(body: SearchBody, user: dict, limit: int):
    with _user_searches_lock:
        if user["username"] in _user_searches:
            raise HTTPException(429, _("you already have a search running; wait for it or cancel it"))
        _user_searches.add(user["username"])
    try:
        return _run_search(body, user, limit)
    finally:
        with _user_searches_lock:
            _user_searches.discard(user["username"])


def _run_search(body: SearchBody, user: dict, limit: int):
    t = _tenant(body.tenant)
    if body.source:
        try:
            t.source(body.source)
        except KeyError:
            raise HTTPException(404, _("source not found: {source}", source=body.source)) from None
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
        log.exception("search failed")
        # Details (S3 paths, bucket names) go to the server log, not to the browser.
        raise HTTPException(500, _("search failed; see the server log ({kind})", kind=type(exc).__name__)) from None


@app.post("/api/search")
def search(body: SearchBody, user: User) -> dict:
    start = time.monotonic()
    # Ask for one extra row to tell whether the result was truncated.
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
    catalog.log_activity(user["username"], "search_export",
                         {"tenant": body.tenant, "rows": table.num_rows if table is not None else 0})

    def gen():
        # Converted to Python a batch at a time; the whole result as Python objects would be several GB.
        buf = io.StringIO()
        w = _csv_writer(buf)
        buf.write("\ufeff")  # so that Excel recognizes UTF-8
        w.writerow(SEARCH_COLUMNS)
        for batch in (table.select(SEARCH_COLUMNS).to_batches(max_chunksize=1000) if table is not None else []):
            for r in batch.to_pylist():
                w.writerow([_jsonable(r[c]) for c in SEARCH_COLUMNS])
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
    """A single record in full (including raw). This access is also written to the search log."""
    t = _tenant(tenant)
    try:
        t.source(source)  # the name goes into the S3 path
    except KeyError:
        raise HTTPException(404, _("source not found: {source}", source=source)) from None
    sql = "SELECT * EXCLUDE (source) FROM logs WHERE date = ? AND es_id = ?"
    params: list = [date, es_id]
    if es_index:
        sql += " AND es_index = ?"
        params.append(es_index)
    sql += " LIMIT 2"
    table = run_query(t, sql, params, source_name=source, actor_name=user["username"], days=[date])
    rows = table.to_pylist() if table is not None else []
    if not rows:
        raise HTTPException(404, _("record not found"))
    row = {k: _jsonable(v) for k, v in rows[0].items()}
    raw = row.pop("raw", None)
    try:
        row["raw"] = json.loads(raw) if raw else None
    except ValueError:
        row["raw"] = raw
    return row


# --- jobs -------------------------------------------------------------------

class TaskBody(BaseModel):
    kind: Literal["export", "recompact", "verify", "lock", "restore", "index"]
    tenant: str
    source: str
    date_from: dt.date
    date_to: dt.date
    force: bool = False
    deep: bool = False
    zstd_level: int | None = Field(default=None, ge=1, le=22)
    workers: int | None = Field(default=None, ge=1, le=16)  # None: the source's recompact_workers setting
    then_recompact: bool = True  # recompact after export (+ lock if WORM is on)
    on_error: Literal["continue", "pause"] = "continue"  # on error: record and continue | pause the job
    retries: int = Field(default=2, ge=0, le=5)          # automatic retries per day
    target: str | None = None  # restore: None = the source's own ES, otherwise one of the source's restore_targets
    index_prefix: str = Field(default="", max_length=60, pattern=r"^([a-z0-9][a-z0-9._-]*)?$")


@app.get("/api/tasks")
def task_list(user: User, limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0),
              group: Literal["all", "active", "failed", "done"] = "all") -> dict:
    """Paged job list; counts gives the total for each filter."""
    counts = tasks.count_tasks()
    return {"items": tasks.list_tasks(limit, offset, None if group == "all" else group),
            "total": counts[group], "counts": counts}


@app.get("/api/queue")
def queue_state(user: User) -> dict:
    """Pause-all state and worker liveness."""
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
        raise HTTPException(404, _("job not found"))
    return task


@app.post("/api/tasks")
def task_create(body: TaskBody, user: Admin) -> dict:
    if body.kind == "export" and body.date_to >= dt.datetime.now(dt.timezone.utc).date():
        raise HTTPException(400, _("only completed days (before today, UTC) can be exported"))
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
            raise HTTPException(400, _("no such restore target: {target}", target=body.target))
        options = {"target": body.target or None, "index_prefix": body.index_prefix}
    elif body.kind == "recompact":
        options.update(zstd_level=body.zstd_level, workers=body.workers)  # None: the source's recompact_level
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


# --- logs (audit) ------------------------------------------------------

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


# --- users ------------------------------------------------------------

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
        raise HTTPException(400, _("you cannot remove your own admin rights / deactivate your own account"))
    if demotes and accounts.count_admins() <= 1:
        target = [u for u in accounts.list_users() if u["username"] == username]
        if target and target[0]["role"] == "admin":
            raise HTTPException(400, _("the last admin cannot be removed"))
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


# --- React UI -------------------------------------------------------------

if (STATIC_DIR / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=STATIC_DIR / "assets"), name="assets")


@app.get("/{path:path}", include_in_schema=False)
def spa(path: str):
    if path.startswith("api/"):
        raise HTTPException(404)
    index = STATIC_DIR / "index.html"
    if not index.exists():
        return Response(_("UI not built: run `npm run build` in the web/ folder."),
                        media_type="text/plain; charset=utf-8", status_code=503)
    target = (STATIC_DIR / path).resolve()
    if path and target.is_file() and STATIC_DIR.resolve() in target.parents:
        return FileResponse(target)
    return FileResponse(index, headers={"Cache-Control": "no-cache"})
