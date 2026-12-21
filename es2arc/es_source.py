"""Elasticsearch 8.x okuma: bir günlük veriyi point-in-time + search_after ile sayfalar."""

from __future__ import annotations

import datetime as dt
import logging
import queue
import threading
import time
from typing import Iterator

import orjson
from elasticsearch import ApiError, Elasticsearch
from elasticsearch.serializer import JsonSerializer

from .config import SourceConfig

log = logging.getLogger(__name__)

# Son çözülen ES yanıtının ham boyutu (bayt). Yanıtı okuyan iş parçacığına özeldir: dilim okuması
# kendi iş parçacığında sırayla istek atar, sayfa boyutunu buna göre ayarlar (Pacer.observe).
_resp = threading.local()


def last_response_bytes() -> int | None:
    return getattr(_resp, "nbytes", None)


class OrjsonSerializer(JsonSerializer):
    """ES yanıtlarını orjson ile çözer: büyük dokümanlarda standart json'dan ~3-5 kat hızlı."""

    def json_loads(self, data: bytes):
        _resp.nbytes = len(data)
        return orjson.loads(data)

    def json_dumps(self, data) -> bytes:
        try:
            return orjson.dumps(data, default=self.default)
        except TypeError:
            return super().json_dumps(data)


def make_client(source: SourceConfig) -> Elasticsearch:
    auth = source.auth
    return connect_es(source.url, verify_certs=source.verify_certs, ca_certs=source.ca_certs,
                      basic=(auth.username, auth.password()) if auth.type == "basic" else None,
                      api_key=auth.api_key() if auth.type == "api_key" else None)


def connect_es(url: str, *, verify_certs: bool = True, ca_certs: str | None = None,
               basic: tuple[str | None, str | None] | None = None, api_key: str | None = None,
               request_timeout: int = 120, max_retries: int = 5) -> Elasticsearch:
    kwargs: dict = dict(
        serializer=OrjsonSerializer(),
        request_timeout=request_timeout,
        retry_on_timeout=True,
        max_retries=max_retries,
        verify_certs=verify_certs,
    )
    if not verify_certs:
        kwargs["ssl_show_warn"] = False
    if ca_certs:
        kwargs["ca_certs"] = ca_certs
    if basic:
        kwargs["basic_auth"] = basic
    elif api_key:
        kwargs["api_key"] = api_key
    return Elasticsearch(url, **kwargs)


def day_window(day: dt.date) -> tuple[dt.datetime, dt.datetime]:
    """Gün sınırları UTC'dir: [gün 00:00Z, ertesi gün 00:00Z)."""
    start = dt.datetime.combine(day, dt.time.min, tzinfo=dt.timezone.utc)
    return start, start + dt.timedelta(days=1)


def day_query(source: SourceConfig, day: dt.date,
              window: tuple[dt.datetime, dt.datetime] | None = None) -> dict:
    """Günün (ya da günün bir zaman penceresinin) sorgusu: [start, end)."""
    start, end = window or day_window(day)
    return {
        "range": {
            source.timestamp_field: {
                "gte": start.isoformat().replace("+00:00", "Z"),
                "lt": end.isoformat().replace("+00:00", "Z"),
                "format": "strict_date_optional_time",
            }
        }
    }


class IncompleteResultError(RuntimeError):
    """ES bazı shard'lardan yanıt alamadı; sonuç eksik olabilir."""


def agg(resp: dict, name: str) -> dict:
    """Yanıttaki `name` toplaması. Desene uyan indeks yoksa ES `aggregations` alanını hiç
    göndermez; o durumda boş sözlük döner ("veri yok"), KeyError değil."""
    return (resp.get("aggregations") or {}).get(name) or {}


def _check_shards(resp: dict, what: str) -> None:
    # ES varsayılan olarak ulaşılamayan shard'ları sessizce atlar (ör. yeniden başlatma sırasında
    # count=0 döner). Arşivde bu, dolu bir günün "boş" sayılması demektir; o yüzden hata sayılır.
    shards = resp.get("_shards") or {}
    if shards.get("failed"):
        reasons = {f.get("reason", {}).get("type", "?") for f in shards.get("failures", [])}
        raise IncompleteResultError(
            f"{what}: {shards['failed']}/{shards.get('total')} shard yanıt vermedi ({', '.join(sorted(reasons))})")


