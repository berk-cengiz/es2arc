"""Tenant / kaynak / depolama tanımları.

Gizli bilgiler modelde tutulmaz; yalnızca ortam değişkeni adları (*_env) tutulur
ve değerler kullanım anında çözülür.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator

from .profiles import CORE_FIELDS

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")


def resolve_env(name: str | None) -> str | None:
    if not name:
        return None
    value = os.environ.get(name)
    if value is None:
        raise RuntimeError(f"Ortam değişkeni tanımlı değil: {name}")
    return value


def database_url() -> str:
    url = os.environ.get("ES2ARC_DATABASE_URL")
    if not url:
        raise RuntimeError("ES2ARC_DATABASE_URL tanımlı değil (bkz. .env.example)")
    return url


class AuthConfig(BaseModel):
    type: Literal["none", "basic", "api_key"] = "none"
    username: str | None = None
    password_env: str | None = None
    api_key_env: str | None = None
    # Arayüzden girilen şifre / API anahtarı: katalogda şifreli kaydın adı (bkz. es2arc/secrets.py).
    # Doluysa *_env yerine bu kullanılır.
    password_secret: str | None = None
    api_key_secret: str | None = None

    def password(self) -> str | None:
        if self.password_secret:
            from .secrets import get
            return get(self.password_secret)
        return resolve_env(self.password_env)

    def api_key(self) -> str | None:
        if self.api_key_secret:
            from .secrets import get
            return get(self.api_key_secret)
        return resolve_env(self.api_key_env)


class RestoreTarget(BaseModel):
    """Arşivden geri yazmada seçilebilen başka bir ES (kaynağın kendi ES'i her zaman seçilebilir)."""
    name: str
    url: str
    auth: AuthConfig = Field(default_factory=AuthConfig)
    verify_certs: bool = True
    ca_certs: str | None = None

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str) -> str:
        if not ID_RE.match(v):
            raise ValueError(f"geçersiz hedef adı: {v!r} (küçük harf, rakam, tire)")
        return v


class BlobPolicy(BaseModel):
    """Loglara gömülü base64/hex belgelerin nasıl saklanacağı (bkz. es2arc/blobs.py)."""
    mode: Literal["note", "keep"] = "note"
    # Nota çevirme ne zaman: recompact (önerilen; aktarım ~%20 hızlı, arşiv sıkıştırmaya kadar
    # geçici olarak büyük) ya da export (aktarım sırasında).
    when: Literal["export", "recompact"] = "recompact"
    # mode=note iken yine de olduğu gibi saklanacak türler, ör. [pdf, zip]
    keep_kinds: list[str] = Field(default_factory=list)
    min_length: int = Field(default=200, ge=64)


class ScheduleConfig(BaseModel):
    """Gece otomatik arşivleme. Pencere içinde önce dün, kalan sürede ES'teki eski günler
    (en eskiden başlayarak) aktarılır; aynı ES'ten aynı anda tek aktarım yapılır."""
    enabled: bool = False
    window_start: str = "01:00"
    window_end: str = "06:00"
    timezone: str = "Europe/Istanbul"
    # Cumartesi-pazar için ayrı pencere (ör. 00:00-23:59 ile ilk geçiş hızlanır); boşsa hafta içi penceresi
    weekend_start: str | None = None
    weekend_end: str | None = None
    # Mesai saatleri (yalnız hafta içi): bu saatlerde başlayan aktarım ES'i yormamak için en fazla
    # `peak_slices` dilimle okur. Boşsa sınır yok.
    peak_start: str | None = None
    peak_end: str | None = None
    peak_slices: int = Field(default=1, ge=1, le=16)
    # İlk geçiş: yalnız son es_days günü değil, ES'te verisi olan EN ESKİ günden başlayarak her şeyi
    # arşivle (aday günler ES bakımı indeks kapsamından alınır; verisi olmayan günler atlanır)
    backfill_all: bool = False
    # Her pazar penceresinde arşivden rastgele günlerin SHA-256 ile derin doğrulaması
    weekly_deep_verify: bool = True
    deep_verify_sample: int = Field(default=7, ge=1, le=60)

    @field_validator("window_start", "window_end", "weekend_start", "weekend_end", "peak_start", "peak_end")
    @classmethod
    def _hhmm(cls, v: str | None) -> str | None:
        if v in (None, ""):
            return None
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v):
            raise ValueError(f"saat SS:DD biçiminde olmalı: {v!r}")
        return v

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        from zoneinfo import ZoneInfo
        ZoneInfo(v)
        return v


class MaintenanceConfig(BaseModel):
    """ES bakımı: arşivlenip doğrulanmış (ve WORM açıksa kilitlenmiş) indekslerin ES'ten silinmesi."""
    auto_delete: bool = False
    # Silinebilir hale gelen indeks, son gününün doğrulanmasından bu kadar gün sonra otomatik silinir
    grace_days: int = Field(default=7, ge=0, le=365)


