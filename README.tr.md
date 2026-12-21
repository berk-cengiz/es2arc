# es2arc

**Elasticsearch loglarını S3 uyumlu depolamaya Parquet + ZSTD olarak arşivler ve DuckDB ile aranabilir tutar.**

[English](README.md)

Yılların uygulama logunu Elasticsearch'te tutmak pahalıdır: hızlı disk, kopyalar, heap. Elastic'in
"frozen" katmanı ücretli lisans ister. es2arc biten her günü Elasticsearch'ten okur, MinIO / AWS S3'e
sıkıştırılmış Parquet dosyaları olarak yazar (isteğe bağlı WORM kilidiyle), kopyayı satır satır doğrular
ve arşivde web arayüzünden ya da CLI'dan DuckDB ile arama yaptırır. Günü arşivlenip doğrulanan indeks
Elasticsearch'ten silinebilir.

```
Elasticsearch ──export──► Parquet + ZSTD ──► S3 / MinIO: arc-<tenant>/source=<kaynak>/date=<gün>/
  (PIT + search_after,                              ├─ part-00000.parquet …
   hız sınırlı, dilimli)                            └─ _manifest.json  (sayılar + SHA-256)
PostgreSQL katalog: tenant'lar, kaynaklar, işler, dosyalar, denetim kaydı
Arama: DuckDB Parquet'i doğrudan S3'ten okur (web arayüzü, CLI, SQL)
```

## Ekran görüntüleri

| Genel bakış | Arama | Arşiv durumu |
|---|---|---|
| [![Genel bakış](docs/screenshots/overview.jpg)](docs/screenshots/overview.jpg) | [![Arama](docs/screenshots/search.jpg)](docs/screenshots/search.jpg) | [![Arşiv durumu](docs/screenshots/archive-status.jpg)](docs/screenshots/archive-status.jpg) |

## Özellikler

- **Kayıpsız arşiv.** Ortak alanlar tipli kolonlara, geri kalan her şey `raw` kolonunda JSON olarak durur.
  Her günün manifest'i alan eşlemesini, satır sayılarını ve her dosyanın SHA-256'sını yazar.
- **Silmeden önce doğrulama.** ES sayısı ile arşiv satırları, dosya boyutları, Parquet satır sayıları ve
  haftalık derin doğrulama (indirip SHA-256). İndeks yalnız içindeki her gün doğrulanınca (WORM açıksa
  kilitlenince) ve indeks bazında silinir.
- **Üretim ES'ine nazik.** Kısa zaman aralıklarında PIT + `search_after`, paralel dilimler, `429`/sigortada
  kendiliğinden yavaşlama, satırın yanında bayt ile de sınırlı sayfa (yüzlerce MB'lık belgeler belleği
  patlatmaz), mesai saatlerinde daha az dilim.
- **Küçük arşiv.** ZSTD, budamaya uygun sıralama (ör. IP ve kullanıcıya göre) ve gömülü base64/hex
  belgelerin (PDF, resim, ZIP…) SHA-256'lı kısa bir notla değiştirilmesi — genellikle en büyük kazanç.
- **Zamanlayıcı.** Her gece dünü, sonra ES'teki eski günleri arşivler; ES başına aynı anda tek aktarım;
  hafta içi / hafta sonu pencereleri.
- **WORM.** Tenant bazında S3 Object Lock (governance ya da compliance).
- **Web arayüzü** (React + FastAPI) ve sunucu mesajları Türkçe ve İngilizce (`ES2ARC_LANG=tr`): genel bakış, CSV indirmeli arama, arşiv takvimi,
  işler, denetim kaydı, indeks keşifli proje/kaynak sihirbazı, ES bakımı, kullanıcılar ve roller.
- **Geri yükleme**: arşivlenmiş günleri Elasticsearch'e geri yazma.
- **Çok projeli**: her projenin kendi bucket'ı, saklama süreleri ve ES'leri.

## Durum

Üretimde onlarca TB log arşivlemek için kullanılıyor. **Elasticsearch 8.x** (8.7, 8.17) ile denendi;
Elasticsearch 7 ve OpenSearch denenmedi. Katalog için PostgreSQL gerekir. Zamanlayıcı tek süreçtir.

## Hızlı başlangıç (yerel test ortamı)

