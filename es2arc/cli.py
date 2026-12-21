"""es2arc komut satırı."""

from __future__ import annotations

import datetime as dt
import logging
import os
import sys
from pathlib import Path

import click
import pyarrow as pa
import pyarrow.csv as pacsv

from . import catalog
from .config import load_tenants_file


def _load_dotenv(path: Path = Path(".env")) -> None:
    """Basit .env okuyucu; ortamda zaten tanımlı değişkenleri ezmez."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _date(value: str) -> dt.date:
    return dt.date.fromisoformat(value)


def _days(start: dt.date, end: dt.date):
    d = start
    while d <= end:
        yield d
        d += dt.timedelta(days=1)


def _human(n: int | None) -> str:
    if n is None:
        return "-"
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return str(n)


def _print_table(rows: list[dict], columns: list[str] | None = None) -> None:
    if not rows:
        click.echo("(kayıt yok)")
        return
    columns = columns or list(rows[0].keys())
    cells = [["" if r.get(c) is None else str(r.get(c)) for c in columns] for r in rows]
    widths = [min(max(len(c), *(len(row[i]) for row in cells)), 60) for i, c in enumerate(columns)]
    click.echo("  ".join(c.ljust(w) for c, w in zip(columns, widths)))
    click.echo("  ".join("-" * w for w in widths))
    for row in cells:
        click.echo("  ".join(v[:w].ljust(w) for v, w in zip(row, widths)))


def _emit(table: pa.Table | None, fmt: str, out: str | None) -> None:
    if table is None or table.num_rows == 0:
        click.echo("(sonuç yok)", err=True)
        return
    if fmt == "table" and not out:
        _print_table(table.to_pylist(), table.column_names)
        click.echo(f"\n{table.num_rows} satır", err=True)
        return
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
    if fmt == "csv":
        target = out or sys.stdout.buffer
        pacsv.write_csv(table, target)
    else:  # jsonl
        import json
        lines = (json.dumps(r, ensure_ascii=False, default=str) for r in table.to_pylist())
        text = "\n".join(lines) + "\n"
        if out:
            Path(out).write_text(text, encoding="utf-8")
        else:
            click.echo(text, nl=False)
    if out:
        click.echo(f"{table.num_rows} satır yazıldı: {out}", err=True)


@click.group()
@click.option("-v", "--verbose", is_flag=True, help="Ayrıntılı log")
def main(verbose: bool) -> None:
    """Elasticsearch loglarını Parquet+ZSTD olarak arşivler ve aranabilir kılar."""
    _load_dotenv()
    logging.basicConfig(level=logging.DEBUG if verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")


# --- db -------------------------------------------------------------------

@main.group()
def db() -> None:
    """Katalog veritabanı işlemleri."""


@db.command("init")
def db_init() -> None:
    """Katalog tablolarını oluşturur (tekrar çalıştırmak güvenlidir)."""
    catalog.init_schema()
    click.echo("katalog şeması hazır")


# --- tenant ---------------------------------------------------------------

@main.group()
def tenant() -> None:
    """Tenant (proje) tanımları."""


@tenant.command("apply")
@click.option("-f", "--file", "path", required=True, type=click.Path(exists=True, dir_okay=False))
def tenant_apply(path: str) -> None:
    """YAML dosyasındaki tenant ve kaynakları kataloğa yazar."""
    tenants = load_tenants_file(path)
    for t in tenants:
        catalog.upsert_tenant(t)
        click.echo(f"{t.id}: {len(t.sources)} kaynak yazıldı")


@tenant.command("list")
def tenant_list() -> None:
    _print_table(catalog.list_tenants())


@tenant.command("show")
@click.argument("tenant_id")
def tenant_show(tenant_id: str) -> None:
    t = catalog.get_tenant(tenant_id)
    click.echo(t.model_dump_json(indent=2))


# --- export / verify / jobs ----------------------------------------------

@main.command()
@click.option("-t", "--tenant", "tenant_id", required=True)
@click.option("-s", "--source", "source_name", required=True)
@click.option("--day", type=_date, help="Tek gün (YYYY-MM-DD, UTC)")
@click.option("--from", "date_from", type=_date, help="Başlangıç günü")
@click.option("--to", "date_to", type=_date, help="Bitiş günü (dahil)")
@click.option("--force", is_flag=True, help="Doğrulanmış günleri de yeniden yaz")
@click.option("--zstd-level", default=9, show_default=True, type=click.IntRange(1, 22))
def export(tenant_id, source_name, day, date_from, date_to, force, zstd_level) -> None:
    """ES'ten günlük veriyi arşive aktarır, manifest yazar ve doğrular."""
    from .exporter import export_day

    if day:
        date_from = date_to = day
    if not (date_from and date_to):
        raise click.UsageError("--day ya da --from/--to verin")
    t = catalog.get_tenant(tenant_id)
    src = t.source(source_name)

    failed = 0
    for d in _days(date_from, date_to):
        def progress(done: int, total: int) -> None:
            click.echo(f"\r  {d}: {done:,}/{total:,}", nl=False, err=True)

        try:
            r = export_day(t, src, d, force=force, zstd_level=zstd_level, progress=progress)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        if r.skipped:
            click.echo(f"{d}: atlandı ({r.error})" if r.error
                       else f"{d}: atlandı (zaten {r.status}, --force ile yeniden yazılır)")
            continue
        click.echo("\r", nl=False, err=True)
        if r.status == "failed":
            failed += 1
            click.secho(f"{d}: HATA - {r.error}", fg="red")
        else:
            click.echo(f"{d}: {r.status}  {r.es_count:,} kayıt  {r.files} dosya  {_human(r.bytes)}")
    if failed:
        sys.exit(1)


