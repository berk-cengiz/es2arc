# es2arc

**Archive Elasticsearch logs to Parquet + ZSTD on S3-compatible storage, and keep them searchable with DuckDB.**

[Türkçe](README.tr.md)

Keeping years of application logs in Elasticsearch is expensive: hot disks, replicas, heap. Elastic's
frozen tier needs a paid license. es2arc takes another route: it reads each finished day out of
Elasticsearch, writes it as compressed Parquet files to MinIO / AWS S3 (optionally WORM-locked), verifies
the copy row by row, and lets you search the archive with DuckDB — from a web UI or the CLI. Once a day is
archived and verified, its Elasticsearch index can be deleted.

```
Elasticsearch ──export──► Parquet + ZSTD ──► S3 / MinIO: arc-<tenant>/source=<source>/date=<day>/
  (PIT + search_after,                              ├─ part-00000.parquet …
   throttled, sliced)                               └─ _manifest.json  (counts + SHA-256)
PostgreSQL catalog: tenants, sources, jobs, files, audit log
Search: DuckDB reads Parquet straight from S3 (web UI, CLI, SQL)
```

## Screenshots

| Overview | Search | Archive status |
|---|---|---|
| [![Overview](docs/screenshots/overview.jpg)](docs/screenshots/overview.jpg) | [![Search](docs/screenshots/search.jpg)](docs/screenshots/search.jpg) | [![Archive status](docs/screenshots/archive-status.jpg)](docs/screenshots/archive-status.jpg) |

## Features

- **Lossless archive.** Common fields go to typed columns; everything else stays as JSON in a `raw` column.
  Each day's manifest records the field mapping, row counts and SHA-256 of every file.
- **Verified before anything is deleted.** ES count vs. archive rows, file sizes, Parquet row counts, and a
  weekly deep verification (download + SHA-256). Index deletion is per index and only after every day in it
  is verified (and locked, if WORM is on).
- **Gentle on production clusters.** Point-in-time + `search_after` in short time windows, parallel slices,
  automatic slow-down on `429`/circuit breakers, page size limited by bytes as well as rows (documents of
  hundreds of MB do not blow up memory), fewer slices during business hours.
- **Small archives.** ZSTD, rows sorted for pruning (e.g. by IP and user), and embedded base64/hex documents
  (PDF, images, ZIP…) replaced by a short note with their SHA-256 — usually the biggest win.
- **Scheduler.** Archives yesterday every night, then works back through older days; one export per cluster
  at a time; time windows per weekday/weekend.
- **WORM.** S3 Object Lock (governance or compliance) per tenant.
- **Web UI** (React + FastAPI) and server messages in English and Turkish (`ES2ARC_LANG`): overview, search with CSV export, archive calendar,
  jobs, audit log, tenant/source setup wizard with index discovery, index maintenance, users and roles.
- **Restore** archived days back into Elasticsearch.
- **Multi-tenant**: several projects, each with its own bucket, retention and clusters.

## Status

es2arc is used in production to archive tens of terabytes of logs. It is tested with **Elasticsearch 8.x**
(8.7, 8.17). Elasticsearch 7 and OpenSearch are not tested. The catalog requires PostgreSQL. The
scheduler is a single process (no high availability).

## Quick start (local test environment)