Gereken: Docker, Python 3.11+ ([uv](https://docs.astral.sh/uv/) önerilir).

```bash
docker compose up -d --build --wait      # test ES (19200), MinIO (19000, konsol 19001), PostgreSQL (15432)
uv venv && uv pip install -e ".[dev]"
cp .env.example .env
cp config/tenants.example.yaml config/tenants.yaml
python scripts/seed_es.py --days 3 --per-day 50000   # iki tenant için sahte log: proja, projb

es2arc db init
es2arc tenant apply -f config/tenants.yaml
es2arc export -t proja -s prod-es --from <gün> --to <gün>
es2arc search -t proja --from <gün> --to <gün> --ip 10.1.2.3
```

Test yığını yalnız yerel kullanım içindir: ES güvenliksiz, parolalar basit. Portlar `127.0.0.1`'e açılır;
uzak bir Docker sunucusunda çalıştırmak için `.env` içinde `ES2ARC_BIND=0.0.0.0` verin. MinIO topluluk
imajı artık yayımlanmadığı için ilk çalıştırmada `docker/minio/Dockerfile` kaynaktan derlenir.

### Web arayüzü

```bash
es2arc user add admin --role admin       # ilk yönetici (şifre gizli sorulur)
es2arc web --port 8080                   # http://localhost:8080
es2arc worker                            # arayüzden başlatılan işleri çalıştırır (ayrı süreç)
es2arc scheduler                         # gece arşivleme
```

Hepsi Docker'da: `docker compose --profile app up -d --build` → http://localhost:18080. Konteynerlerin
kullandığı adresler (ES, MinIO) konteyner ağından erişilebilir olmalıdır (ör. `http://minio:9000`).

Arayüz geliştirme: `cd web && npm install && npm run dev` (5173, API'yi 8080'e yönlendirir).
`npm run build` çıktıyı `es2arc/web/static` içine koyar; `es2arc web` oradan sunar.

## Kavramlar

| Kavram | Açıklama |
|---|---|
| **Tenant** | Bir proje: kendi bucket'ı, saklama süreleri ve bir ya da daha fazla kaynağı. |
| **Kaynak (source)** | Bir ES cluster'ı + indeks deseni + zaman alanı + alan profili. |
| **Profil** | ES alanlarını çekirdek kolonlara eşler: `ecs`, `serilog`, `generic`; kaynakta `fields:` ile ezilir. |
| **İş (job)** | Bir (tenant, kaynak, gün). Durum: `running`, `verified`, `empty`, `failed`. |

Arşiv şeması: `ts, app, host, level, src_ip, user, action, url, status, trace_id, message, raw, es_index,
es_id` ve dizin yapısından gelen `source`, `date`. Günler **UTC**'dir. Satırlar kaynağın `sort_by` sırasına
dizilir (varsayılan `src_ip, user, ts`); IP / kullanıcı aramalarında ilgisiz satır grupları atlanır.

### Gömülü belgeler (blob politikası)

Varsayılan `blobs: {mode: note}` ile her gömülü base64/hex belge yerine şu not yazılır:

```
{{blob:<sha256>:<bayt>:<tür>}}      ör. {{blob:9f2c…e1:48213:pdf}}
```

`sha256` çözülmüş dosyanın hash'idir; "bu kişi hangi dosyayı indirdi" sorusu uygulamanın kendi deposundaki
dosyayla eşleştirilerek cevaplanır. Bazı türleri olduğu gibi saklamak için `keep_kinds: [pdf]`, hiç
dokunmamak için `mode: keep`. Not aktarımda (`when: export`) ya da sonra `recompact` ile
(`when: recompact`) yazılır.

### Yeniden sıkıştırma

`recompact` doğrulanmış günleri **ES'e dokunmadan** arşivden okuyup güncel blob politikası, sıralama ve
`recompact_level` ile yeniden yazar. Yeni dosyalar yazılıp satır sayıları tutmadan eskiler silinmez.
WORM kilidi recompact'tan sonra uygulanmalıdır.

## CLI

```bash
es2arc export    -t proja -s prod-es --from 2026-07-18 --to 2026-07-20   # doğrulanmış gün atlanır; --force yeniden yazar
es2arc recompact -t proja -s prod-es --from 2026-07-18 --to 2026-07-20 --workers 4
es2arc verify    -t proja -s prod-es --from 2026-07-18 --to 2026-07-20 --deep
es2arc jobs      -t proja
es2arc search    -t proja --from 2026-07-01 --to 2026-07-31 --user user007 --action delete
es2arc search    -t proja --from 2026-07-18 --to 2026-07-18 --where "status >= 500" --format csv -o hatalar.csv
es2arc sql       -t proja "SELECT src_ip, count(*) n FROM logs WHERE date = DATE '2026-07-18' GROUP BY 1 ORDER BY n DESC LIMIT 10"
```

Her arama `search_audit` tablosuna kaydedilir.

## Aktarım nasıl çalışır

1. İş `running` olarak açılır, günün hedef dizini temizlenir (yeniden çalıştırma güvenlidir).
2. `_count` ile beklenen kayıt sayısı alınır.
3. Yalnız günün indekslerini kapsayan PIT, kısa zaman aralıklarında `search_after` (`_shard_doc` ile)
   okunur; gerekirse paralel dilimlerle.
4. Satırlar Arrow tablolarında tamponlanır, Parquet (ZSTD, sayfa indeksi) olarak SHA-256 ile yazılır.
5. `_manifest.json` yazılır; ES sayısı ile arşiv satırları tutmalıdır.
6. Dosyalar, boyutlar ve Parquet satır sayıları kontrol edilir; gün `verified` olur.

Aktarım sırasında ES'ten silme yapılmaz; indeks silme ayrı ve açık bir adımdır. Önerilen düzen: es2arc
90. günde arşivlesin, ILM 120. günde silsin.

## Zamanlayıcı

`schedule.enabled: true` olan kaynaklarda `es2arc scheduler` ayarlı pencere içinde (varsayılan 01:00-06:00,
kaynağa özel saat dilimi, isteğe bağlı hafta sonu penceresi) aktarım kuyruğa alır:

1. Önce **dün**; sonra ES'te duran **en eski** arşivlenmemiş gün.
2. ES başına aynı anda tek aktarım; yakın zamanda hata veren gün hemen tekrar denenmez.
3. Aktarılan her gün yeniden sıkıştırılır, WORM açıksa kilitlenir.
4. Mesai saatlerinde (`peak_start`/`peak_end`) aktarım daha az dilimle okur.
5. `429` gelirse okuma yavaşlar ve kademeli toparlanır; manifest'e yazılır.

Süreçler ayrıdır: `es2arc worker --kinds export`, `es2arc worker --kinds recompact,lock,verify`,
`es2arc scheduler`. ILM'in 7 gün içinde sileceği ama arşivlenmemiş günler uyarı olarak görünür.

## ES bakımı

Silme her zaman **indeks bazında** yapılır (disk hemen boşalır; `_delete_by_query` yok). İndeks şu
koşullarda silinebilir: artık yazılmıyor, saklama süresi (`retention.es_days`) dolmuş, içindeki her gün
sayılar tutarak doğrulanmış ve WORM açıksa kilitli. **ES bakımı** ekranı bunları gösterir; silme indeks
adı yazılarak onaylanır ve hemen önce ES'ten yeniden kontrol edilir. `maintenance.auto_delete: true` ise
zamanlayıcı, son günü `grace_days` önce doğrulanmış indeksleri kendisi siler. PIT yalnız günün indekslerini
kapsadığı için başka indekslerin silinmesi çalışan aktarımı bozmaz.

## WORM

`retention.lock: governance | compliance` ile recompact sonrası her gün (dosyalar ve manifest)
`gün + archive_years` tarihine kadar kilitlenir; kilitli gün yeniden yazılamaz. Deneme için `governance`
(yetkili yönetici kaldırabilir), yasal saklama için `compliance` (kimse kaldıramaz). Bucket'larda sürümleme
açıktır; es2arc sildiği/yeniden yazdığı dosyaların eski sürümlerini de temizler. Object Lock yalnız bucket
oluşturulurken açılabilir.

## Güvenlik

- Şifre ve anahtarlar config dosyasında tutulmaz: `*_env` alanları ortam değişkeni adını gösterir.
  Arayüzden girilen şifreler katalogda AES-GCM ile şifreli saklanır.
- ES için okuma yetkili kullanıcı yeterlidir (`read`, `view_index_metadata`, PIT); ES bakımı ayrıca
  arşivlenen desenlerde `delete_index` ister.
- Arşivde kişisel veri vardır. `search_audit` kimin ne zaman ne aradığını tutar; kayıt ayrıntısını açmak
  da aramadır.
- Web: scrypt ile şifre özeti; oturum httpOnly + SameSite=Strict çerezde (12 saat), veritabanında yalnız
  özeti; veri değiştiren istekler `X-Requested-With: es2arc` ister; 5 hatalı girişte 5 dakika kilit;
  şifre değişince / hesap kapanınca oturumlar düşer.
- Web'de serbest SQL yoktur (DuckDB sunucu dosyalarını ve S3 anahtarlarını okuyabilirdi); `es2arc sql`
  yalnız CLI'dadır.
- Arayüzü HTTPS arkasında yayınlayın ve `ES2ARC_COOKIE_SECURE=1` verin.

Güvenlik açıklarını gizli bildirin: [SECURITY.md](SECURITY.md).

## Lisans

[Apache License 2.0](LICENSE)
