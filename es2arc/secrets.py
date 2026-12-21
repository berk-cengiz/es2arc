"""Secrets stored encrypted in the catalog (ES passwords / API keys entered in the UI).

Values are encrypted with AES-256-GCM; the key lives only in the server's environment (`ES2ARC_SECRET_KEY`,
base64 of 32 bytes). The record name is used as additional authenticated data (AAD): a record's ciphertext
does not decrypt if moved under another name. Values never appear in any API response or log.
"""

from __future__ import annotations

import base64
import os
import re

from . import catalog
from .i18n import _

KEY_ENV = "ES2ARC_SECRET_KEY"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._:/-]{1,120}$")


def _aead():
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw = os.environ.get(KEY_ENV)
    if not raw:
        raise RuntimeError(_("{key_env} is not set: passwords cannot be stored from the UI (see deploy/setup-server.sh)",
                             key_env=KEY_ENV))
    key = base64.b64decode(raw)
    if len(key) != 32:
        raise RuntimeError(_("{key_env} must be the base64 of a 32-byte key", key_env=KEY_ENV))
    return AESGCM(key)


def available() -> bool:
    try:
        _aead()
        return True
    except RuntimeError:
        return False


def _check(name: str) -> None:
    if not NAME_RE.match(name):
        raise ValueError(_("invalid secret name: {name!r}", name=name))


def put(name: str, value: str, actor: str) -> None:
    _check(name)
    if not value:
        raise ValueError(_("empty values are not stored"))
    nonce = os.urandom(12)
    ct = _aead().encrypt(nonce, value.encode("utf-8"), name.encode("utf-8"))
    with catalog.connect() as conn:
        conn.execute(
            """
            INSERT INTO secrets (name, nonce, ciphertext, updated_by) VALUES (%s, %s, %s, %s)
            ON CONFLICT (name) DO UPDATE SET nonce=EXCLUDED.nonce, ciphertext=EXCLUDED.ciphertext,
                updated_by=EXCLUDED.updated_by, updated_at=now()
            """,
            (name, nonce, ct, actor),
        )
    catalog.log_activity(actor, "secret_set", {"name": name})  # the value is not logged


def get(name: str) -> str:
    _check(name)
    with catalog.connect() as conn:
        row = conn.execute("SELECT nonce, ciphertext FROM secrets WHERE name=%s", (name,)).fetchone()
    if not row:
        raise RuntimeError(_("no stored secret: {name}", name=name))
    return _aead().decrypt(bytes(row["nonce"]), bytes(row["ciphertext"]), name.encode("utf-8")).decode("utf-8")


def info(names: list[str]) -> dict[str, dict]:
    """The given names that are stored: {name: {updated_at, updated_by}} (no values)."""
    if not names:
        return {}
    with catalog.connect() as conn:
        rows = conn.execute("SELECT name, updated_at, updated_by FROM secrets WHERE name = ANY(%s)",
                            (list(names),)).fetchall()
    return {r["name"]: {"updated_at": r["updated_at"], "updated_by": r["updated_by"]} for r in rows}


def endpoint(url: str, default_port: int = 9200) -> tuple[str, str, int]:
    """(scheme, host, port) that a client would really connect to; ValueError for an ambiguous URL.

    Python's urlsplit and the urllib3 parser used by the ES/S3 clients disagree on some inputs
    (e.g. "https://evil\\@es.internal" - urlsplit sees es.internal, urllib3 connects to evil). Such a
    URL could make a password stored for one host go to another, so URLs with credentials,
    backslashes, whitespace, a query or a fragment are refused, and both parsers must agree."""
    from urllib.parse import urlsplit

    from urllib3.util import parse_url
    raw = (url or "").strip()
    full = raw if "://" in raw else f"http://{raw}"
    if not raw or any(c in raw for c in "\\@ \t\r\n") or "?" in raw or "#" in raw:
        raise ValueError(f"invalid address: {url!r}")
    try:
        a, b = urlsplit(full), parse_url(full)
        a_port = a.port
    except ValueError:
        raise ValueError(f"invalid address: {url!r}") from None
    scheme = (b.scheme or "").lower()
    host = (b.host or "").lower().strip("[]")
    if scheme not in ("http", "https") or not host or host != (a.hostname or "").lower() or b.port != a_port:
        raise ValueError(f"invalid address: {url!r}")
    return scheme, host, b.port or (443 if scheme == "https" else default_port)


def endpoint_key(url: str | None, default_port: int = 9200) -> str:
    """'scheme://host:port' of a URL, for binding credentials to an address."""
    scheme, host, port = endpoint(url or "", default_port)
    return f"{scheme}://{host}:{port}"


def es_name(tenant_id: str, url: str) -> str:
    """Secret record name for a tenant's ES connection (sources using the same ES share it)."""
    try:
        _scheme, host, port = endpoint(url)
    except ValueError:
        return f"es/{tenant_id}/invalid"  # never matches a stored secret; the web layer rejects the URL
    return f"es/{tenant_id}/{host}:{port}"