def count_day(es: Elasticsearch, source: SourceConfig, day: dt.date) -> int:
    resp = es.count(index=source.indices, query=day_query(source, day))
    _check_shards(resp, "count")
    return int(resp["count"])


def estimate_es_bytes(es: Elasticsearch, source: SourceConfig, day: dt.date) -> int | None:
    """Günün ES'te (birincil shard'larda) kapladığı yerin tahmini.

    Günün kayıtlarının bulunduğu her indeks için: o gündeki kayıt sayısı × indeksin ortalama belge
    boyutu. Desenin geneli değil, ilgili indeksler kullanılır (eski indekslerde belgeler çok farklı
    boyutta olabiliyor).
    """
    try:
        resp = es.search(index=source.indices, size=0, track_total_hits=False, query=day_query(source, day),
                         aggs={"i": {"terms": {"field": "_index", "size": 100}}})
        per_index = {b["key"]: b["doc_count"] for b in agg(resp, "i").get("buckets", [])}
        if not per_index:
            return 0
        rows = es.cat.indices(index=",".join(per_index), h="index,docs.count,pri.store.size",
                              bytes="b", format="json")
        total = 0
        for r in rows:
            docs = int(r.get("docs.count") or 0)
            size = int(r.get("pri.store.size") or 0)
            if docs:
                total += per_index.get(r["index"], 0) * size / docs
        return int(total)
    except Exception as exc:  # tahmin; alınamazsa aktarımı etkilemez
        log.warning("ES boyut tahmini alınamadı: %s", exc)
        return None


def hourly_counts(es: Elasticsearch, source: SourceConfig, day: dt.date) -> list[int]:
    """Günün 24 saatlik kayıt sayıları (paralel okumada günü dengeli bölmek için)."""
    resp = es.search(
        index=source.indices, size=0, track_total_hits=False, query=day_query(source, day),
        aggs={"h": {"date_histogram": {"field": source.timestamp_field, "fixed_interval": "1h",
                                       "time_zone": "UTC", "min_doc_count": 0}}},
    )
    _check_shards(resp, "hourly_counts")
    counts = [0] * 24
    for b in agg(resp, "h").get("buckets", []):
        hour = dt.datetime.fromisoformat(b["key_as_string"].replace("Z", "+00:00")).hour
        counts[hour] += b["doc_count"]
    return counts


def split_day(day: dt.date, counts: list[int], parts: int) -> list[tuple[dt.datetime, dt.datetime]]:
    """Günü kayıt sayısı yaklaşık eşit, ardışık ve günü tam kapsayan en fazla `parts` pencereye böler."""
    start, end = day_window(day)
    total = sum(counts)
    if parts <= 1 or total == 0:
        return [(start, end)]
    bounds, acc, target = [], 0, total / parts
    for hour in range(23):
        acc += counts[hour]
        if acc >= target * (len(bounds) + 1) and len(bounds) < parts - 1:
            bounds.append(hour + 1)
    edges = [start] + [start + dt.timedelta(hours=h) for h in bounds] + [end]
    return [(a, b) for a, b in zip(edges, edges[1:]) if a < b]


def daily_counts(es: Elasticsearch, source: SourceConfig, first: dt.date, last: dt.date) -> dict[dt.date, int]:
    """[first, last] günlerinin ES'teki kayıt sayıları (UTC gün; tek hafif toplama sorgusu)."""
    start, _ = day_window(first)
    _, end = day_window(last)
    resp = es.search(
        index=source.indices, size=0, track_total_hits=False,
        query={"range": {source.timestamp_field: {"gte": start.isoformat(), "lt": end.isoformat()}}},
        aggs={"d": {"date_histogram": {"field": source.timestamp_field, "calendar_interval": "day",
                                       "time_zone": "UTC", "min_doc_count": 1}}},
    )
    _check_shards(resp, "daily_counts")
    return {dt.date.fromisoformat(b["key_as_string"][:10]): b["doc_count"]
            for b in agg(resp, "d").get("buckets", [])}