Requires Docker and Python 3.11+ ([uv](https://docs.astral.sh/uv/) recommended).

```bash
docker compose up -d --build --wait      # test ES (19200), MinIO (19000, console 19001), PostgreSQL (15432)
uv venv && uv pip install -e ".[dev]"
cp .env.example .env
cp config/tenants.example.yaml config/tenants.yaml
python scripts/seed_es.py --days 3 --per-day 50000   # fake logs for two tenants: proja, projb

es2arc db init
es2arc tenant apply -f config/tenants.yaml
es2arc export -t proja -s prod-es --from <day> --to <day>
es2arc search -t proja --from <day> --to <day> --ip 10.1.2.3
```

The test stack is for local use only: Elasticsearch security is off and passwords are trivial. Ports
bind to `127.0.0.1`; set `ES2ARC_BIND=0.0.0.0` in `.env` to run it on a remote Docker host. The MinIO
community image is no longer published, so `docker/minio/Dockerfile` builds it from source on first
run (a few minutes).

### Web UI

```bash
es2arc user add admin --role admin       # first administrator (password is prompted)
es2arc web --port 8080                   # http://localhost:8080
es2arc worker                            # runs jobs started from the UI (separate process)
es2arc scheduler                         # nightly archiving
```

Or everything in Docker: `docker compose --profile app up -d --build` → http://localhost:18080.
Addresses the containers use (ES, MinIO) must be reachable from the container network
(e.g. `http://minio:9000`).

UI development: `cd web && npm install && npm run dev` (port 5173, proxies the API to 8080).
`npm run build` writes to `es2arc/web/static`, which `es2arc web` serves.

## Concepts

| Concept | Meaning |
|---|---|
| **Tenant** | A project: its own bucket, retention periods and one or more sources. |
| **Source** | An Elasticsearch cluster + index pattern + timestamp field + field profile. |
| **Profile** | Maps ES fields to core columns: `ecs`, `serilog`, `generic`; override per source with `fields:`. |
| **Job** | One (tenant, source, day). Status: `running`, `verified`, `empty`, `failed`. |

Archive schema: `ts, app, host, level, src_ip, user, action, url, status, trace_id, message, raw,
es_index, es_id`, plus `source` and `date` from the directory layout. Days are **UTC**. Rows are sorted
by the source's `sort_by` (default `src_ip, user, ts`) so IP/user searches skip unrelated row groups.

### Embedded documents (blob policy)

With the default `blobs: {mode: note}` every embedded base64/hex document is replaced by

```
{{blob:<sha256>:<bytes>:<kind>}}      e.g. {{blob:9f2c…e1:48213:pdf}}
```

`sha256` is the hash of the decoded file, so "which file did this user download?" can still be answered
by matching it against the application's own storage. Keep some kinds as they are with
`keep_kinds: [pdf]`, or everything with `mode: keep`. Notes are written during export
(`when: export`) or later by `recompact` (`when: recompact`).

### Recompaction

`recompact` rewrites verified days from the archive — without touching Elasticsearch — with the current
blob policy, sort order and `recompact_level`. Old files are deleted only after the new ones are written
and their row counts match. Apply WORM locks after recompaction.

## CLI

```bash
es2arc export    -t proja -s prod-es --from 2026-07-18 --to 2026-07-20   # verified days are skipped; --force rewrites
es2arc recompact -t proja -s prod-es --from 2026-07-18 --to 2026-07-20 --workers 4
es2arc verify    -t proja -s prod-es --from 2026-07-18 --to 2026-07-20 --deep
es2arc jobs      -t proja
es2arc search    -t proja --from 2026-07-01 --to 2026-07-31 --user user007 --action delete
es2arc search    -t proja --from 2026-07-18 --to 2026-07-18 --where "status >= 500" --format csv -o errors.csv
es2arc sql       -t proja "SELECT src_ip, count(*) n FROM logs WHERE date = DATE '2026-07-18' GROUP BY 1 ORDER BY n DESC LIMIT 10"
```

Every search is written to the `search_audit` table.

## How an export works

1. The job opens as `running`; the day's target directory is cleared (re-runs are safe).
2. `_count` gives the expected number of documents.
3. A point-in-time on the day's indices is read with `search_after` (`_shard_doc` tiebreaker) in short time
   windows, optionally in parallel slices.
4. Rows are buffered as Arrow tables and written as Parquet (ZSTD, page index) with SHA-256.
5. `_manifest.json` is written; ES count and archive rows must match.
6. Files, sizes and Parquet row counts are checked; the day becomes `verified`.

es2arc never deletes from Elasticsearch during export. Index deletion is a separate, explicit step
(see below). A sensible setup: archive at day 90, let ILM delete at day 120.

## Scheduler

For sources with `schedule.enabled: true`, `es2arc scheduler` queues exports inside the configured
window (default 01:00–06:00, per-source timezone, optional weekend window):

1. First **yesterday**; then the **oldest** unarchived day still in Elasticsearch.
2. One export per cluster at a time; a day that failed recently is not retried immediately.
3. Each exported day is recompacted and, with WORM, locked.
4. During business hours (`peak_start`/`peak_end`) exports use fewer slices.
5. On `429` reads slow down and recover gradually; the manifest records it.

Run separate processes: `es2arc worker --kinds export`, `es2arc worker --kinds recompact,lock,verify`,
`es2arc scheduler`. Days that ILM will delete within 7 days but are not archived yet show up as alerts.

## Index maintenance

Deletion is always **per index** (disk space is freed at once; no `_delete_by_query`). An index can be
deleted when it is no longer written to, its retention (`retention.es_days`) has passed, every day in it
is verified with matching counts, and — with WORM — locked. The **Index maintenance** screen shows all
of this; deletion needs the index name typed in and is re-checked against Elasticsearch right before.
With `maintenance.auto_delete: true` the scheduler deletes eligible indices `grace_days` after their
last day was verified. A point-in-time only covers the day's own indices, so deleting other indices
never breaks a running export.

## WORM

With `retention.lock: governance | compliance` every day (files and manifest) is locked until
`day + archive_years` after recompaction; locked days cannot be rewritten. Use `governance` to try it out
(a privileged admin can remove it), `compliance` for legal retention (nobody can). Buckets are versioned;
es2arc also removes old versions of files it deletes or rewrites. Object Lock can only be enabled when a
bucket is created.

## Security

- Passwords and keys are never stored in config files: `*_env` fields name environment variables.
  Secrets entered in the UI are stored encrypted (AES-GCM) in the catalog.
- Do not use the `elastic` superuser, and use `https://` URLs: over plain HTTP every request carries
  the password readably. A dedicated user is enough, for example:

  ```
  POST _security/role/es2arc
  {"cluster": ["monitor"],
   "indices": [{"names": ["<archived patterns>"],
                "privileges": ["read", "view_index_metadata", "monitor", "delete_index", "manage"]}]}
  POST _security/user/es2arc {"password": "...", "roles": ["es2arc"]}
  ```

  `delete_index` is needed only for index maintenance (deleting archived indices) and `manage` only
  for changing replicas; leave them out for a read-only user. Restore targets need `create_index` and
  `write` on the restored index names.
- The archive contains personal data. `search_audit` records who searched what and when; opening a
  record's details counts as a search.
- Web: scrypt password hashes; session in an httpOnly, SameSite=Strict cookie (12 h), only its hash in
  the database; state-changing requests require `X-Requested-With: es2arc`;
  logins stop for 5 minutes after 5 failures for one user from one address, 20 from one address, or
  20 for one user from any address; sessions end when the password changes or the account is disabled.
- No free-form SQL in the web UI (DuckDB could read server files and S3 keys); `es2arc sql` is CLI-only.
- Serve the UI behind HTTPS and set `ES2ARC_COOKIE_SECURE=1`.

Please report security issues privately — see [SECURITY.md](SECURITY.md).

## Roadmap

- Elasticsearch 7 / OpenSearch support
- Per-project permissions, LDAP/SSO
- Per-tenant encryption keys

## License

[Apache License 2.0](LICENSE)
