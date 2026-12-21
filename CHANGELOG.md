# Changelog

## 0.1.0 — first public release

- Export Elasticsearch 8.x days to Parquet + ZSTD on S3/MinIO with per-day manifests and SHA-256.
- Verification (counts, sizes, Parquet row counts, weekly deep verification).
- Scheduler with time windows, business-hours slice limits and 429 back-off.
- Byte-limited read pages for very large documents.
- Embedded document (blob) notes, recompaction, S3 Object Lock (WORM).
- Index maintenance with safe per-index deletion; restore back to Elasticsearch.
- Web UI (English/Turkish): overview, search, archive calendar, jobs, audit log, setup wizard, users.