def oldest_day(es: Elasticsearch, source: SourceConfig) -> dt.date | None:
    """Kaynağın ES'teki en eski kaydının günü (UTC). Veri yoksa None."""
    resp = es.search(index=source.indices, size=0, track_total_hits=False,
                     aggs={"mn": {"min": {"field": source.timestamp_field}}})
    _check_shards(resp, "oldest_day")
    v = agg(resp, "mn").get("value")
    return dt.datetime.fromtimestamp(v / 1000, dt.timezone.utc).date() if v is not None else None


class Pacer:
    """ES'ten okuma hızı. 429 (yük altında) gelince yavaşlar: paket yarıya iner (en az 100),
    istekler arası bekleme ikiye katlanır (en az 0,2 sn, en çok 5 sn). Art arda `RECOVER_AFTER`
    başarılı istekten sonra bir adım geri hızlanır; ES'in anlık sıkışması (heap circuit breaker)
    günün geri kalanını saatlerce yavaş okumaya mahkûm etmez.
    """

    MIN_BATCH = 100
    MAX_THROTTLE_MS = 5000
    RECOVER_AFTER = 50
    DEFAULT_PAGE_MB = 128
    GROW_AFTER = 10  # bayt sınırıyla küçüldükten sonra büyümek için art arda sığan sayfa sayısı

    def __init__(self, source: SourceConfig):
        self.base_batch = self.batch_size = source.batch_size
        self.base_throttle = self.throttle_ms = source.throttle_ms
        self.slowdowns = 0
        self.speedups = 0
        self._streak = 0
        # Sayfa bayt sınırı: satır sayısı yetmiyor. Yan yana duran onlarca-yüzlerce MB'lık belgeler
        # 100'lük sayfayı GB'larca yapabiliyor; dilim süreci bellek sınırını aşıp ölüyordu.
        self.page_bytes = max(1, int(float(getattr(source, "max_page_mb", self.DEFAULT_PAGE_MB)) * 1024 * 1024))
        self.byte_limit: int | None = None  # None: sayfa yalnız batch_size ile sınırlı
        self.byte_shrinks = 0
        self.largest_page = 0
        self._fits = 0

    def size(self) -> int:
        """İstenecek sayfa boyu: 429 kısması (batch_size) ve bayt sınırının küçüğü."""
        return self.batch_size if self.byte_limit is None else max(1, min(self.batch_size, self.byte_limit))

    def observe(self, n: int, nbytes: int | None) -> None:
        """Gelen sayfanın boyutuna göre sonraki sayfanın satır sayısını ayarlar.

        Sınırı aşan sayfadan sonra boy hemen küçülür (en az yarıya, tek belgeye kadar). Büyüme
        yavaştır: art arda `GROW_AFTER` sayfa sığınca iki katına çıkar. Dev belgeler kümeler halinde
        saatlere yayılabiliyor; hızlı büyüyen sayfa bir sonraki kümeye tam boyla girip yüzlerce MB
        oluyordu.
        """
        if not n or not nbytes:
            return
        self.largest_page = max(self.largest_page, nbytes)
        cur = self.size()
        fit = max(1, int(self.page_bytes * n // nbytes))  # ortalama belge boyuna göre sığan
        if nbytes > self.page_bytes:
            self._fits = 0
            new = max(1, min(cur // 2, fit))
            if new < cur:
                self.byte_shrinks += 1
                if self.byte_shrinks == 1 or new == 1:
                    log.warning("büyük sayfa (%d MB, %d belge): sayfa boyu %d -> %d",
                                nbytes >> 20, n, cur, new)
        else:
            self._fits += 1
            if self.byte_limit is None or self._fits < self.GROW_AFTER:
                return
            self._fits = 0
            new = min(cur * 2, max(cur, fit))
        self.byte_limit = None if new >= self.batch_size else new

    def slow_down(self) -> None:
        self.slowdowns += 1
        self._streak = 0
        self.batch_size = max(self.MIN_BATCH, self.batch_size // 2)
        self.throttle_ms = min(self.MAX_THROTTLE_MS, max(200, self.throttle_ms * 2))
        log.warning("ES yük altında (429): yavaşlanıyor -> paket %d, bekleme %d ms",
                    self.batch_size, self.throttle_ms)

    def ok(self) -> None:
        """Başarılı istek; yavaşlamışsa yeterince sakin geçen süreden sonra bir adım hızlanır."""
        if self.batch_size >= self.base_batch and self.throttle_ms <= self.base_throttle:
            return
        self._streak += 1
        if self._streak < self.RECOVER_AFTER:
            return
        self._streak = 0
        self.speedups += 1
        self.batch_size = min(self.base_batch, self.batch_size * 2)
        throttle = self.throttle_ms // 2
        self.throttle_ms = self.base_throttle if throttle < 200 else max(self.base_throttle, throttle)
        log.warning("ES sakin: hızlanıyor -> paket %d, bekleme %d ms", self.batch_size, self.throttle_ms)

    def pause(self) -> None:
        if self.throttle_ms:
            time.sleep(self.throttle_ms / 1000)


def _search_with_backoff(es: Elasticsearch, body: dict, source: SourceConfig,
                         pacer: Pacer | None = None) -> dict:
    """ES yük altındaysa (429 circuit breaker / too many requests) yavaşlayıp artan aralıklarla
    yeniden dener: 2s, 4s, 8s ... en fazla 120s. Hata hemen tekrar denenmez.
    """
    delay = 2.0
    for attempt in range(1, source.max_retries + 1):
        try:
            resp = es.search(**body)
            if pacer is not None:
                pacer.ok()
            return resp
        except ApiError as exc:
            if exc.meta.status != 429 or attempt == source.max_retries:
                raise
            if pacer is not None:
                pacer.slow_down()
                body["size"] = pacer.size()
            log.warning("429: %.0fs sonra yeniden denenecek (%d/%d)", delay, attempt, source.max_retries)
            time.sleep(delay)
            delay = min(delay * 2, 120)
    raise AssertionError("unreachable")


MAX_PIT_INDICES = 50  # indeks adları URL'de gider (ES sınırı 4 KB); fazlasında desen kullanılır


def day_indices(es: Elasticsearch, source: SourceConfig, day: dt.date) -> str:
    """Günün kayıtlarının bulunduğu indeksler (virgüllü); bulunamazsa ya da çok fazlaysa desen."""
    resp = es.search(index=source.indices, size=0, track_total_hits=False, query=day_query(source, day),
                     aggs={"i": {"terms": {"field": "_index", "size": MAX_PIT_INDICES + 1}}})
    _check_shards(resp, "day_indices")
    names = sorted(b["key"] for b in agg(resp, "i").get("buckets", []))
    joined = ",".join(names)
    return joined if names and len(names) <= MAX_PIT_INDICES and len(joined) <= 3000 else source.indices


def open_pit(es: Elasticsearch, source: SourceConfig, day: dt.date, keep_alive: str = "5m") -> str:
    """Yalnız günün indekslerini kapsayan PIT açar. Desenin tamamını kapsasaydı, okuma sürerken
    otomatik silinen arşivlenmiş bir indeks günün okumasını 503 ile düşürürdü (iş 52650). Günün
    kendi indeksi, gün doğrulanmadan silinmez (bkz. maintenance.py)."""
    return es.open_point_in_time(index=day_indices(es, source, day), keep_alive=keep_alive)["id"]


def close_pit(es: Elasticsearch, pit_id: str) -> None:
    try:
        es.close_point_in_time(id=pit_id)
    except Exception:  # PIT zaten süresi dolmuş olabilir; keep_alive sonunda ES kendisi kapatır
        pass


STEP_MIN = dt.timedelta(minutes=1)
STEP_MAX = dt.timedelta(hours=1)
STEP_PAGES = 100  # bir aralıkta bu kadar sayfa okununca aralık, kalınan yerden daraltılır


def iter_day_batches(es: Elasticsearch, source: SourceConfig, day: dt.date,
                     keep_alive: str = "5m", pacer: Pacer | None = None, *,
                     pit_id: str | None = None,
                     window: tuple[dt.datetime, dt.datetime] | None = None) -> Iterator[list[dict]]:
    """Günün dokümanlarını zaman sırasıyla, `batch_size`'lık listeler halinde verir.

    PIT, okuma boyunca tutarlı bir görüntü sağlar; `_shard_doc` ile sıralama eşit
    zaman damgalı dokümanlarda tekrar / atlama olmamasını garanti eder.

    Pencere, ardışık kısa zaman aralıklarıyla okunur. Tek sorguda search_after ile ilerlemek, ES'e
    her sayfada önceden okunanları yeniden taratıyordu: 110M kayıtlık günde sayfa süresi 0,25 sn'den
    6 sn'ye çıkıyordu. Aralık seyrek saatlerde uzar, yoğun saatlerde kısalır.
    """
    pacer = pacer or Pacer(source)
    own_pit = pit_id is None
    if own_pit:
        pit_id = open_pit(es, source, day, keep_alive)
    try:
        # numeric_type=date: date_nanos alanlarında da sıralama değeri epoch ms olur.
        sort = [
            {source.timestamp_field: {"order": "asc", "numeric_type": "date"}},
            {"_shard_doc": "asc"},
        ]
        lo, end = window or day_window(day)
        step, search_after = STEP_MIN, None
        while lo < end:
            hi = min(lo + step, end)
            pages = 0
            while True:
                body: dict = dict(
                    size=pacer.size(),
                    query=day_query(source, day, (lo, hi)),
                    sort=sort,
                    pit={"id": pit_id, "keep_alive": keep_alive},
                    track_total_hits=False,
                    allow_partial_search_results=False,
                )
                if search_after is not None:
                    body["search_after"] = search_after
                _resp.nbytes = None
                resp = _search_with_backoff(es, body, source, pacer)
                _check_shards(resp, "search")
                pit_id = resp.get("pit_id", pit_id)
                hits = resp["hits"]["hits"]
                pacer.observe(len(hits), last_response_bytes())
                if hits:
                    yield hits
                    search_after = hits[-1]["sort"]
                    pages += 1
                    pacer.pause()
                if len(hits) < body["size"]:  # aralık bitti (429'da size küçülür; gönderilen esas)
                    lo, search_after = hi, None
                    if pages <= 1:
                        step = min(step * 4, STEP_MAX)
                    break
                if pages >= STEP_PAGES and step > STEP_MIN:
                    # Yoğun saate girildi: kalınan andan daha kısa aralıkla sürer. O ana ait okunmuş
                    # kayıtları search_after eler.
                    lo = dt.datetime.fromtimestamp(search_after[0] // 1000, dt.timezone.utc) \
                        + dt.timedelta(milliseconds=search_after[0] % 1000)
                    step = max(step / 4, STEP_MIN)
                    break
    finally:
        if own_pit:
            close_pit(es, pit_id)


def prefetch(it: Iterator, depth: int = 2) -> Iterator:
    """`it`'i arka plan iş parçacığında ilerletir: ES'ten sonraki sayfa beklenirken öncekisi işlenir."""
    q: queue.Queue = queue.Queue(maxsize=depth)
    done = object()
    stop = threading.Event()

    def run() -> None:
        try:
            for item in it:
                while not stop.is_set():
                    try:
                        q.put(("item", item), timeout=0.5)
                        break
                    except queue.Full:
                        continue
                if stop.is_set():
                    return
            q.put(("end", done))
        except BaseException as exc:  # hata ana iş parçacığında yeniden yükseltilir
            q.put(("error", exc))

    t = threading.Thread(target=run, name="es-prefetch", daemon=True)
    t.start()
    try:
        while True:
            kind, value = q.get()
            if kind == "item":
                yield value
            elif kind == "error":
                raise value
            else:
                return
    finally:
        stop.set()
