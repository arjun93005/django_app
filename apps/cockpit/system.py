"""What each part of the running system is doing right now, and buttons to give it work."""

import json
import threading
import time
from collections import Counter

import httpx
import psycopg
import redis
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.utils import timezone

from apps.catalog.models import PricePoint, Product
from apps.crawler.models import CrawlRun, FrontierURL, Source
from apps.crawler.tasks import start_crawl
from apps.exports.models import Export
from apps.exports.tasks import generate_export

SITE = "http://nginx"
WATCHED = 8
CROWD = 300


def _redis(url: str) -> redis.Redis:
    # The test settings use no Redis at all; nothing connects until it is used.
    url = url if url.startswith("redis") else "redis://"
    return redis.Redis.from_url(url, socket_timeout=1, socket_connect_timeout=0.5)


_cache = _redis(settings.REDIS_URL)
_queue = _redis(settings.CELERY_BROKER_URL)
_pool_lock = threading.Lock()
_pool_admin: psycopg.Connection | None = None

# First match wins: what each statement of a crawl is for, in plain words.
SQL_MEANING = [
    ("INSERT INTO catalog_product ", "Save a page of products"),
    ("INSERT INTO catalog_pricepoint", "Add price history, only where something changed"),
    ('INSERT INTO "crawler_frontierurl"', "Queue newly found links"),
    ("SKIP LOCKED", "Claim the next links, without two workers getting the same one"),
    ('INSERT INTO "crawler_crawlrun"', "Open a crawl run (refused if one is already running)"),
    ('SET "checkpoint"', "Save the position, so a crash can resume there"),
    ("REFRESH MATERIALIZED", "Recalculate the daily category statistics"),
    ('SET "status"', "Close the crawl run"),
    ('"last_run_started_at" IS NULL', "Scheduler: is any shop due?"),
]


class Unavailable(Exception):
    """A part that an action needs is switched off."""


# --- State ------------------------------------------------------------------
def queues() -> dict | None:
    try:
        waiting = _queue.lrange("crawl", 0, 199) + _queue.lrange("default", 0, 199)
        return {
            "crawl": _queue.llen("crawl"),
            "default": _queue.llen("default"),
            "working": _queue.hlen("unacked"),  # taken by a worker, not finished yet
            "names": Counter(json.loads(m)["headers"]["task"].rsplit(".", 1)[-1] for m in waiting).most_common(6),
            "cached": _cache.dbsize(),
        }
    except redis.RedisError:
        return None


def pool() -> dict | None:
    """Clients and server connections from PgBouncer's own statistics."""
    global _pool_admin
    if not settings.PGBOUNCER_URL:
        return None
    with _pool_lock:
        try:
            if _pool_admin is None:
                # Its admin console only speaks the simple query protocol.
                _pool_admin = psycopg.connect(
                    settings.PGBOUNCER_URL.rsplit("/", 1)[0] + "/pgbouncer",
                    autocommit=True,
                    connect_timeout=2,
                    cursor_factory=psycopg.ClientCursor,
                )
            cursor = _pool_admin.execute("SHOW POOLS")
            names = [column.name for column in cursor.description]
            rows = [dict(zip(names, row, strict=True)) for row in cursor if row[0] != "pgbouncer"]
        except psycopg.Error:
            _pool_admin = None
            return None
    return {
        "clients": sum(r["cl_active"] + r["cl_waiting"] for r in rows),
        "waiting": sum(r["cl_waiting"] for r in rows),
        "servers": sum(r["sv_active"] + r["sv_idle"] + r["sv_used"] for r in rows),
    }


def database() -> dict:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND backend_type = 'client backend'"
        )
        connections = cursor.fetchone()[0]
        cursor.execute(
            "SELECT left(query, 4000), calls, rows, total_exec_time FROM pg_stat_statements "
            "WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database()) "
            "AND query ~ '(catalog_|crawler_|analytics_)' AND query !~* '^(create|alter|drop|copy)'"
        )
        totals = {label: [0, 0, 0.0] for _, label in SQL_MEANING}
        for query, calls, rows, ms in cursor.fetchall():
            text = " ".join(query.split())
            label = next((label for needle, label in SQL_MEANING if needle in text), None)
            if label:
                total = totals[label]
                total[0], total[1], total[2] = total[0] + calls, total[1] + rows, total[2] + ms
    latest = PricePoint.objects.select_related("product").order_by("-id")[:12]
    return {
        "connections": connections,
        "products": Product.objects.count(),
        "history": PricePoint.objects.count(),
        "statements": [[label, *total] for label, total in totals.items()],
        "latest": [
            {"id": p.id, "title": p.product.title, "price": str(p.price), "at": p.observed_at.timestamp()}
            for p in latest
        ],
    }


