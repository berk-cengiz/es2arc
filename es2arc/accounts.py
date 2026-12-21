"""Built-in users and sessions for the web UI.

Passwords are stored with scrypt (salted). The session token is given to the browser as an httpOnly
cookie; only its SHA-256 digest is kept in the database. Roles: viewer (search, status) and admin (everything).
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import re
import secrets

from . import catalog
from .i18n import _

ROLES = ("viewer", "admin")
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,62}$")
MIN_PASSWORD = 10
SESSION_HOURS = 12

# scrypt cost for new hashes (32 MiB per hash). Stored hashes keep their own parameters, so older
# hashes still verify; they are upgraded the next time the user changes the password.
_N, _R, _P = 2 ** 15, 8, 1
_MAXMEM = 256 * 1024 * 1024


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32, maxmem=_MAXMEM)
    return "scrypt$%d$%d$%d$%s$%s" % (_N, _R, _P, base64.b64encode(salt).decode(),
                                      base64.b64encode(key).decode())


def check_password(password: str, stored: str) -> bool:
    try:
        _scheme, n, r, p, salt, key = stored.split("$")
        expected = base64.b64decode(key)
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt),
                             n=int(n), r=int(r), p=int(p), dklen=len(expected), maxmem=_MAXMEM)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, expected)


# Spend the same time for a non-existent user too (makes guessing usernames harder).
_DUMMY_HASH = hash_password(secrets.token_hex(16))


def validate(username: str | None = None, password: str | None = None, role: str | None = None) -> None:
    if username is not None and not USERNAME_RE.match(username):
        raise ValueError(_("username: lowercase letters, digits, . _ - (2-63 characters)"))
    if password is not None and len(password) < MIN_PASSWORD:
        raise ValueError(_("password must be at least {n} characters", n=MIN_PASSWORD))
    if role is not None and role not in ROLES:
        raise ValueError(_("role: {roles}", roles=", ".join(ROLES)))


def create_user(username: str, password: str, role: str) -> None:
    validate(username, password, role)
    with catalog.connect() as conn:
        exists = conn.execute("SELECT 1 FROM users WHERE username = %s", (username,)).fetchone()
        if exists:
            raise ValueError(_("user already exists: {username}", username=username))
        conn.execute("INSERT INTO users (username, password_hash, role) VALUES (%s, %s, %s)",
                     (username, hash_password(password), role))


def update_user(username: str, *, password: str | None = None, role: str | None = None,
                active: bool | None = None) -> None:
    validate(password=password, role=role)
    with catalog.connect() as conn, conn.transaction():
        row = conn.execute("SELECT 1 FROM users WHERE username = %s", (username,)).fetchone()
        if not row:
            raise KeyError(_("no such user: {username}", username=username))
        if password is not None:
            conn.execute("UPDATE users SET password_hash = %s WHERE username = %s",
                         (hash_password(password), username))
            conn.execute("DELETE FROM sessions WHERE username = %s", (username,))
        if role is not None:
            conn.execute("UPDATE users SET role = %s WHERE username = %s", (role, username))
        if active is not None:
            conn.execute("UPDATE users SET active = %s WHERE username = %s", (active, username))
            if not active:
                conn.execute("DELETE FROM sessions WHERE username = %s", (username,))


def list_users() -> list[dict]:
    with catalog.connect() as conn:
        return conn.execute(
            "SELECT username, role, active, created_at, last_login_at FROM users ORDER BY username"
        ).fetchall()


def count_admins() -> int:
    with catalog.connect() as conn:
        return conn.execute(
            "SELECT count(*) AS n FROM users WHERE role = 'admin' AND active"
        ).fetchone()["n"]


def authenticate(username: str, password: str) -> dict | None:
    with catalog.connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = %s", (username,)).fetchone()
    if not row or not row["active"]:
        check_password(password, _DUMMY_HASH)
        return None
    if not check_password(password, row["password_hash"]):
        return None
    return {"username": row["username"], "role": row["role"]}


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(username: str) -> str:
    token = secrets.token_urlsafe(32)
    expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=SESSION_HOURS)
    with catalog.connect() as conn, conn.transaction():
        conn.execute("DELETE FROM sessions WHERE expires_at < now()")
        conn.execute("INSERT INTO sessions (token_hash, username, expires_at) VALUES (%s, %s, %s)",
                     (_token_hash(token), username, expires))
        conn.execute("UPDATE users SET last_login_at = now() WHERE username = %s", (username,))
    return token


def session_user(token: str) -> dict | None:
    with catalog.connect() as conn:
        return conn.execute(
            """
            SELECT u.username, u.role FROM sessions s JOIN users u USING (username)
             WHERE s.token_hash = %s AND s.expires_at > now() AND u.active
            """,
            (_token_hash(token),),
        ).fetchone()


def delete_session(token: str) -> None:
    with catalog.connect() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash = %s", (_token_hash(token),))
