"""Web API testleri. Yerel PostgreSQL'de ayrı bir `es2arc_test` veritabanı kullanır;
PostgreSQL erişilemezse atlanır (docker compose up -d postgres)."""

import datetime as dt
import os
from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")
from fastapi.testclient import TestClient  # noqa: E402

from es2arc.cli import _load_dotenv  # noqa: E402

_load_dotenv(Path(__file__).resolve().parents[1] / ".env")
BASE_URL = os.environ.get("ES2ARC_DATABASE_URL", "postgresql://es2arc:es2arc@localhost:15432/es2arc")
TEST_DB = "es2arc_test"
H = {"X-Requested-With": "es2arc"}
PW = "test-password-123"


@pytest.fixture(scope="module")
def client():
    try:
        with psycopg.connect(BASE_URL, autocommit=True, connect_timeout=3) as conn:
            if not conn.execute("SELECT 1 FROM pg_database WHERE datname=%s", (TEST_DB,)).fetchone():
                conn.execute(f"CREATE DATABASE {TEST_DB}")
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL yok: {exc}")
    test_url = BASE_URL.rsplit("/", 1)[0] + "/" + TEST_DB
    old = os.environ.get("ES2ARC_DATABASE_URL")
    os.environ["ES2ARC_DATABASE_URL"] = test_url

    from es2arc import accounts, catalog
    from es2arc.config import TenantConfig
    from es2arc.web.app import app, throttle

    catalog.init_schema()
    with catalog.connect() as conn:
        conn.execute("TRUNCATE users, sessions, activity_log, tasks, search_audit, export_jobs, "
                     "archive_files, sources, tenants CASCADE")
    catalog.upsert_tenant(TenantConfig.model_validate({
        "id": "proja", "name": "Proje A",
        "storage": {"endpoint": "http://localhost:1", "bucket": "arc-proja"},
        "sources": [{"name": "prod-es", "url": "http://localhost:1", "indices": "logs-*"}],
    }))
    accounts.create_user("boss", PW, "admin")
    accounts.create_user("reader", PW, "viewer")
    throttle.state.clear()
    yield TestClient(app)
    if old is None:
        os.environ.pop("ES2ARC_DATABASE_URL", None)
    else:
        os.environ["ES2ARC_DATABASE_URL"] = old


def catalog_connect():
    from es2arc import catalog
    return catalog.connect()


def login(client, username, password=PW):
    client.cookies.clear()
    return client.post("/api/auth/login", headers=H, json={"username": username, "password": password})


def test_mutations_require_csrf_header(client):
    assert client.post("/api/auth/login", json={"username": "boss", "password": PW}).status_code == 403


def test_login_logout(client):
    assert client.get("/api/auth/me").status_code == 401
    assert login(client, "boss", "yanlis-sifre-1").status_code == 401
    r = login(client, "boss")
    assert r.status_code == 200 and r.json() == {"username": "boss", "role": "admin"}
    assert "httponly" in r.headers["set-cookie"].lower()
    assert client.get("/api/auth/me").json()["username"] == "boss"
    client.post("/api/auth/logout", headers=H)
    assert client.get("/api/auth/me").status_code == 401


def test_login_throttle(client):
    from es2arc.web.app import throttle
    for _ in range(5):
        login(client, "reader", "yanlis-sifre-1")
    assert login(client, "reader").status_code == 429
    throttle.state.clear()
    assert login(client, "reader").status_code == 200


def test_viewer_cannot_use_admin_endpoints(client):
    login(client, "reader")
    assert client.get("/api/tenants").status_code == 200
    assert client.get("/api/users").status_code == 403
    assert client.get("/api/audit/searches").status_code == 403
    assert client.get("/api/tenants/proja").status_code == 403
    body = {"kind": "verify", "tenant": "proja", "source": "prod-es",
            "date_from": "2026-07-01", "date_to": "2026-07-02"}
    assert client.post("/api/tasks", headers=H, json=body).status_code == 403


def test_search_validation(client):
    login(client, "reader")
    long = {"tenant": "proja", "date_from": "2024-01-01", "date_to": "2026-01-01"}
    assert client.post("/api/search", headers=H, json=long).status_code == 400
    backwards = {"tenant": "proja", "date_from": "2026-01-02", "date_to": "2026-01-01"}
    assert client.post("/api/search", headers=H, json=backwards).status_code == 400
    unknown = {"tenant": "yok", "date_from": "2026-01-01", "date_to": "2026-01-01"}
    assert client.post("/api/search", headers=H, json=unknown).status_code == 404
    # Serbest metin en fazla 31 gün; filtresiz uzun aralık reddedilir; IP ile uzun aralık serbest
    # Kelime içinde arama indeks kullanmaz: en fazla 31 gün. Kelime araması yalnız indekssiz gün sayısıyla sınırlı
    text = {"tenant": "proja", "date_from": "2026-01-01", "date_to": "2026-03-01", "text": "timeout", "substring": True}
    r = client.post("/api/search", headers=H, json=text)
    assert r.status_code == 400 and "31" in r.json()["detail"]
    r = client.post("/api/search", headers=H, json={**text, "substring": False})
    assert r.status_code == 200 and r.json()["rows"] == []  # aralıkta arşiv günü yok
    # Tarih yok = tüm arşiv; arşivde gün yoksa 404
    assert client.post("/api/search", headers=H, json={"tenant": "proja", "ip": "10.0.0.1"}).status_code == 404
    assert client.get("/api/archive-range", params={"tenant": "proja"}).json()["days"] == 0


