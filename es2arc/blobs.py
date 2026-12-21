"""Turns base64/hex documents embedded in logs (images, PDF, ZIP, signatures...) into a short note.

Note format:  {{blob:<sha256>:<bytes>:<kind>}}
  sha256 : SHA-256 of the decoded content (the file itself); used to match it with the file
           in the application DB/MinIO
  bytes  : size of the decoded content
  kind   : png, jpeg, gif, pdf, zip, der, html, bin...

Whether a long alphanumeric string really is a document is checked separately (is it valid
base64/hex, is the '/' ratio reasonable); so texts like long URL paths are not turned into notes.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

import json

NOTE_RE = re.compile(r"\{\{blob:([0-9a-f]{64}):(\d+):([a-z0-9]+)\}\}")

_HEX = frozenset("0123456789abcdefABCDEF")
_MAGIC = [
    (b"\x89PNG", "png"),
    (b"\xff\xd8\xff", "jpeg"),
    (b"GIF8", "gif"),
    (b"%PDF", "pdf"),
    (b"PK\x03\x04", "zip"),
    (b"\x1f\x8b", "gzip"),
    (b"RIFF", "riff"),
    (b"\x30\x82", "der"),      # ASN.1 (imza, sertifika)
    (b"<?xml", "xml"),
]


def _kind(data: bytes) -> str:
    for magic, name in _MAGIC:
        if data.startswith(magic):
            return name
    head = data[:64].lstrip().lower()
    if head.startswith((b"<!doctype html", b"<html")):
        return "html"
    if head.startswith(b"<"):
        return "xml"
    return "bin"


def _decode(text: str) -> bytes | None:
    """Returns the decoded content if it looks like a document, otherwise None."""
    if len(text) % 2 == 0 and _HEX.issuperset(text):
        return bytes.fromhex(text)
    # In real base64 '/' occurs at a ~1/64 rate; in paths/URLs much more often.
    if text.count("/") * 16 > len(text):
        return None
    if len(text) % 4:
        return None
    try:
        return base64.b64decode(text, validate=True)
    except binascii.Error:
        return None


@dataclass
class BlobStats:
    noted: int = 0
    chars_removed: int = 0
    by_kind: dict[str, int] = field(default_factory=dict)

    def merge(self, other: "BlobStats") -> None:
        self.noted += other.noted
        self.chars_removed += other.chars_removed
        for k, v in other.by_kind.items():
            self.by_kind[k] = self.by_kind.get(k, 0) + v

    def to_dict(self) -> dict:
        return {"noted": self.noted, "chars_removed": self.chars_removed,
                "by_kind": dict(sorted(self.by_kind.items()))}


class BlobNoter:
    def __init__(self, *, keep_kinds: list[str] | None = None, min_length: int = 200):
        self.keep_kinds = set(keep_kinds or [])
        self.min_length = min_length
        self.pattern = re.compile(r"[A-Za-z0-9+/]{%d,}={0,2}" % min_length)
        self.stats = BlobStats()
        # The same document repeats many times in a day; avoids repeating decode+hash. Keyed by a
        # digest, so long payloads are not kept alive by the cache.
        self._cache: dict[bytes, str | None] = {}

    def _replace(self, m: re.Match) -> str:
        text = m.group(0)
        key = hashlib.blake2b(text.encode(), digest_size=16).digest()
        if key in self._cache:
            note = self._cache[key]
        else:
            note = None
            data = _decode(text)
            if data is not None:
                kind = _kind(data)
                if kind not in self.keep_kinds:
                    note = "{{blob:%s:%d:%s}}" % (hashlib.sha256(data).hexdigest(), len(data), kind)
            if len(self._cache) > 4096:
                self._cache.clear()
            self._cache[key] = note
        if note is None:
            return text
        self.stats.noted += 1
        self.stats.chars_removed += len(text) - len(note)
        kind = note.rsplit(":", 1)[1][:-2]
        self.stats.by_kind[kind] = self.stats.by_kind.get(kind, 0) + 1
        return note

    def text(self, value: str) -> str:
        if len(value) < self.min_length:
            return value
        return self.pattern.sub(self._replace, value)

    def obj(self, value: Any) -> Any:
        """Processes all strings inside a dict/list in place (by returning a new object)."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {k: self.obj(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.obj(v) for v in value]
        return value

    def raw_json(self, raw: str | None) -> str | None:
        """Processes the JSON in the `raw` column; leaves the text untouched if there is no document."""
        if raw is None or not self.pattern.search(raw):
            return raw
        from .transform import dumps
        return dumps(self.obj(json.loads(raw)))
