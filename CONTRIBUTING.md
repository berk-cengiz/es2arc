# Contributing

Thanks for your interest in es2arc!

## Development setup

```bash
docker compose up -d --build --wait      # test Elasticsearch, MinIO, PostgreSQL
uv venv && uv pip install -e ".[dev]"
cp .env.example .env
uv run pytest -q                         # tests that need PostgreSQL/MinIO skip when they are absent
cd web && npm install && npm run dev     # UI on :5173, API proxied to :8080
```

## Pull requests

- Keep changes focused; add or update tests for behaviour changes.
- `pytest` and `npm run build` must pass (CI runs both).
- Never commit real hostnames, credentials or production data; use `example.com`, `localhost` and
  generated test data.
- Write code, comments and messages in English. Wrap user-facing server messages in `_()` from
  `es2arc/i18n.py` and add the Turkish text to `es2arc/i18n_tr.py`.

By contributing you agree that your contributions are licensed under the Apache License 2.0.