def test_task_lifecycle(client):
    from es2arc import tasks
    login(client, "boss")
    future = {"kind": "export", "tenant": "proja", "source": "prod-es",
              "date_from": "2026-07-01", "date_to": dt.date.today().isoformat()}
    assert client.post("/api/tasks", headers=H, json=future).status_code == 400
    bad_source = {"kind": "verify", "tenant": "proja", "source": "yok",
                  "date_from": "2026-07-01", "date_to": "2026-07-02"}
    assert client.post("/api/tasks", headers=H, json=bad_source).status_code == 404

    body = {"kind": "recompact", "tenant": "proja", "source": "prod-es",
            "date_from": "2026-07-01", "date_to": "2026-07-03", "workers": 3}
    first = client.post("/api/tasks", headers=H, json=body).json()["id"]
    second = client.post("/api/tasks", headers=H, json=body).json()["id"]
    assert client.get(f"/api/tasks/{first}").json()["options"] == {
        "force": False, "zstd_level": None, "workers": 3, "on_error": "continue", "retries": 2}

    claimed = tasks.claim_next("test")
    assert claimed["id"] == first
    assert client.post(f"/api/tasks/{second}/cancel", headers=H).status_code == 200
    assert client.get(f"/api/tasks/{second}").json()["status"] == "cancelled"
    assert client.post(f"/api/tasks/{first}/cancel", headers=H).status_code == 200
    assert client.get(f"/api/tasks/{first}").json()["control"] == "cancel"
    assert client.post(f"/api/tasks/{second}/abort", headers=H).status_code == 409  # bitmiş işte olmaz
    assert tasks.claim_next("test") is None
    log = [e["message"] for e in client.get(f"/api/tasks/{first}").json()["log"]]
    assert any("Created by" in m for m in log) and any("Picked up by" in m for m in log)


def test_light_recompact_is_claimed_first(client):
    from es2arc import tasks
    with catalog_connect() as conn:
        conn.execute("UPDATE tasks SET status='done' WHERE status IN ('queued','running','paused')")
    d = dt.date(2026, 7, 1)
    heavy = tasks.create_task("recompact", "proja", "prod-es", d, d, {"force": False}, "test")
    light = tasks.create_task("recompact", "proja", "prod-es", d, d, {"force": False, "light": True}, "test")
    from es2arc import scheduler
    assert scheduler.recompact_backlog() == 1  # hafif işler geri basınca sayılmaz
    assert tasks.claim_next("test")["id"] == light
    assert tasks.claim_next("test")["id"] == heavy
    with catalog_connect() as conn:
        conn.execute("UPDATE tasks SET status='done' WHERE id IN (%s, %s)", (heavy, light))


def test_active_tasks_running_first_then_queue_order(client):
    from es2arc import tasks
    with catalog_connect() as conn:
        conn.execute("UPDATE tasks SET status='done' WHERE status IN ('queued','running','paused')")
    d = dt.date(2026, 7, 1)
    ids = [tasks.create_task("verify", "proja", "prod-es", d, d, {}, "test") for _ in range(8)]
    light = tasks.create_task("recompact", "proja", "prod-es", d, d, {"light": True}, "test")
    with catalog_connect() as conn:
        conn.execute("UPDATE tasks SET status='running' WHERE id=%s", (ids[-1],))
    rows, counts = tasks.active_tasks(6)
    assert [r["id"] for r in rows] == [ids[-1], light, *ids[:4]]
    assert counts == {"running": 1, "queued": 8}
    with catalog_connect() as conn:
        conn.execute("UPDATE tasks SET status='done' WHERE id = ANY(%s)", ([*ids, light],))


def test_pause_resume_duplicate_and_global_pause(client):
    from es2arc import tasks
    with catalog_connect() as conn:
        conn.execute("UPDATE tasks SET status='done' WHERE status IN ('queued','running','paused')")
    login(client, "boss")
    body = {"kind": "verify", "tenant": "proja", "source": "prod-es",
            "date_from": "2026-07-01", "date_to": "2026-07-02", "on_error": "pause", "retries": 0}
    tid = client.post("/api/tasks", headers=H, json=body).json()["id"]
    assert client.post(f"/api/tasks/{tid}/pause", headers=H).json()["status"] == "paused"
    assert tasks.claim_next("test") is None                 # duraklatılmış iş alınmaz
    assert client.post(f"/api/tasks/{tid}/resume", headers=H).json()["status"] == "queued"

    copy = client.post(f"/api/tasks/{tid}/duplicate", headers=H).json()["id"]
    assert client.get(f"/api/tasks/{copy}").json()["options"]["on_error"] == "pause"

    r = client.post("/api/queue/pause", headers=H, json={"paused": True}).json()
    assert r["paused"] is True
    assert tasks.claim_next("test") is None                 # tümü duraklatıldı
    assert {client.get(f"/api/tasks/{i}").json()["pause_reason"] for i in (tid, copy)} == {"global"}
    client.post("/api/queue/pause", headers=H, json={"paused": False})
    assert client.get(f"/api/tasks/{tid}").json()["status"] == "queued"
    assert tasks.claim_next("test")["id"] == tid

    # Gün hata verir -> on_error=pause ile iş duraklar
    from unittest import mock
    with mock.patch("es2arc.verify.verify_day", side_effect=RuntimeError("depolama yok")):
        tasks.run_task(tasks.get_task(tid))
    t = client.get(f"/api/tasks/{tid}").json()
    assert t["status"] == "paused" and t["pause_reason"] == "error" and t["days_failed"] == 1
    assert client.post(f"/api/tasks/{tid}/retry", headers=H).json()["status"] == "queued"
    state = client.get("/api/queue").json()
    assert state["global_pause"]["paused"] is False and isinstance(state["workers"], list)


def test_user_management_guards(client):
    login(client, "boss")
    assert client.post("/api/users", headers=H, json={"username": "kisa", "password": "123"}).status_code == 400
    assert client.post("/api/users", headers=H, json={"username": "yeni.kisi", "password": PW}).status_code == 200
    assert client.patch("/api/users/boss", headers=H, json={"role": "viewer"}).status_code == 400
    assert client.patch("/api/users/boss", headers=H, json={"active": False}).status_code == 400
    assert client.patch("/api/users/yeni.kisi", headers=H, json={"active": False}).status_code == 200
    assert login(client, "yeni.kisi").status_code == 401


def test_password_change_ends_sessions(client):
    login(client, "reader")
    reader_cookie = client.cookies.get("es2arc_session")
    login(client, "boss")
    client.patch("/api/users/reader", headers=H, json={"password": "yeni-sifre-456"})
    client.cookies.clear()
    client.cookies.set("es2arc_session", reader_cookie)
    assert client.get("/api/auth/me").status_code == 401
    login(client, "boss")
    client.patch("/api/users/reader", headers=H, json={"password": PW})


