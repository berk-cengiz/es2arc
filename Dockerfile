# es2arc uygulama imajı: web arayüzü (es2arc web) ve iş çalıştırıcı (es2arc worker).
# Derleme: docker build -t es2arc/app .

FROM node:22-alpine AS ui
WORKDIR /src/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build   # çıktı: /src/es2arc/web/static

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8 PIP_NO_CACHE_DIR=1
# Katalog yedeği için pg_dump; sürümü sunucudan (Postgres 18) eski olamaz, Debian'ınki 17 -> PGDG deposu
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates gnupg \
    && install -d /usr/share/postgresql-common/pgdg \
    && curl -fsSL -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc https://www.postgresql.org/media/keys/ACCC4CF8.asc \
    && . /etc/os-release \
    && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt ${VERSION_CODENAME}-pgdg main" > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update && apt-get install -y --no-install-recommends postgresql-client-18 \
    && apt-get purge -y gnupg && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --uid 10001 es2arc
WORKDIR /app
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY es2arc/ es2arc/
COPY --from=ui /src/es2arc/web/static es2arc/web/static
RUN pip install .
USER es2arc
# DuckDB S3 eklentisi çalışma anında internetten inmesin diye imaja gömülür.
RUN python -c "import duckdb; duckdb.connect().execute('INSTALL httpfs')"
EXPOSE 8080
CMD ["es2arc", "web", "--host", "0.0.0.0", "--port", "8080"]
