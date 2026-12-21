"""es2arc command line."""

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
from .i18n import _


def _load_dotenv(path: Path = Path(".env")) -> None:
    """Simple .env reader; does not override variables already set in the environment."""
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
        click.echo(_("(no records)"))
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
        click.echo(_("(no results)"), err=True)
        return
    if fmt == "table" and not out:
        _print_table(table.to_pylist(), table.column_names)
        click.echo("\n" + _("{n} rows", n=table.num_rows), err=True)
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
        click.echo(_("{n} rows written: {path}", n=table.num_rows, path=out), err=True)


@click.group()
@click.option("-v", "--verbose", is_flag=True, help="Verbose logging")
def main(verbose: bool) -> None:
    """Archives Elasticsearch logs as Parquet+ZSTD and makes them searchable."""
    _load_dotenv()
    logging.basicConfig(level=logging.DEBUG if verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")


# --- db -------------------------------------------------------------------

@main.group()
def db() -> None:
    """Catalog database operations."""


@db.command("init")
def db_init() -> None:
    """Creates the catalog tables (safe to run again)."""
    catalog.init_schema()
    click.echo(_("Catalog schema ready"))


# --- tenant ---------------------------------------------------------------

@main.group()
def tenant() -> None:
    """Tenant (project) definitions."""


@tenant.command("apply")
@click.option("-f", "--file", "path", required=True, type=click.Path(exists=True, dir_okay=False))
def tenant_apply(path: str) -> None:
    """Writes the tenants and sources in a YAML file to the catalog."""
    tenants = load_tenants_file(path)
    for t in tenants:
        catalog.upsert_tenant(t)
        click.echo(_("{tenant}: {n} sources written", tenant=t.id, n=len(t.sources)))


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
@click.option("--day", type=_date, help="Single day (YYYY-MM-DD, UTC)")
@click.option("--from", "date_from", type=_date, help="Start day")
@click.option("--to", "date_to", type=_date, help="End day (inclusive)")
@click.option("--force", is_flag=True, help="Rewrite verified days too")
@click.option("--zstd-level", default=9, show_default=True, type=click.IntRange(1, 22))
def export(tenant_id, source_name, day, date_from, date_to, force, zstd_level) -> None:
    """Exports daily data from ES to the archive, writes the manifest and verifies it."""
    from .exporter import export_day

    if day:
        date_from = date_to = day
    if not (date_from and date_to):
        raise click.UsageError(_("Give --day or --from/--to"))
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
            click.echo(_("{day}: skipped ({reason})", day=d, reason=r.error) if r.error
                       else _("{day}: skipped (already {status}, rewrite with --force)", day=d, status=r.status))
            continue
        click.echo("\r", nl=False, err=True)
        if r.status == "failed":
            failed += 1
            click.secho(_("{day}: ERROR - {error}", day=d, error=r.error), fg="red")
        else:
            click.echo(_("{day}: {status}  {records:,} records  {files} files  {size}",
                         day=d, status=r.status, records=r.es_count, files=r.files, size=_human(r.bytes)))
    if failed:
        sys.exit(1)


@main.command()
@click.option("-t", "--tenant", "tenant_id", required=True)
@click.option("-s", "--source", "source_name", required=True)
@click.option("--day", type=_date)
@click.option("--from", "date_from", type=_date)
@click.option("--to", "date_to", type=_date)
@click.option("--zstd-level", default=None, type=click.IntRange(1, 22),
              help="Default: the source's recompact_level setting (19)")
@click.option("--workers", default=2, show_default=True, type=click.IntRange(1, 64),
              help="Number of files rewritten at once (~1-2 GB memory each)")
@click.option("--force", is_flag=True, help="Rewrite even if the settings are the same")
def recompact(tenant_id, source_name, day, date_from, date_to, zstd_level, workers, force) -> None:
    """Rewrites verified days with high compression, the current blob policy and sorting, without touching ES."""
    from .recompact import recompact_day

    if day:
        date_from = date_to = day
    if not (date_from and date_to):
        raise click.UsageError(_("Give --day or --from/--to"))
    t = catalog.get_tenant(tenant_id)
    src = t.source(source_name)
    failed = 0
    for d in _days(date_from, date_to):
        def progress(done: int, total: int) -> None:
            click.echo("\r  " + _("{day}: {done}/{total} files", day=d, done=done, total=total), nl=False, err=True)

        r = recompact_day(t, src, d, zstd_level=zstd_level, workers=workers, force=force,
                          progress=progress)
        click.echo("\r", nl=False, err=True)
        if r.status == "failed":
            failed += 1
            click.secho(_("{day}: ERROR - {error}", day=d, error=r.error), fg="red")
        elif r.status == "skipped":
            click.echo(_("{day}: skipped ({reason})", day=d,
                         reason=r.error or _("already written with these settings, or empty"))
                       + (_(", lock {until:%Y-%m-%d}", until=r.locked_until) if r.locked_until else ""))
        else:
            ratio = r.bytes_before / r.bytes_after if r.bytes_after else 0
            click.echo(_("{day}: ok  {before} -> {after} ({ratio:.1f}x)  {files} files  {noted:,} documents turned into notes",
                         day=d, before=_human(r.bytes_before), after=_human(r.bytes_after), ratio=ratio,
                         files=r.files, noted=r.blobs_noted)
                       + (_("  lock {until:%Y-%m-%d}", until=r.locked_until) if r.locked_until else ""))
    if failed:
        sys.exit(1)


@main.command()
@click.option("-t", "--tenant", "tenant_id", required=True)
@click.option("-s", "--source", "source_name", required=True)
@click.option("--day", type=_date)
@click.option("--from", "date_from", type=_date)
@click.option("--to", "date_to", type=_date)
def lock(tenant_id, source_name, day, date_from, date_to) -> None:
    """Locks verified days with WORM (tenant retention.lock + archive_years).

    recompact does this itself when WORM is on; this command is for days that are not recompacted.
    """
    from .lock import lock_day

    if day:
        date_from = date_to = day
    if not (date_from and date_to):
        raise click.UsageError(_("Give --day or --from/--to"))
    t = catalog.get_tenant(tenant_id)
    src = t.source(source_name)
    failed = 0
    for d in _days(date_from, date_to):
        r = lock_day(t, src, d)
        if r.status == "failed":
            failed += 1
            click.secho(_("{day}: ERROR - {error}", day=d, error=r.error), fg="red")
        elif r.status == "skipped":
            click.echo(_("{day}: skipped ({reason})", day=d, reason=r.error) if r.error
                       else _("{day}: skipped (already locked: {until:%Y-%m-%d})", day=d, until=r.until) if r.until
                       else _("{day}: skipped", day=d))
        else:
            click.echo(_("{day}: locked ({mode}, until {until:%Y-%m-%d})", day=d, mode=t.retention.lock, until=r.until))
    if failed:
        sys.exit(1)


@main.command()
@click.option("-t", "--tenant", "tenant_id", required=True)
@click.option("-s", "--source", "source_name", required=True)
@click.option("--day", type=_date)
@click.option("--from", "date_from", type=_date)
@click.option("--to", "date_to", type=_date)
@click.option("--deep", is_flag=True, help="Also download the files and check SHA-256")
def verify(tenant_id, source_name, day, date_from, date_to, deep) -> None:
    """Verifies archived days against their manifests."""
    from .verify import verify_day

    if day:
        date_from = date_to = day
    if not (date_from and date_to):
        raise click.UsageError(_("Give --day or --from/--to"))
    t = catalog.get_tenant(tenant_id)
    src = t.source(source_name)
    bad = 0
    for d in _days(date_from, date_to):
        problems = verify_day(t, src, d, deep=deep)
        job = catalog.get_job(t.id, src.name, d)
        if problems:
            bad += 1
            click.secho(_("{day}: PROBLEMS", day=d), fg="red")
            for p in problems:
                click.echo(f"   - {p}")
            if job:
                catalog.set_job_status(job["id"], "failed", error="; ".join(problems))
        else:
            click.echo(_("{day}: ok (SHA-256 included)", day=d) if deep else _("{day}: ok", day=d))
    if bad:
        sys.exit(1)


@main.command()
@click.option("-t", "--tenant", "tenant_id", required=True)
@click.option("-s", "--source", "source_name")
@click.option("-n", "--limit", default=50, show_default=True)
def jobs(tenant_id, source_name, limit) -> None:
    """Lists the status of export jobs."""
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
@click.option("--from", "date_from", type=_date, required=True, help="Start day (inclusive)")
@click.option("--to", "date_to", type=_date, required=True, help="End day (inclusive)")
@click.option("--ip", help="Source IP (exact match)")
@click.option("--ip-prefix", help="IP prefix, e.g. 10.20.")
@click.option("--user", help="User")
@click.option("--action", help="Action / event")
@click.option("--app", help="Application")
@click.option("--text", help="Text search in message and raw (slow)")
@click.option("--where", help="Extra SQL condition, e.g. \"status >= 500\"")
@click.option("--columns", help="Comma-separated columns")
@click.option("-n", "--limit", default=200, show_default=True)
@click.option("--format", "fmt", type=click.Choice(["table", "csv", "jsonl"]), default="table")
@click.option("-o", "--out", help="Write the result to a file")
def search(tenant_id, source_name, date_from, date_to, ip, ip_prefix, user, action, app,
           text, where, columns, limit, fmt, out) -> None:
    """Searches the archive with filters. Every search is recorded in the catalog."""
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
    """Runs free-form SQL on the archive. Table name: logs.

    Example: es2arc sql -t proja "SELECT src_ip, count(*) FROM logs
    WHERE date = DATE '2026-07-01' GROUP BY 1 ORDER BY 2 DESC LIMIT 10"
    """
    from .search import run_query

    t = catalog.get_tenant(tenant_id)
    _emit(run_query(t, query, source_name=source_name), fmt, out)


# --- web UI, worker, users ------------------------------------------------

@main.command()
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8080, show_default=True, type=int)
def web(host, port) -> None:
    """Starts the web UI (running jobs also needs `es2arc worker`)."""
    import uvicorn

    # Table/column additions of a new version are applied at startup (no manual `es2arc init` needed)
    catalog.wait_ready()
    catalog.init_schema()
    from .resources import start_sampler
    start_sampler("web")
    uvicorn.run("es2arc.web.app:app", host=host, port=port, proxy_headers=True, server_header=False)