def test_tenant_update_rules(client):
    login(client, "boss")
    cfg = client.get("/api/tenants/proja").json()
    cfg["name"] = "Proje A (yeni ad)"
    assert client.put("/api/tenants/proja", headers=H, json=cfg).status_code == 200
    assert client.get("/api/tenants/proja").json()["name"] == "Proje A (yeni ad)"
    note = "Sorumlu: altyapı ekibi\nES 2023 indeksleri silinecek"
    assert client.put("/api/tenants/proja", headers=H, json={**cfg, "notes": note}).status_code == 200
    assert client.get("/api/tenants/proja").json()["notes"] == note
    assert next(x for x in client.get("/api/tenants").json() if x["id"] == "proja")["notes"] == note
    assert client.put("/api/tenants/proja", headers=H, json={**cfg, "sources": []}).status_code == 400
    assert client.put("/api/tenants/proja", headers=H, json={**cfg, "id": "baska"}).status_code == 400
    assert client.post("/api/tenants", headers=H, json=cfg).status_code == 409
    actions = [a["action"] for a in client.get("/api/audit/activity").json()["items"]]
    assert "tenant_update" in actions and "login" in actions


def test_tenant_credentials_cannot_be_redirected(client, monkeypatch):
    """An admin cannot send a stored password or a server secret to a host of their choice."""
    import copy

    from es2arc import secrets
    login(client, "boss")
    cfg = client.get("/api/tenants/proja").json()

    def put(mutate):
        c = copy.deepcopy(cfg)
        mutate(c["sources"][0])
        return client.put("/api/tenants/proja", headers=H, json=c)

    def env(src, name):
        src["auth"] = {"type": "basic", "username": "u", "password_env": name}
    for bad in ("ES2ARC_SECRET_KEY", "ES2ARC_DATABASE_URL", "PGPASSWORD", "POSTGRES_PASSWORD", "lower", "A B"):
        r = put(lambda s: env(s, bad))
        assert r.status_code == 400 and "cannot be used" in r.json()["detail"], bad
    # An env credential is bound to its address: a new (variable, address) pair needs the operator.
    r = put(lambda s: env(s, "ELASTIC_PASSWORD"))
    assert r.status_code == 400 and "not allowed" in r.json()["detail"]
    monkeypatch.setenv("ES2ARC_CREDENTIAL_ENV", f"ELASTIC_PASSWORD={cfg['sources'][0]['url']}")
    assert put(lambda s: env(s, "ELASTIC_PASSWORD")).status_code == 200
    r = put(lambda s: (env(s, "ELASTIC_PASSWORD"), s.update(url="http://attacker.example:9200")))
    assert r.status_code == 400 and "not allowed" in r.json()["detail"]
    # URLs that our parser and the HTTP client read differently are refused outright.
    for url in ("https://attacker.example\\@10.9.9.9:9200", "http://u:p@10.9.9.9:9200", "http://10.9.9.9:9200?x=1"):
        assert "invalid address" in put(lambda s: s.update(url=url)).json()["detail"], url
    bad_storage = copy.deepcopy(cfg)
    bad_storage["storage"]["endpoint"] = "http://attacker.example:9000"
    bad_storage["storage"]["access_key_env"] = "ARCHIVE_ACCESS_KEY"
    r = client.put("/api/tenants/proja", headers=H, json=bad_storage)
    assert r.status_code == 400 and "not allowed" in r.json()["detail"]

    other = secrets.es_name("proja", "http://10.9.9.9:9200")

    def secret(src, url, ref):
        src["url"], src["auth"] = url, {"type": "basic", "username": "u", "password_secret": ref}
    r = put(lambda s: secret(s, "https://attacker.example", other))
    assert r.status_code == 400 and "another address" in r.json()["detail"]
    r = put(lambda s: secret(s, "http://10.9.9.9:9200", secrets.es_name("projb", "http://10.9.9.9:9200")))
    assert r.status_code == 400
    assert put(lambda s: secret(s, "http://10.9.9.9:9200/", other)).status_code == 200
    # The stored password cannot then be sent with weaker TLS (checks off, another CA) without entering it again.
    for weaker in ({"verify_certs": False}, {"ca_certs": "/tmp/any.pem"}):
        r = put(lambda s: (secret(s, "http://10.9.9.9:9200/", other), s.update(weaker)))
        assert r.status_code == 400 and "weaker" in r.json()["detail"], weaker
    assert client.put("/api/tenants/proja", headers=H, json=cfg).status_code == 200
    actions = [a["action"] for a in client.get("/api/audit/activity").json()["items"]]
    assert "tenant_update" in actions and "login" in actions


def test_scheduler_tick_and_alerts(client):
    from es2arc import catalog, scheduler, tasks
    from es2arc.config import ScheduleConfig

    with catalog.connect() as conn:
        conn.execute("UPDATE tasks SET status='done' WHERE status IN ('queued','running')")
    t = catalog.get_tenant("proja")
    t.sources[0].schedule = ScheduleConfig(enabled=True, timezone="UTC")
    catalog.upsert_tenant(t)

    night = dt.datetime(2026, 10, 27, 2, 0, tzinfo=dt.timezone.utc)
    from unittest import mock
    calm = mock.patch("es2arc.es_load.sample", return_value={"status": "green", "heap": 50, "trips": 0})
    calm.start()
    created = scheduler.tick(night)
    assert len(created) == 1
    task = tasks.get_task(created[0])
    assert (task["kind"], task["date_from"], task["created_by"]) == ("export", dt.date(2026, 10, 26), "zamanlayıcı")
    assert task["options"]["then"] == ["recompact"]
    assert scheduler.tick(night) == []                       # aynı ES'ten ikinci aktarım yok
    assert scheduler.tick(night.replace(hour=12)) == []     # pencere dışında
    calm.stop()
    with mock.patch("es2arc.es_load.sample", return_value={"status": "red"}):
        assert scheduler.tick(night.replace(day=28)) == []  # ES red: yeni aktarım yok

    # Yalnız sıkıştırma worker'ı aktarımı almaz; pencere dolmuşsa aktarım iptal edilir.
    assert tasks.claim_next("test", ("recompact", "lock", "verify")) is None
    claimed = tasks.claim_next("test", ("export",))
    assert claimed["id"] == created[0]
    claimed["options"]["not_after"] = (night - dt.timedelta(hours=1)).isoformat()
    tasks.run_task(claimed)
    assert tasks.get_task(created[0])["status"] == "cancelled"

    scheduler._COUNT_CACHE.clear()
    with mock.patch("es2arc.es_source.make_client", side_effect=ConnectionError("ES yok")):
        risky = scheduler.at_risk(dt.date(2026, 10, 27))
    assert len(risky) == 7 and risky[0]["days_left"] == 0 and risky[0]["status"] == "missing"
    login(client, "reader")
    assert len(client.get("/api/alerts").json()) >= 7


