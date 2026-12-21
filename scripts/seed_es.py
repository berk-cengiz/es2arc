"""Writes fake logs for two tenants into the local test ES.

- proja: ECS format (nested fields), data stream logs-proja-default
  (ES 8's built-in logs-*-* template turns this name into a data stream automatically)
- projb: flat, application-specific field names, monthly index applog-projb-YYYY.MM

Usage: python scripts/seed_es.py [--url http://localhost:19200] [--days 3] [--per-day 20000]
"""

from __future__ import annotations

import argparse
import os
import datetime as dt
import random
import uuid

from elasticsearch import Elasticsearch, helpers

APPS = ["portal", "payment-api", "identity", "reporting"]
ACTIONS = ["login", "logout", "view", "click", "download", "update", "delete", "export"]
PATHS = ["/", "/account", "/reports", "/reports/monthly", "/checkout", "/settings", "/api/v1/documents"]
USERS = [f"user{i:03d}" for i in range(250)]
IPS = [f"10.{random.randint(0, 3)}.{random.randint(0, 255)}.{random.randint(1, 254)}" for _ in range(400)]
A_STREAM = "logs-proja-default"
LEVELS = ["INFO"] * 8 + ["WARN", "ERROR"]
AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_6) AppleWebKit/605.1.15 Safari/605.1.15",
    "okhttp/4.12.0",
]


def _ts(day: dt.date) -> dt.datetime:
    start = dt.datetime.combine(day, dt.time.min, tzinfo=dt.timezone.utc)
    return start + dt.timedelta(seconds=random.uniform(0, 86399.999))


def ecs_doc(day: dt.date) -> dict:
    action, path, user = random.choice(ACTIONS), random.choice(PATHS), random.choice(USERS)
    status = random.choice([200] * 12 + [302, 404, 500])
    return {
        "@timestamp": _ts(day).isoformat().replace("+00:00", "Z"),
        "service": {"name": random.choice(APPS), "version": "2.4.1"},
        "host": {"name": f"app-{random.randint(1, 6):02d}"},
        "log": {"level": random.choice(LEVELS), "logger": "com.ard.web.RequestLogger"},
        "source": {"ip": random.choice(IPS)},
        "user": {"name": user},
        "event": {"action": action, "duration": random.randint(1_000_000, 900_000_000)},
        "url": {"original": f"{path}?page={random.randint(1, 20)}"},
        "http": {"request": {"method": random.choice(["GET", "POST"])},
                 "response": {"status_code": status}},
        "user_agent": {"original": random.choice(AGENTS)},
        "trace": {"id": uuid.uuid4().hex},
        "message": f"{user} {action} {path} -> {status}",
    }


def flat_doc(day: dt.date) -> dict:
    op, user = random.choice(ACTIONS), random.choice(USERS)
    return {
        "timestamp": _ts(day).isoformat(),
        "appName": "legacy-api",
        "machineName": f"srv-{random.randint(1, 3)}",
        "logLevel": random.choice(LEVELS),
        "clientIp": random.choice(IPS),
        "userName": user,
        "operation": op,
        "requestPath": random.choice(PATHS),
        "statusCode": str(random.choice([200, 200, 200, 400, 500])),
        "correlationId": str(uuid.uuid4()),
        "durationMs": random.randint(1, 3000),
        "msg": f"Operation completed: {op} ({user})",
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=os.environ.get("ES2ARC_TEST_ES_URL", "http://localhost:19200"))
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--per-day", type=int, default=20000)
    ap.add_argument("--start-days-ago", type=int, default=100,
                    help="How many days before today the first day is (keep it outside the ES retention period)")
    args = ap.parse_args()

    random.seed(42)
    es = Elasticsearch(args.url, request_timeout=120)
    today = dt.datetime.now(dt.timezone.utc).date()
    for i in range(args.days):
        day = today - dt.timedelta(days=args.start_days_ago - i)
        b_index = f"applog-projb-{day:%Y.%m}"
        es.options(ignore_status=400).indices.create(
            index=b_index, mappings={"properties": {"timestamp": {"type": "date"}}})
        actions = (
            [{"_index": A_STREAM, "_op_type": "create", "_source": ecs_doc(day)}
             for _ in range(args.per_day)]
            + [{"_index": b_index, "_source": flat_doc(day)} for _ in range(args.per_day // 4)]
        )
        ok, _ = helpers.bulk(es, actions, chunk_size=5000)
        print(f"{day}: {ok} documents ({A_STREAM}, {b_index})")
    es.indices.refresh(index="logs-proja-*,applog-projb-*")


if __name__ == "__main__":
    main()