@main.command()
@click.option("-t", "--tenant", "tenant_id", required=True)
@click.option("-s", "--source", "source_name", required=True)
@click.option("--day", type=_date)
@click.option("--from", "date_from", type=_date)
@click.option("--to", "date_to", type=_date)
@click.option("--zstd-level", default=None, type=click.IntRange(1, 22),
              help="Varsayılan: kaynağın recompact_level ayarı (19)")
@click.option("--workers", default=2, show_default=True, type=click.IntRange(1, 64),
              help="Aynı anda yeniden yazılan dosya sayısı (her biri ~1-2 GB bellek)")
@click.option("--force", is_flag=True, help="Ayarlar aynı olsa da yeniden yaz")
def recompact(tenant_id, source_name, day, date_from, date_to, zstd_level, workers, force) -> None:
    """Doğrulanmış günleri ES'e dokunmadan yüksek sıkıştırma, güncel blob politikası ve sıralamayla yeniden yazar."""
    from .recompact import recompact_day

    if day:
        date_from = date_to = day
    if not (date_from and date_to):
        raise click.UsageError("--day ya da --from/--to verin")
    t = catalog.get_tenant(tenant_id)
    src = t.source(source_name)
    failed = 0
    for d in _days(date_from, date_to):
        def progress(done: int, total: int) -> None:
            click.echo(f"\r  {d}: {done}/{total} dosya", nl=False, err=True)

        r = recompact_day(t, src, d, zstd_level=zstd_level, workers=workers, force=force,
                          progress=progress)
        click.echo("\r", nl=False, err=True)
        if r.status == "failed":
            failed += 1
            click.secho(f"{d}: HATA - {r.error}", fg="red")
        elif r.status == "skipped":
            click.echo(f"{d}: atlandı ({r.error or 'zaten bu ayarlarla yazılmış ya da boş'})"
                       + (f", kilit {r.locked_until:%Y-%m-%d}" if r.locked_until else ""))
        else:
            ratio = r.bytes_before / r.bytes_after if r.bytes_after else 0
            click.echo(f"{d}: tamam  {_human(r.bytes_before)} -> {_human(r.bytes_after)} "
                       f"({ratio:.1f}x)  {r.files} dosya  {r.blobs_noted:,} belge nota çevrildi"
                       + (f"  kilit {r.locked_until:%Y-%m-%d}" if r.locked_until else ""))
    if failed:
        sys.exit(1)