def test_es_load_endpoint(client):
    from es2arc import scheduler
    scheduler._set_setting("es_load", {"http://es:9200": {"status": "green", "heap": 70, "cap": 1, "block": False,
                                                        "reason": "sigorta attı", "events": [["2026-11-25T10:00:00+00:00", 3], ["2026-11-25T10:05:00+00:00", 2]]}})
    login(client, "reader")
    rows = client.get("/api/es-load").json()
    assert rows[0]["url"] == "http://es:9200" and rows[0]["cap"] == 1 and rows[0]["trips_24h"] == 5


def test_delete_only_finished_tasks(client):
    login(client, "boss")
    body = {"kind": "verify", "tenant": "proja", "source": "prod-es", "date_from": "2026-07-01", "date_to": "2026-07-01"}
    tid = client.post("/api/tasks", headers=H, json=body).json()["id"]
    assert client.delete(f"/api/tasks/{tid}", headers=H).status_code == 409   # kuyrukta: önce iptal
    client.post(f"/api/tasks/{tid}/cancel", headers=H)
    assert client.delete(f"/api/tasks/{tid}").status_code == 403              # CSRF başlığı yok
    assert client.delete(f"/api/tasks/{tid}", headers=H).status_code == 200
    assert client.get(f"/api/tasks/{tid}").status_code == 404
    acts = client.get("/api/audit/activity").json()["items"]
    assert any(a["action"] == "task_delete" and a["detail"]["task"] == tid for a in acts)
    login(client, "reader")
    assert client.delete(f"/api/tasks/{tid}", headers=H).status_code == 403


def test_alerts_only_for_days_with_es_data(client):
    from unittest import mock
    from es2arc import catalog, scheduler

    scheduler._COUNT_CACHE.clear()
    today = dt.date(2026, 10, 27)
    first = today - dt.timedelta(days=90)
    # ES'te pencerenin yalnız 2 gününde veri var
    counts = {first: 1200, first + dt.timedelta(days=3): 50}
    with mock.patch("es2arc.es_source.daily_counts", return_value=counts), \
         mock.patch("es2arc.es_source.make_client"):
        risky = [r for r in scheduler.at_risk(today) if r["tenant_id"] == "proja"]
    assert [(r["day"], r["es_count"]) for r in risky] == [(first, 1200), (first + dt.timedelta(days=3), 50)]

    # ES'e ulaşılamıyor: günler "kontrol edilemedi" olarak yine görünür
    scheduler._COUNT_CACHE.clear()
    with mock.patch("es2arc.es_source.make_client", side_effect=ConnectionError("yok")):
        risky = [r for r in scheduler.at_risk(today) if r["tenant_id"] == "proja"]
    assert len(risky) == 7 and all(r["es_count"] is None for r in risky)

    # Ayar açık ama ES saklama sınırından çok eski veriyi hâlâ tutuyor: ES silmiyor, yanlış alarm verilmez
    scheduler._COUNT_CACHE.clear()
    with mock.patch("es2arc.es_source.daily_counts", return_value=counts),          mock.patch("es2arc.es_source.oldest_day", return_value=dt.date(2023, 6, 1)),          mock.patch("es2arc.es_source.make_client"):
        assert [r for r in scheduler.at_risk(today) if r["tenant_id"] == "proja"] == []
    # en eski kayıt saklama sınırına yakınsa ES gerçekten siliyordur: uyarı kalır
    scheduler._COUNT_CACHE.clear()
    with mock.patch("es2arc.es_source.daily_counts", return_value=counts),          mock.patch("es2arc.es_source.oldest_day", return_value=first - dt.timedelta(days=1)),          mock.patch("es2arc.es_source.make_client"):
        assert len([r for r in scheduler.at_risk(today) if r["tenant_id"] == "proja"]) == 2

    # ES silmiyorsa (ILM yok) uyarı yok
    t = catalog.get_tenant("proja")
    t.retention.es_deletes = False
    catalog.upsert_tenant(t)
    try:
        assert [r for r in scheduler.at_risk(today) if r["tenant_id"] == "proja"] == []
    finally:
        t.retention.es_deletes = True
        catalog.upsert_tenant(t)


def test_overview_and_capacity(client):
    from unittest import mock
    login(client, "boss")
    with mock.patch("es2arc.overview._es_last_day", return_value={"day": None, "error": "test"}), \
         mock.patch("es2arc.scheduler._es_counts", return_value=None):
        o = client.get("/api/overview").json()
    assert {"totals", "attention", "running", "workers", "freshness", "daily", "projection", "storage"} <= set(o)
    assert any(f["tenant_id"] == "proja" for f in o["freshness"])
    assert client.put("/api/settings/storage-capacity", headers=H, json={"gb": 1000}).json()["gb"] == 1000
    login(client, "reader")
    assert client.put("/api/settings/storage-capacity", headers=H, json={"gb": 1}).status_code == 403