@main.command()
@click.option("--poll", default=3.0, show_default=True, help="Queue polling interval (s)")
@click.option("--once", is_flag=True, help="Exit when the queue is empty")
@click.option("--kinds", default="export,recompact,verify,lock", show_default=True,
              help="Job kinds this worker takes (comma-separated)")
def worker(poll, once, kinds) -> None:
    """Runs queued export / recompact / verify / lock jobs."""
    from .tasks import KINDS, run_worker

    selected = tuple(k.strip() for k in kinds.split(",") if k.strip())
    bad = [k for k in selected if k not in KINDS]
    if bad or not selected:
        raise click.UsageError(_("Invalid job kind: {kinds} (allowed: {allowed})", kinds=bad, allowed=", ".join(KINDS)))
    run_worker(poll_seconds=poll, once=once, kinds=selected)


@main.command()
@click.option("--interval", default=5.0, show_default=True, help="Round interval (s)")
@click.option("--once", is_flag=True, help="Run one round and exit")
def scheduler(interval, once) -> None:
    """Queues unarchived days in the sources' night window (schedule.enabled)."""
    from .scheduler import run_scheduler

    run_scheduler(interval_seconds=interval, once=once)


@main.group()
def user() -> None:
    """Web UI users."""


@user.command("add")
@click.argument("username")
@click.option("--role", type=click.Choice(["viewer", "admin"]), default="viewer", show_default=True)
def user_add(username, role) -> None:
    """Adds a user; the password is prompted for without echo."""
    from . import accounts

    password = click.prompt("Password", hide_input=True, confirmation_prompt="Password (again)")
    try:
        accounts.create_user(username, password, role)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    catalog.log_activity("cli", "user_create", {"username": username, "role": role})
    click.echo(_("{username} added ({role})", username=username, role=role))


@user.command("passwd")
@click.argument("username")
def user_passwd(username) -> None:
    """Changes a user's password (closes their open sessions)."""
    from . import accounts

    password = click.prompt("New password", hide_input=True, confirmation_prompt="New password (again)")
    try:
        accounts.update_user(username, password=password)
    except (KeyError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    catalog.log_activity("cli", "user_update", {"username": username, "password": "değiştirildi"})
    click.echo(_("Password changed"))


@user.command("list")
def user_list() -> None:
    from . import accounts

    _print_table(accounts.list_users())


if __name__ == "__main__":
    main()