def runs() -> list[dict]:
    return [
        {
            "id": r.pk,
            "source": r.source.slug,
            "trigger": r.trigger,
            "status": r.status,
            "pages": r.pages_fetched + r.pages_not_modified,
            "items": r.items_scraped,
            "changes": r.price_changes,
            "errors": r.errors,
            "started": r.started_at.timestamp(),
            "seconds": round(((r.finished_at or timezone.now()) - r.started_at).total_seconds(), 1),
        }
        for r in CrawlRun.objects.select_related("source").order_by("-id")[:8]
    ]


def links_left() -> int:
    return FrontierURL.objects.filter(status__in=["pending", "in_progress"], source__slug="books_toscrape").count()


def last_export() -> dict | None:
    export = Export.objects.order_by("-created_at").first()
    return export and {"status": export.status, "rows": export.row_count, "bytes": export.file_size}


def _shop(method: str, path: str, **kwargs) -> dict:
    response = httpx.request(method, settings.CRAWLER["DEMO_SHOP_URL"] + path, timeout=3, **kwargs)
    response.raise_for_status()
    return response.json()


def comparison() -> dict | None:
    """The shop's prices now, next to what the last crawl saved."""
    try:
        live = _shop("GET", "/ops/prices")["products"]
    except (httpx.HTTPError, ValueError, KeyError):
        return None
    saved = dict(Product.objects.filter(source__slug="demo_shop").values_list("external_id", "current_price"))
    rows = []
    for item in live:
        price = saved.get(item["sku"])
        db = None if price is None else round(price * 100)
        rows.append({**item, "db": db, "same": db == item["cents"]})
    return {
        "differ": sum(not r["same"] for r in rows),
        "total": len(rows),
        "rows": sorted(rows, key=lambda r: not r["manual"])[:WATCHED],  # prices you set come first
    }


# --- Actions: each one goes through the same path as real work ---------------
def _need_queue() -> None:
    try:
        _queue.ping()
    except redis.RedisError as exc:
        raise Unavailable("Redis is off, and it holds the job queue") from exc


def crawl(slug: str) -> str:
    _need_queue()
    source = Source.objects.get(slug=slug)
    start_crawl.delay(source.pk, trigger="cockpit")
    return f"Put a crawl of {slug} in the Redis queue"


def cockpit_user():
    """The account the cockpit's exports belong to. Without a password nobody can log in as it."""
    user, _ = get_user_model().objects.get_or_create(username="cockpit")
    if user.has_usable_password() or not user.is_active:
        user.set_unusable_password()
        user.is_active = True
        user.save()
    return user


def export_csv() -> str:
    _need_queue()
    export = Export.objects.create(requested_by=cockpit_user())
    generate_export.delay(str(export.pk))
    return "Put a CSV export in the Redis queue"


def visit(*, skip_nginx: bool) -> str:
    """Ten page views through the front door, and who answered them."""
    answered = Counter()
    # Nginx never serves its cache to a visitor who has a session cookie.
    cookies = {"sessionid": "cockpit"} if skip_nginx else {}
    started = time.perf_counter()
    with httpx.Client(base_url=SITE, cookies=cookies, timeout=10) as client:
        for n in range(10):
            try:
                response = client.get("/api/v1/products/", params={"page_size": 10 + n})
            except httpx.HTTPError:
                answered["nobody"] += 1
                continue
            if response.status_code != 200:
                answered[f"error {response.status_code}"] += 1
            elif response.headers.get("X-Cache-Status") in ("HIT", "STALE", "UPDATING"):
                answered["Nginx"] += 1
            else:
                answered["Redis" if response.headers.get("X-App-Cache") == "HIT" else "PostgreSQL"] += 1
    ms = (time.perf_counter() - started) * 1000
    return f"10 page visits in {ms:.0f} ms, answered by: " + ", ".join(f"{k} {v}" for k, v in answered.items())


def crowd() -> str:
    """Many clients that each keep a connection open but only query now and then."""
    served = []

    def client() -> None:
        try:
            with psycopg.connect(
                settings.PGBOUNCER_URL, autocommit=True, prepare_threshold=None, connect_timeout=20
            ) as conn:
                for _ in range(25):
                    conn.execute("SELECT pg_sleep(0.01)")
                    time.sleep(0.3)
            served.append(1)
        except psycopg.Error:
            pass

    threads = [threading.Thread(target=client) for _ in range(CROWD)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return f"{len(served)} of {CROWD} database clients served"


def set_price(sku: str, cents: int | None) -> str:
    _shop("POST", "/ops/price", json={"sku": sku, "cents": cents})
    return f"{sku} now costs ${cents / 100:.2f} in the shop" if cents else f"{sku} is back on automatic prices"


ACTIONS = {
    "crawl-shop": lambda: crawl("demo_shop"),
    "crawl-books": lambda: crawl("books_toscrape"),
    "export": export_csv,
    "visit": lambda: visit(skip_nginx=False),
    "visit-app": lambda: visit(skip_nginx=True),
    "crowd": crowd,
}