def test_hard_abort_for_recompact(client):
    import threading, time
    from unittest import mock
    from es2arc import tasks
    login(client, "boss")
    with catalog_connect() as conn:
        conn.execute("UPDATE tasks SET status='done' WHERE status IN ('queued','running','paused')")
    tid = client.post("/api/tasks", headers=H, json={"kind": "recompact", "tenant": "proja", "source": "prod-es",
                                                      "date_from": "2026-07-01", "date_to": "2026-07-01"}).json()["id"]
    task = tasks.claim_next("test", ("recompact",))
    exited = threading.Event()

    def long_running(_task):  # sıkıştırma C içinde uzun süre meşgul
        tasks._heartbeat(tid, {"day": "2026-07-01", "message": "1/50 dosya"})
        exited.wait(15)

    def fake_exit(code):
        exited.set()
        raise SystemExit(code)

    with mock.patch("es2arc.tasks._run_task", long_running), mock.patch("es2arc.tasks.os._exit", fake_exit):
        runner = threading.Thread(target=tasks.run_task, args=(task,))
        runner.start()
        time.sleep(0.5)
        assert client.post(f"/api/tasks/{tid}/abort", headers=H).status_code == 200
        start = time.monotonic()
        assert exited.wait(10), "hemen durdur 10 sn içinde uygulanmadı"
        assert time.monotonic() - start < 6
        runner.join(5)
    t = client.get(f"/api/tasks/{tid}").json()
    assert t["status"] == "paused" and t["results"][-1]["status"] == "aborted"


def test_overview_layout_per_user(client):
    login(client, "reader")
    assert client.get("/api/me/layout/overview").json()["items"] is None
    items = [{"id": "freshness", "span": 12, "hidden": False}, {"id": "stats", "span": 6, "hidden": True}]
    assert client.put("/api/me/layout/overview", headers=H, json={"items": items}).status_code == 200
    assert client.get("/api/me/layout/overview").json()["items"] == items
    assert client.put("/api/me/layout/overview", headers=H, json={"items": [{"id": "x", "span": 7}]}).status_code == 422
    login(client, "boss")
    assert client.get("/api/me/layout/overview").json()["items"] is None   # kullanıcıya özel
    login(client, "reader")
    client.delete("/api/me/layout/overview", headers=H)
    assert client.get("/api/me/layout/overview").json()["items"] is None


def test_resources_series_and_trend(client):
    login(client, "reader")
    with catalog_connect() as conn:
        conn.execute("DELETE FROM resource_samples")
        # eski konteyner (eğilime girmemeli) + şimdiki konteyner: günde ~100 MB büyüyor
        conn.execute("INSERT INTO resource_samples (at, role, host, mem_bytes, anon_bytes, cpu_pct) "
                     "VALUES (now() - interval '3 days', 'web', 'eski', 900000000, 900000000, 1)")
        for h in range(48, -1, -6):
            anon = 200_000_000 + (48 - h) * 100_000_000 // 24
            conn.execute("INSERT INTO resource_samples (at, role, host, mem_bytes, anon_bytes, cpu_pct) "
                         "VALUES (now() - make_interval(hours => %s), 'web', 'yeni', %s, %s, 2.5)", (h, anon + 10, anon))
    r = client.get("/api/resources?days=7").json()
    assert {p["role"] for p in r["points"]} == {"web"}
    (trend,) = r["trends"]
    assert trend["samples"] == 9
    assert 90_000_000 < trend["bytes_per_day"] < 110_000_000


def test_integrity_report(client):
    import datetime as dt
    from es2arc import catalog
    login(client, "reader")
    with catalog_connect() as conn:
        conn.execute("DELETE FROM es_indices")
        conn.execute("""INSERT INTO es_indices (tenant_id, source_name, index_name, docs, pri_bytes, store_bytes, days)
                        VALUES ('proja', 'prod-es', 'logs-2025-02', 30, 1, 1, '{"2025-02-03": 10, "2025-02-05": 20}')""")
    jid = catalog.start_job("proja", "prod-es", dt.date(2025, 2, 3))
    catalog.finish_job(jid, status="empty", es_count=0, rows_written=0)
    jid = catalog.start_job("proja", "prod-es", dt.date(2025, 2, 4))
    catalog.finish_job(jid, status="failed", error="ES zaman aşımı")
    body = {"tenant": "proja", "source": "prod-es", "month": "2025-02"}
    r = client.post("/api/reports/integrity", headers=H, json=body).json()
    by = {x["day"]: x for x in r["rows"]}
    assert len(r["rows"]) == 28
    assert by["2025-02-03"]["state"] == "empty"
    assert by["2025-02-04"]["state"] == "failed" and by["2025-02-04"]["error"] == "ES zaman aşımı"
    assert by["2025-02-05"]["state"] == "not_archived" and by["2025-02-05"]["es_count"] == 20
    assert by["2025-02-06"]["state"] == "no_data"
    assert r["summary"]["not_archived"] == 1 and r["summary"]["failed"] == 1 and not r["summary"]["complete"]
    csv_text = client.post("/api/reports/integrity", headers=H, json={**body, "format": "csv"}).text
    assert "es2arc integrity report" in csv_text and "2025-02-05,not_archived,20" in csv_text
    assert client.post("/api/reports/integrity", headers=H, json={**body, "month": "2025-13"}).status_code == 422


def test_paged_lists(client):
    login(client, "boss")
    body = {"kind": "verify", "tenant": "proja", "source": "prod-es", "date_from": "2025-01-01", "date_to": "2025-01-01"}
    ids = [client.post("/api/tasks", headers=H, json=body).json()["id"] for _ in range(5)]
    client.post(f"/api/tasks/{ids[0]}/cancel", headers=H)
    page = client.get("/api/tasks?limit=2&offset=0").json()
    assert [t["id"] for t in page["items"]] == sorted(ids, reverse=True)[:2]
    assert page["total"] == page["counts"]["all"] >= 5
    assert client.get("/api/tasks?limit=2&offset=2").json()["items"][0]["id"] == sorted(ids, reverse=True)[2]
    done = client.get("/api/tasks?group=done&limit=50").json()
    assert ids[0] in [t["id"] for t in done["items"]] and all(t["status"] in ("done", "cancelled") for t in done["items"])
    act = client.get("/api/audit/activity?limit=3").json()
    assert len(act["items"]) == 3 and act["total"] >= 6
    assert client.get("/api/audit/activity?limit=3&offset=3").json()["items"][0]["id"] != act["items"][0]["id"]
    assert "total" in client.get("/api/audit/searches?limit=5").json()


def test_calendar_accepts_multi_year_range(client):
    login(client, "reader")
    assert client.get("/api/calendar?tenant=proja&date_from=2023-06-01&date_to=2026-11-02").status_code == 200
    assert client.get("/api/calendar?tenant=proja&date_from=2010-01-01&date_to=2026-11-02").status_code == 400


