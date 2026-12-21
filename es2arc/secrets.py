"""Katalogda şifreli saklanan gizli bilgiler (arayüzden girilen ES şifreleri / API anahtarları).

Değerler AES-256-GCM ile şifrelenir; anahtar yalnız sunucunun ortamındadır (`ES2ARC_SECRET_KEY`,
32 baytın base64'ü). Kayıt adı ek doğrulama verisi (AAD) olarak kullanılır: bir kaydın şifreli metni
başka bir adın altına taşınırsa çözülmez. Değerler hiçbir API yanıtında ve logda yer almaz.
"""

from __future__ import annotations

import base64
import os
import re

from . import catalog

KEY_ENV = "ES2ARC_SECRET_KEY"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._:/-]{1,120}$")


def _aead():
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw = os.environ.get(KEY_ENV)
    if not raw:
        raise RuntimeError(f"{KEY_ENV} tanımlı değil: arayüzden şifre saklanamaz (bkz. deploy/setup-server.sh)")
    key = base64.b64decode(raw)
    if len(key) != 32:
        raise RuntimeError(f"{KEY_ENV} 32 baytlık anahtarın base64'ü olmalı")
    return AESGCM(key)


def available() -> bool:
    try:
        _aead()
        return True
    except RuntimeError:
        return False


def _check(name: str) -> None:
    if not NAME_RE.match(name):
        raise ValueError(f"geçersiz gizli bilgi adı: {name!r}")


def put(name: str, value: str, actor: str) -> None:
    _check(name)
    if not value:
        raise ValueError("boş değer saklanmaz")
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
    catalog.log_activity(actor, "secret_set", {"name": name})  # değer yazılmaz


def get(name: str) -> str:
    _check(name)
    with catalog.connect() as conn:
        row = conn.execute("SELECT nonce, ciphertext FROM secrets WHERE name=%s", (name,)).fetchone()
    if not row:
        raise RuntimeError(f"kayıtlı gizli bilgi yok: {name}")
    return _aead().decrypt(bytes(row["nonce"]), bytes(row["ciphertext"]), name.encode("utf-8")).decode("utf-8")


def info(names: list[str]) -> dict[str, dict]:
    """Verilen adlardan kayıtlı olanlar: {ad: {updated_at, updated_by}} (değer yok)."""
    if not names:
        return {}
    with catalog.connect() as conn:
        rows = conn.execute("SELECT name, updated_at, updated_by FROM secrets WHERE name = ANY(%s)",
                            (list(names),)).fetchall()
    return {r["name"]: {"updated_at": r["updated_at"], "updated_by": r["updated_by"]} for r in rows}


def es_name(tenant_id: str, url: str) -> str:
    """Bir tenant'ın bir ES bağlantısının şifre kaydı adı (aynı ES'i kullanan kaynaklar paylaşır)."""
    from urllib.parse import urlsplit
    parts = urlsplit(url if "://" in url else f"http://{url}")
    host = (parts.hostname or "es").lower()
    port = parts.port or (443 if parts.scheme == "https" else 9200)
    return f"es/{tenant_id}/{host}:{port}"
