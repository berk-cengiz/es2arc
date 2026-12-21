"""Loglara gömülü base64/hex belgeleri (resim, PDF, ZIP, imza...) kısa bir nota çevirir.

Not biçimi:  {{blob:<sha256>:<bayt>:<tür>}}
  sha256 : çözülmüş içeriğin (dosyanın kendisinin) SHA-256'sı; uygulama DB/MinIO'daki
           dosyayla eşleştirmek için kullanılır
  bayt   : çözülmüş içeriğin boyutu
  tür    : png, jpeg, gif, pdf, zip, der, html, bin...

Uzun alfanümerik bir dizinin gerçekten belge olup olmadığı ayrıca kontrol edilir (geçerli
base64/hex mi, '/' oranı makul mü); böylece uzun URL yolları gibi metinler nota çevrilmez.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

import orjson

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
    """Belge gibi görünüyorsa çözülmüş içeriği, görünmüyorsa None döner."""
    if len(text) % 2 == 0 and _HEX.issuperset(text):
        return bytes.fromhex(text)
    # Gerçek base64'te '/' ~1/64 oranında geçer; yol/URL'lerde çok daha sık.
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
        # Aynı belge bir günde defalarca tekrar ediyor; çözme+hash'i tekrar etmemek için.
        self._cache: dict[str, str | None] = {}

    def _replace(self, m: re.Match) -> str:
        text = m.group(0)
        if text in self._cache:
            note = self._cache[text]
        else:
            note = None
            data = _decode(text)
            if data is not None:
                kind = _kind(data)
                if kind not in self.keep_kinds:
                    note = "{{blob:%s:%d:%s}}" % (hashlib.sha256(data).hexdigest(), len(data), kind)
            if len(self._cache) > 512:
                self._cache.clear()
            self._cache[text] = note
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
        """dict/list içindeki tüm metinleri yerinde (yeni nesne döndürerek) işler."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {k: self.obj(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.obj(v) for v in value]
        return value

    def raw_json(self, raw: str | None) -> str | None:
        """`raw` kolonundaki JSON'u işler; belge yoksa metne dokunmaz."""
        if raw is None or not self.pattern.search(raw):
            return raw
        from .transform import dumps
        return dumps(self.obj(orjson.loads(raw)))