def test_restore_task_create(client):
    login(client, "boss")
    body = {"kind": "restore", "tenant": "proja", "source": "prod-es", "date_from": "2025-02-01",
            "date_to": "2025-02-02", "index_prefix": "restored-"}
    tid = client.post("/api/tasks", headers=H, json=body).json()["id"]
    opts = client.get(f"/api/tasks/{tid}").json()["options"]
    assert opts["target"] is None and opts["index_prefix"] == "restored-"
    assert client.post("/api/tasks", headers=H, json={**body, "target": "yok"}).status_code == 400
    assert client.post("/api/tasks", headers=H, json={**body, "index_prefix": "Büyük*"}).status_code == 422
    assert client.post(f"/api/tasks/{tid}/cancel", headers=H).status_code == 200


def test_security_headers_and_no_openapi(client):
    r = client.get("/api/meta")
    assert r.headers["Strict-Transport-Security"].startswith("max-age=")
    assert "default-src 'self'" in r.headers["Content-Security-Policy"]
    assert client.get("/openapi.json").status_code in (404, 200, 503) and "openapi" not in client.get("/openapi.json").text


def test_es_days_and_search_progress(client):
    login(client, "reader")
    with catalog_connect() as conn:
        conn.execute("DELETE FROM es_indices")
        conn.execute("""INSERT INTO es_indices (tenant_id, source_name, index_name, docs, pri_bytes, store_bytes, days)
                        VALUES ('proja', 'prod-es', 'a', 3, 1, 1, '{"2025-02-03": 1, "2025-02-04": 0}'),
                               ('proja', 'prod-es', 'b', 2, 1, 1, '{"2025-02-03": 2}')""")
    assert client.get("/api/es-days?tenant=proja&source=prod-es").json() == {"2025-02-03": 3}
    assert client.get("/api/search/progress?search_id=yok").json() == {"running": False}
    assert client.post("/api/search/cancel", headers=H, json={"search_id": "yok"}).json() == {"cancelled": False}


def test_overview_reports_missing_days_and_backup(client):
    login(client, "reader")
    with catalog_connect() as conn:
        conn.execute("DELETE FROM es_indices")
        conn.execute("""INSERT INTO es_indices (tenant_id, source_name, index_name, docs, pri_bytes, store_bytes, days)
                        VALUES ('proja', 'prod-es', 'c', 5, 1, 1, '{"2025-05-10": 5}')""")
    o = client.get("/api/overview").json()
    kinds = [a["kind"] for a in o["attention"]]
    assert "catalog_backup" in kinds  # test veritabanında hiç yedek yok
    f = next(x for x in o["freshness"] if x["tenant_id"] == "proja")
    assert f["missing_days"] == 1 and f["first_missing"] == "2025-05-10"
    # İlerleme: ES'te 1 gün var, hiçbiri arşivde değil
    assert f["done_days"] == f["target_days"] - 1 and f["data_first_day"] <= "2025-05-10"
    assert f["es_first_day"] == f["es_data_last_day"] == "2025-05-10"
    assert f["rate_per_day"] >= 0 and (f["eta"] is None or f["eta"] >= dt.date.today().isoformat())