class SourceConfig(BaseModel):
    name: str
    url: str
    auth: AuthConfig = Field(default_factory=AuthConfig)
    indices: str
    timestamp_field: str = "@timestamp"
    profile: str = "ecs"
    # Profildeki alan eşlemesini kaynağa özel ezmek için: {core_kolon: [es_alan_yolu, ...]}
    fields: dict[str, list[str]] = Field(default_factory=dict)
    verify_certs: bool = True
    ca_certs: str | None = None
    batch_size: int = 5000
    # Üretim ES'ini korumak için: istekler arası bekleme ve 429'da yeniden deneme sayısı
    throttle_ms: int = 0
    max_retries: int = 8
    # ES'ten okunan bir sayfanın en fazla yaklaşık boyutu (MB). Büyük belgelerde sayfa satır sayısı
    # kendiliğinden küçülür (tek belgeye kadar); dilim belleği belge boyundan bağımsız kalır.
    max_page_mb: int = Field(default=128, ge=8, le=4096)
    rows_per_file: int = 500_000
    # Büyük dokümanlarda belleği sınırlar: tampon (sıkıştırılmamış) bu boyuta ulaşınca dosya yazılır.
    max_file_mb: int = 512
    blobs: BlobPolicy = Field(default_factory=BlobPolicy)
    # Aktarımda ES'ten aynı anda kaç dilim okunur (her dilim ayrı süreç/CPU). ES'e eşzamanlı
    # istek sayısı da bu kadar olur; 429 gelirse her dilim kendi başına yavaşlar.
    parallel_slices: int = Field(default=1, ge=1, le=16)
    # Yeniden sıkıştırma seviyesi. Ölçüm (belgeler nota çevrilmiş dosya): 12 -> 19 yalnız ~%10 küçültür
    # ama ~8 kat CPU harcar; boyut kazancının asıl kaynağı belge notudur.
    recompact_level: int = Field(default=12, ge=1, le=22)
    # Yeniden sıkıştırmada aynı anda işlenen dosya sayısı (her biri ayrı süreç, ~1,5 GB bellek).
    # 8 vCPU'da 6: aktarım worker'ına ve ES'e 2 çekirdek kalır.
    recompact_workers: int = Field(default=6, ge=1, le=16)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    maintenance: MaintenanceConfig = Field(default_factory=MaintenanceConfig)
    # Dosya içi sıralama. Sık aranan kolonlar önce gelirse Parquet min/max ile atlama iyileşir;
    # benzer satırları yan yana getiren kolonlar (ör. url) ise sıkıştırmayı artırır.
    sort_by: list[str] = Field(default_factory=lambda: ["src_ip", "user", "ts"])
    # Arşivden geri yazma için kaynağın kendi ES'i dışındaki hedefler
    restore_targets: list[RestoreTarget] = Field(default_factory=list)

    @field_validator("sort_by")
    @classmethod
    def _valid_sort(cls, v: list[str]) -> list[str]:
        allowed = {"ts", "es_index", *CORE_FIELDS}
        bad = [c for c in v if c not in allowed]
        if bad or not v:
            raise ValueError(f"geçersiz sort_by kolonu: {bad} (izinli: {sorted(allowed)})")
        return v

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str) -> str:
        if not ID_RE.match(v):
            raise ValueError(f"geçersiz kaynak adı: {v!r} (küçük harf, rakam, tire)")
        return v


class StorageConfig(BaseModel):
    endpoint: str | None = None  # None/boş => AWS S3
    region: str = "us-east-1"
    bucket: str
    prefix: str = ""
    access_key_env: str | None = None
    secret_key_env: str | None = None

    def credentials(self) -> tuple[str | None, str | None]:
        return resolve_env(self.access_key_env), resolve_env(self.secret_key_env)

    def base_path(self) -> str:
        """`bucket/prefix` (sonunda / yok)."""
        prefix = self.prefix.strip("/")
        return f"{self.bucket}/{prefix}" if prefix else self.bucket


class RetentionConfig(BaseModel):
    es_days: int = 90
    # ES bu veriyi es_days sonunda siliyor mu (ILM)? Hayırsa "silinmek üzere" uyarısı hesaplanmaz.
    es_deletes: bool = True
    archive_years: int = 5
    # Süresi dolan günler (gün + archive_years + 30 gün) arşivden otomatik silinsin mi (bkz. expire.py)
    delete_expired: bool = True
    # WORM (S3 Object Lock): recompact'tan sonra her gün `archive_years` boyunca kilitlenir.
    # governance: yetkili yönetici kaldırabilir; compliance: kimse kaldıramaz (süre dolana dek).
    lock: Literal["none", "governance", "compliance"] = "none"


class TenantConfig(BaseModel):
    id: str
    name: str
    storage: StorageConfig
    retention: RetentionConfig = Field(default_factory=RetentionConfig)
    sources: list[SourceConfig] = Field(default_factory=list)
    # Serbest metin not (sorumlu kişi, bağlam, yapılacaklar vb.); arşivlemeyi etkilemez
    notes: str = Field(default="", max_length=10_000)

    @field_validator("id")
    @classmethod
    def _valid_id(cls, v: str) -> str:
        if not ID_RE.match(v):
            raise ValueError(f"geçersiz tenant id: {v!r} (küçük harf, rakam, tire)")
        return v

    def source(self, name: str) -> SourceConfig:
        for s in self.sources:
            if s.name == name:
                return s
        raise KeyError(f"{self.id} tenant'ında kaynak yok: {name}")


def load_tenants_file(path: str | Path) -> list[TenantConfig]:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return [TenantConfig.model_validate(t) for t in data.get("tenants", [])]