@main.command()
@click.option("-t", "--tenant", "tenant_id", required=True)
@click.option("-s", "--source", "source_name", required=True)
@click.option("--day", type=_date)
@click.option("--from", "date_from", type=_date)
@click.option("--to", "date_to", type=_date)
def lock(tenant_id, source_name, day, date_from, date_to) -> None:
    """Doğrulanmış günleri WORM ile kilitler (tenant retention.lock + archive_years).

    recompact WORM açıksa bunu kendisi yapar; bu komut recompact edilmeyen günler içindir.
    """
    from .lock import lock_day

    if day:
        date_from = date_to = day
    if not (date_from and date_to):
        raise click.UsageError("--day ya da --from/--to verin")
    t = catalog.get_tenant(tenant_id)
    src = t.source(source_name)
    failed = 0
    for d in _days(date_from, date_to):
        r = lock_day(t, src, d)
        if r.status == "failed":
            failed += 1
            click.secho(f"{d}: HATA - {r.error}", fg="red")
        elif r.status == "skipped":
            click.echo(f"{d}: atlandı" + (f" ({r.error})" if r.error else f" (zaten kilitli: {r.until:%Y-%m-%d})" if r.until else ""))
        else:
            click.echo(f"{d}: kilitlendi ({t.retention.lock}, {r.until:%Y-%m-%d} tarihine kadar)")
    if failed:
        sys.exit(1)


@main.command()
@click.option("-t", "--tenant", "tenant_id", required=True)
@click.option("-s", "--source", "source_name", required=True)
@click.option("--day", type=_date)
@click.option("--from", "date_from", type=_date)
@click.option("--to", "date_to", type=_date)
@click.option("--deep", is_flag=True, help="Dosyaları indirip SHA-256 kontrolü de yap")
def verify(tenant_id, source_name, day, date_from, date_to, deep) -> None:
    """Arşivlenmiş günleri manifest'e göre doğrular."""
    from .verify import verify_day

    if day:
        date_from = date_to = day
    if not (date_from and date_to):
        raise click.UsageError("--day ya da --from/--to verin")
    t = catalog.get_tenant(tenant_id)
    src = t.source(source_name)
    bad = 0
    for d in _days(date_from, date_to):
        problems = verify_day(t, src, d, deep=deep)
        job = catalog.get_job(t.id, src.name, d)
        if problems:
            bad += 1
            click.secho(f"{d}: SORUNLU", fg="red")
            for p in problems:
                click.echo(f"   - {p}")
            if job:
                catalog.set_job_status(job["id"], "failed", error="; ".join(problems))
        else:
            click.echo(f"{d}: tamam" + (" (SHA-256 dahil)" if deep else ""))
    if bad:
        sys.exit(1)


@main.command()
@click.option("-t", "--tenant", "tenant_id", required=True)
@click.option("-s", "--source", "source_name")
@click.option("-n", "--limit", default=50, show_default=True)
def jobs(tenant_id, source_name, limit) -> None:
    """Export işlerinin durumunu listeler."""
    rows = catalog.list_jobs(tenant_id, source_name, limit)
    for r in rows:
        r["bytes_written"] = _human(r["bytes_written"])
        r["finished_at"] = r["finished_at"].strftime("%Y-%m-%d %H:%M") if r["finished_at"] else None
        r.pop("verified_at")
    _print_table(rows)


# --- search ---------------------------------------------------------------

@main.command()
@click.option("-t", "--tenant", "tenant_id", required=True)
@click.option("-s", "--source", "source_name")
@click.option("--from", "date_from", type=_date, required=True, help="Başlangıç günü (dahil)")
@click.option("--to", "date_to", type=_date, required=True, help="Bitiş günü (dahil)")
@click.option("--ip", help="Kaynak IP (tam eşleşme)")
@click.option("--ip-prefix", help="IP öneki, ör. 10.20.")
@click.option("--user", help="Kullanıcı")
@click.option("--action", help="İşlem / olay")
@click.option("--app", help="Uygulama")
@click.option("--text", help="message ve raw içinde metin arama (yavaş)")
@click.option("--where", help="Ek SQL koşulu, ör. \"status >= 500\"")
@click.option("--columns", help="Virgülle ayrılmış kolonlar")
@click.option("-n", "--limit", default=200, show_default=True)
@click.option("--format", "fmt", type=click.Choice(["table", "csv", "jsonl"]), default="table")
@click.option("-o", "--out", help="Sonucu dosyaya yaz")
def search(tenant_id, source_name, date_from, date_to, ip, ip_prefix, user, action, app,
           text, where, columns, limit, fmt, out) -> None:
    """Arşivde filtreyle arama yapar. Her arama kataloğa kaydedilir."""
    from .search import SearchFilter, run_query

    f = SearchFilter(date_from=date_from, date_to=date_to, ip=ip,
                     ip_prefix=ip_prefix, user=user, action=action, app=app, text=text,
                     where=where, limit=limit)
    if columns:
        f.columns = [c.strip() for c in columns.split(",") if c.strip()]
    sql, params = f.to_sql()
    t = catalog.get_tenant(tenant_id)
    _emit(run_query(t, sql, params, source_name=source_name), fmt, out)