def test_wizard_apply_secret_and_tests(client, monkeypatch):
    import base64
    from es2arc import catalog, secrets
    import fnmatch
    from unittest import mock
    from es2arc import es_source
    monkeypatch.setenv("ES2ARC_SECRET_KEY", base64.b64encode(os.urandom(32)).decode())
    names = ["app-prod-2026-01", "app-size-2026-01", "app-two-2026-01"]
    fake = mock.MagicMock()
    fake.cat.indices.side_effect = lambda index, **kw: [{"index": n} for n in names if fnmatch.fnmatchcase(n, index)]
    monkeypatch.setattr(es_source, "connect_es", lambda *a, **kw: fake)
    login(client, "boss")
    assert client.get("/api/meta").json()["secrets"] is True
    day = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=3)).isoformat()
    body = {
        "connection": {"url": "http://10.9.9.9:9200/", "auth_type": "basic", "username": "elastic", "secret": "s3cr3t-pw"},
        "tenant_id": "wiz", "new_tenant": True, "tenant_name": "Sihirbaz", "archive_years": 3, "lock": "governance",
        "sources": [
            {"name": "app-prod", "indices": "app-prod-20*", "profile": "serilog", "parallel_slices": 2, "batch_size": 500,
             "fields": {"src_ip": ["fields.IP_ADDRESS"]}, "test_day": day},
            {"name": "app-size", "indices": "app-size-20*", "profile": "serilog"},
        ],
    }
    r = client.post("/api/wizard/apply", headers=H, json=body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["tenant"] == "wiz" and [x["source"] for x in out["tasks"]] == ["app-prod"]
    cfg = catalog.get_tenant("wiz")
    assert cfg.storage.bucket == "arc-wiz" and cfg.retention.archive_years == 3 and not cfg.retention.es_deletes
    src = cfg.source("app-prod")
    assert src.url == "http://10.9.9.9:9200" and src.parallel_slices == 2 and not src.schedule.enabled
    assert src.schedule.backfill_all and not src.maintenance.auto_delete
    ref = src.auth.password_secret
    assert ref == "es/wiz/10.9.9.9:9200" and src.auth.password_env is None
    assert src.auth.password() == "s3cr3t-pw"  # şifreli saklandı, çözülebiliyor
    with catalog_connect() as conn:
        raw = conn.execute("SELECT ciphertext FROM secrets WHERE name=%s", (ref,)).fetchone()["ciphertext"]
    assert b"s3cr3t-pw" not in bytes(raw)
    # API yanıtlarında ve etkinlik kaydında değer yok
    assert "s3cr3t-pw" not in client.get("/api/tenants/wiz").text
    assert "s3cr3t-pw" not in client.get("/api/audit/activity").text
    task = client.get(f"/api/tasks/{out['tasks'][0]['task_id']}").json()
    assert task["kind"] == "export" and task["options"]["then"] == ["recompact"]

    # aynı proje yeniden oluşturulamaz; mevcut projeye kayıtlı şifreyle kaynak eklenir
    assert client.post("/api/wizard/apply", headers=H, json=body).status_code == 409
    add = {**body, "new_tenant": False, "connection": {**body["connection"], "secret": None, "tenant": "wiz"},
           "sources": [{"name": "app-two", "indices": "app-two-20*"}], "run_tests": False}
    assert client.post("/api/wizard/apply", headers=H, json=add).status_code == 200
    assert catalog.get_tenant("wiz").source("app-two").auth.password_secret == ref
    dup = {**add, "sources": [{"name": "app-two", "indices": "x-*"}]}
    assert client.post("/api/wizard/apply", headers=H, json=dup).status_code == 400
    # desen metni farklı ama aynı indeksleri kapsıyor: aynı veri iki kez arşivlenirdi
    overlap = {**add, "sources": [{"name": "app-prod-again", "indices": "app-prod-*"}]}
    r = client.post("/api/wizard/apply", headers=H, json=overlap)
    assert r.status_code == 409 and "app-prod" in r.json()["detail"]
    assert "app-prod-again" not in [s.name for s in catalog.get_tenant("wiz").sources]
    # gelecek deneme günü reddedilir
    future = {**add, "sources": [{"name": "app-three", "indices": "y-*", "test_day": "2999-01-01"}]}
    assert client.post("/api/wizard/apply", headers=H, json=future).status_code == 400

    # şifre değiştirme: bütün kaynaklar aynı kayda bağlı kalır, yeni değer çözülür
    r = client.post("/api/tenants/wiz/es-secret", headers=H, json={"url": "http://10.9.9.9:9200", "value": "yeni-pw"})
    assert r.status_code == 200 and "yeni-pw" not in r.text
    assert catalog.get_tenant("wiz").source("app-size").auth.password() == "yeni-pw"
    # kayıt adı başka bir adın altına taşınırsa çözülmez (AAD)
    with catalog_connect() as conn:
        row = conn.execute("SELECT nonce, ciphertext FROM secrets WHERE name=%s", (ref,)).fetchone()
        conn.execute("INSERT INTO secrets (name, nonce, ciphertext) VALUES ('es/x/y:1', %s, %s) "
                     "ON CONFLICT (name) DO UPDATE SET nonce=EXCLUDED.nonce, ciphertext=EXCLUDED.ciphertext",
                     (row["nonce"], row["ciphertext"]))
    with pytest.raises(Exception):
        secrets.get("es/x/y:1")
    # izleyici sihirbazı kullanamaz
    login(client, "reader")
    assert client.post("/api/discover", headers=H, json=body["connection"]).status_code == 403
    assert client.post("/api/wizard/apply", headers=H, json=add).status_code == 403


def test_failed_task_redone_later_is_not_attention():
    from es2arc.overview import _redone
    D = dt.date
    failed = {"id": 10, "kind": "export", "tenant_id": "t", "source_name": "s", "date_from": D(2026, 10, 15),
              "date_to": D(2026, 10, 15), "status": "failed"}
    ok = {**failed, "id": 11, "status": "done", "days_failed": 0}
    assert _redone(failed, [failed, ok])
    assert not _redone(failed, [failed, {**ok, "source_name": "x"}])          # başka kaynak
    assert not _redone(failed, [failed, {**ok, "days_failed": 1}])            # tekrarında da hata
    assert not _redone(failed, [failed, {**ok, "id": 9}])                     # önceki iş telafi sayılmaz
    assert not _redone(failed, [failed, {**ok, "date_to": D(2026, 10, 14), "date_from": D(2026, 10, 14)}])


def test_expire_deletes_only_days_past_retention(client, monkeypatch):
    from es2arc import catalog, expire, storage
    purged = []
    monkeypatch.setattr(storage, "purge", lambda st, path: purged.append(path) or 1)
    now = dt.datetime(2026, 11, 26, tzinfo=dt.timezone.utc)
    with catalog.connect() as conn:  # önceki testlerden kalan açık işler kaynağı meşgul gösterir
        conn.execute("UPDATE tasks SET status='cancelled' WHERE status IN ('queued','running','paused')")
        conn.execute("DELETE FROM settings WHERE key=%s", (expire.SETTING,))
    ids = {}
    for day in (dt.date(2021, 6, 1), dt.date(2021, 11, 1), dt.date(2021, 1, 5)):
        ids[day] = catalog.start_job("proja", "prod-es", day)
        catalog.finish_job(ids[day], status="verified", rows_written=10, bytes_written=100)
    # 2021-01-05 kilidi elle uzatılmış: silinmez
    catalog.set_job_lock(ids[dt.date(2021, 1, 5)], now + dt.timedelta(days=10))
    # 2021-11-01: 5 yıl + 30 gün dolmadı (kilit 2026-11-02, silme 2026-12-02)
    assert expire.run(now, dry_run=True)["days"] == [("proja", "prod-es", "2021-06-01")]

    t = catalog.get_tenant("proja")
    t.retention.delete_expired = False
    catalog.upsert_tenant(t)
    assert expire.run(now)["due"] == 0 and not purged
    t.retention.delete_expired = True
    catalog.upsert_tenant(t)

    res = expire.run(now)
    assert res["expired"] == 1 and res["bytes"] == 100 and not res["failed"]
    assert purged == ["arc-proja/source=prod-es/date=2021-06-01/",
                      "arc-proja/_search-index/source=prod-es/date=2021-06-01.parquet"]
    with catalog.connect() as conn:
        st = {r["day"]: (r["status"], r["expired_at"] is not None, r["rows_written"]) for r in conn.execute(
            "SELECT day, status, expired_at, rows_written FROM export_jobs WHERE tenant_id='proja' AND day < '2022-01-01'").fetchall()}
        act = conn.execute("SELECT detail FROM activity_log WHERE action='archive_expire'").fetchall()
    assert st[dt.date(2021, 6, 1)] == ("expired", True, 10)
    assert st[dt.date(2021, 11, 1)][0] == "verified" and st[dt.date(2021, 1, 5)][0] == "verified"
    assert act[-1]["detail"]["day"] == "2021-06-01"
    # Bugün tekrar çalışmaz; silinen gün yeniden aktarılacak gün sayılmaz
    assert expire.run_daily(now) is not None and expire.run_daily(now) is None
    from es2arc.scheduler import DONE
    assert "expired" in DONE


def test_login_throttle_is_per_user_and_ip():
    from es2arc.web.app import _LoginThrottle
    t = _LoginThrottle(limit=3, ip_limit=6)
    assert all(t.attempt("admin", "1.1.1.1") for _ in range(3))
    assert not t.attempt("admin", "1.1.1.1")          # locked for this address
    assert t.attempt("admin", "2.2.2.2")              # but not for the real admin elsewhere
    assert t.attempt("bob", "1.1.1.1") and t.attempt("eve", "1.1.1.1")
    assert not t.attempt("zed", "1.1.1.1")            # spraying from one address stops
    t.success("admin", "2.2.2.2")
    assert t.attempt("admin", "2.2.2.2")
    # Guessing one user's password from many addresses stops too.
    t = _LoginThrottle(limit=3, ip_limit=6, user_limit=4)
    assert all(t.attempt("admin", f"9.9.9.{i}") for i in range(4))
    assert not t.attempt("admin", "9.9.9.200") and t.attempt("bob", "9.9.9.200")


def test_tls_downgrade_rules():
    from es2arc.web.app import _tls_at_least
    https = ("https", True, None)
    assert _tls_at_least(https, https) and _tls_at_least(("https", True, None), ("https", True, "/ca.pem"))
    assert not _tls_at_least(("http", True, None), https)
    assert not _tls_at_least(("https", False, None), https)
    assert not _tls_at_least(("https", True, "/other.pem"), ("https", True, "/ca.pem"))
    assert _tls_at_least(https, ("http", False, None))


def test_csv_export_neutralizes_formulas():
    import io

    from es2arc.web.app import _csv_writer
    buf = io.StringIO()
    _csv_writer(buf).writerow(['=HYPERLINK("http://x")', "+1", "-cmd", "@SUM(A1)", "ok", 5, -3])
    assert buf.getvalue().strip() == """"'=HYPERLINK(""http://x"")",'+1,'-cmd,'@SUM(A1),ok,5,-3"""


def test_trusted_proxy_resolves_names_right_after_boot(monkeypatch):
    from types import SimpleNamespace

    from es2arc.web import app as web
    monkeypatch.setattr(web, "time", SimpleNamespace(monotonic=lambda: 5.0))   # 5 s after boot
    assert web._TrustedProxy(None, "localhost").trusted("127.0.0.1")


def test_trusted_proxy_only_rewrites_from_trusted_addresses():
    import asyncio

    from es2arc.web.app import _TrustedProxy
    seen = {}

    async def inner(scope, receive, send):
        seen.update(client=scope["client"][0], scheme=scope["scheme"])

    def call(client_ip, spec):
        scope = {"type": "http", "client": (client_ip, 1), "scheme": "http",
                 "headers": [(b"x-forwarded-for", b"6.6.6.6, 1.2.3.4"), (b"x-forwarded-proto", b"https")]}
        asyncio.run(_TrustedProxy(inner, spec)(scope, None, None))
        # uvicorn's access log reads the server's own scope, so it must carry the rewritten client too.
        assert scope["client"][0] == seen["client"]
        return seen["client"], seen["scheme"]
    assert call("172.18.0.5", "172.18.0.5") == ("1.2.3.4", "https")   # rightmost entry, from the proxy
    assert call("172.18.0.9", "172.18.0.5") == ("172.18.0.9", "http")  # anyone else: headers ignored
    assert call("127.0.0.1", "localhost") == ("1.2.3.4", "https")     # host names are resolved
    assert call("172.18.0.5", "") == ("172.18.0.5", "http")


def test_export_retry_halves_batch_after_memory_failure(client, monkeypatch):
    """A day whose slice runs out of memory is retried with half the batch; a later job starts the
    same day from the last size, and other days keep the configured size."""
    from es2arc import catalog, tasks
    from es2arc.exporter import ExportResult

    src = catalog.get_tenant("proja").sources[0]
    monkeypatch.setattr(tasks, "RETRY_DELAY_SECONDS", 0)
    seen = []

    def run(fail_until):
        def fake(tenant, source, day, **kw):
            seen.append((day.day, source.batch_size))
            if source.batch_size > fail_until.get(day.day, 0):
                return ExportResult(day=day, status="failed", error="slice lost", memory=True)
            return ExportResult(day=day, status="verified", rows=1)
        return fake

    day = dt.date(2026, 9, 10)
    tid = tasks.create_task("export", "proja", src.name, day, day + dt.timedelta(days=1),
                            {"retries": 2, "on_error": "continue"}, "test")
    # Day 10 passes only at an eighth of the batch: this job tries 1, 1/2 and 1/4 and gives up.
    # Day 11 passes at once, at the configured size.
    b = src.batch_size
    monkeypatch.setattr("es2arc.exporter.export_day", run({10: b // 8, 11: b}))
    tasks.run_task(tasks.get_task(tid))
    assert seen == [(10, b), (10, b // 2), (10, b // 4), (11, b)]
    last = {r["day"]: r for r in tasks.get_task(tid)["results"]}
    assert last["2026-09-10"]["next_batch"] == b // 8 and last["2026-09-11"]["batch_size"] == b

    seen.clear()
    tid = tasks.create_task("export", "proja", src.name, day, day, {"retries": 2}, "test")
    tasks.run_task(tasks.get_task(tid))
    assert seen == [(10, b // 8)]                          # picks up where the earlier job stopped
    assert tasks.get_task(tid)["results"][-1]["status"] == "verified"

    # Other failures do not touch the batch.
    seen.clear()
    def plain(tenant, source, day, **kw):
        seen.append(source.batch_size)
        return ExportResult(day=day, status="failed", error="ES down")
    monkeypatch.setattr("es2arc.exporter.export_day", plain)
    tid = tasks.create_task("export", "proja", src.name, day + dt.timedelta(days=5), day + dt.timedelta(days=5),
                            {"retries": 1}, "test")
    tasks.run_task(tasks.get_task(tid))
    assert seen == [b, b]
