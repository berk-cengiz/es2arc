import datetime as dt
import subprocess

from es2arc import backup

NOW = dt.datetime(2026, 11, 4, 12, tzinfo=dt.timezone.utc)


def _run(monkeypatch, last, fail=False):
    calls, recorded = [], []
    monkeypatch.setattr(backup, "last_backup", lambda: last)
    monkeypatch.setattr(backup, "_record", recorded.append)

    def fake():
        calls.append(1)
        if fail:
            raise subprocess.CalledProcessError(1, "pg_dump", stderr=b"server version mismatch")
        return {"ok": True}
    monkeypatch.setattr(backup, "backup_catalog", fake)
    backup.maybe_backup(NOW)
    return calls, recorded


def test_backup_runs_when_missing_or_old(monkeypatch):
    assert _run(monkeypatch, None)[0] == [1]
    assert _run(monkeypatch, {"ok": True, "at": NOW - dt.timedelta(hours=25)})[0] == [1]
    assert _run(monkeypatch, {"ok": True, "at": NOW - dt.timedelta(hours=3)})[0] == []


def test_failed_backup_recorded_and_retried_hourly(monkeypatch):
    calls, recorded = _run(monkeypatch, None, fail=True)
    assert calls == [1] and recorded == [{"ok": False, "error": "server version mismatch"}]
    assert _run(monkeypatch, {"ok": False, "at": NOW - dt.timedelta(minutes=20)})[0] == []
    assert _run(monkeypatch, {"ok": False, "at": NOW - dt.timedelta(hours=2)})[0] == [1]


def test_backup_keeps_password_off_the_command_line(monkeypatch, tmp_path):
    from types import SimpleNamespace
    seen = {}
    monkeypatch.setenv("ES2ARC_DATABASE_URL", "postgresql://es2arc:s3cret-pw@db:5432/es2arc")
    monkeypatch.setattr(backup, "_target", lambda: (SimpleNamespace(), "backups"))
    monkeypatch.setattr(backup.storage, "open_fs", lambda st: None)

    def fake_run(argv, **kw):
        seen.update(argv=argv, env=kw["env"])
        raise subprocess.TimeoutExpired(argv, 1800)
    monkeypatch.setattr(backup.subprocess, "run", fake_run)
    calls, recorded = [], []
    monkeypatch.setattr(backup, "last_backup", lambda: None)
    monkeypatch.setattr(backup, "_record", recorded.append)
    backup.maybe_backup(NOW)
    assert "s3cret-pw" not in " ".join(seen["argv"]) and seen["env"]["PGPASSWORD"] == "s3cret-pw"
    assert recorded == [{"ok": False, "error": "pg_dump did not finish in 1800 s"}]