@main.command()
@click.option("-t", "--tenant", "tenant_id", required=True)
@click.option("-s", "--source", "source_name")
@click.option("--format", "fmt", type=click.Choice(["table", "csv", "jsonl"]), default="table")
@click.option("-o", "--out")
@click.argument("query")
def sql(tenant_id, source_name, fmt, out, query) -> None:
    """Arşivde serbest SQL çalıştırır. Tablo adı: logs.

    Örnek: es2arc sql -t proja "SELECT src_ip, count(*) FROM logs
    WHERE date = DATE '2026-07-01' GROUP BY 1 ORDER BY 2 DESC LIMIT 10"
    """
    from .search import run_query

    t = catalog.get_tenant(tenant_id)
    _emit(run_query(t, query, source_name=source_name), fmt, out)


# --- web arayüzü, worker, kullanıcılar ------------------------------------

@main.command()
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8080, show_default=True, type=int)
def web(host, port) -> None:
    """Web arayüzünü başlatır (işleri çalıştırmak için ayrıca `es2arc worker` gerekir)."""
    import uvicorn

    # Yeni sürümün tablo/sütun eklemeleri açılışta uygulanır (elle `es2arc init` gerekmez)
    catalog.wait_ready()
    catalog.init_schema()
    from .resources import start_sampler
    start_sampler("web")
    uvicorn.run("es2arc.web.app:app", host=host, port=port, proxy_headers=True, server_header=False)


@main.command()
@click.option("--poll", default=3.0, show_default=True, help="Kuyruğu yoklama aralığı (sn)")
@click.option("--once", is_flag=True, help="Kuyruk boşalınca çık")
@click.option("--kinds", default="export,recompact,verify,lock", show_default=True,
              help="Bu worker'ın alacağı iş türleri (virgülle)")
def worker(poll, once, kinds) -> None:
    """Kuyruktaki export / recompact / verify / lock işlerini çalıştırır."""
    from .tasks import KINDS, run_worker

    selected = tuple(k.strip() for k in kinds.split(",") if k.strip())
    bad = [k for k in selected if k not in KINDS]
    if bad or not selected:
        raise click.UsageError(f"geçersiz iş türü: {bad} (izinli: {', '.join(KINDS)})")
    run_worker(poll_seconds=poll, once=once, kinds=selected)


@main.command()
@click.option("--interval", default=5.0, show_default=True, help="Tur aralığı (sn)")
@click.option("--once", is_flag=True, help="Tek tur çalış ve çık")
def scheduler(interval, once) -> None:
    """Kaynakların gece penceresinde arşivlenmemiş günleri kuyruğa ekler (schedule.enabled)."""
    from .scheduler import run_scheduler

    run_scheduler(interval_seconds=interval, once=once)


@main.group()
def user() -> None:
    """Web arayüzü kullanıcıları."""


@user.command("add")
@click.argument("username")
@click.option("--role", type=click.Choice(["viewer", "admin"]), default="viewer", show_default=True)
def user_add(username, role) -> None:
    """Kullanıcı ekler; şifre gizli olarak sorulur."""
    from . import accounts

    password = click.prompt("Şifre", hide_input=True, confirmation_prompt="Şifre (tekrar)")
    try:
        accounts.create_user(username, password, role)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    catalog.log_activity("cli", "user_create", {"username": username, "role": role})
    click.echo(f"{username} eklendi ({role})")


@user.command("passwd")
@click.argument("username")
def user_passwd(username) -> None:
    """Kullanıcının şifresini değiştirir (açık oturumları kapatır)."""
    from . import accounts

    password = click.prompt("Yeni şifre", hide_input=True, confirmation_prompt="Yeni şifre (tekrar)")
    try:
        accounts.update_user(username, password=password)
    except (KeyError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    catalog.log_activity("cli", "user_update", {"username": username, "password": "değiştirildi"})
    click.echo("şifre değiştirildi")


@user.command("list")
def user_list() -> None:
    from . import accounts

    _print_table(accounts.list_users())


if __name__ == "__main__":
    main()
