import json
import subprocess
import sys
import threading

import httpx
from django.conf import settings
from django.db import connection
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_POST

from apps.catalog.models import PricePoint, Product
from apps.core.cache import bump_namespace
from apps.crawler.models import CrawlRun

from . import trace

WATCHED = 10
_process: subprocess.Popen | None = None
_lock = threading.Lock()


def shop(method: str, path: str, **kwargs) -> httpx.Response:
    return httpx.request(method, settings.CRAWLER["DEMO_SHOP_URL"] + path, timeout=3, **kwargs)


def running() -> bool:
    return _process is not None and _process.poll() is None


@ensure_csrf_cookie
def page(request):
    return render(request, "cockpit/cockpit.html")


@require_POST
def start(request):
    global _process
    with _lock:
        if running():
            return JsonResponse({"error": "A crawl is already running"}, status=409)
        trace.reset()
        with open(trace.DIR / "crawl.log", "w", encoding="utf-8") as log:
            _process = subprocess.Popen(
                [sys.executable, "manage.py", "observe_crawl"], cwd=settings.BASE_DIR, stdout=log, stderr=log
            )
        process = _process

    def refresh_api_when_finished():
        process.wait()
        # Without Redis each process has its own cache, so clear this one's.
        bump_namespace("catalog")
        bump_namespace("analytics")

    threading.Thread(target=refresh_api_when_finished, daemon=True).start()
    return JsonResponse({"started": True})


@require_POST
def set_price(request):
    response = shop("POST", "/ops/price", json=json.loads(request.body))
    return JsonResponse(response.json(), status=response.status_code)


def screenshot(request):
    if not trace.SCREENSHOT.exists():
        raise Http404
    return FileResponse(open(trace.SCREENSHOT, "rb"), content_type="image/png")


def _comparison() -> dict:
    saved = {
        p["external_id"]: p
        for p in Product.objects.filter(source__slug="demo_shop").values(
            "id", "external_id", "current_price", "last_seen_at"
        )
    }
    try:
        live = shop("GET", "/ops/prices").json()["products"]
    except (httpx.HTTPError, ValueError, KeyError):
        return {"online": False, "rows": [], "differ": 0, "total": 0}
    rows = []
    for item in live:
        row = saved.get(item["sku"])
        db_cents = int(row["current_price"] * 100) if row else None
        rows.append({**item, "id": row and row["id"], "db": db_cents, "same": db_cents == item["cents"]})
    pinned = sorted(rows, key=lambda r: not r["manual"])[:WATCHED]  # prices you set come first
    return {"online": True, "rows": pinned, "differ": sum(not r["same"] for r in rows), "total": len(rows)}


def _database() -> dict:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pid, state, left(regexp_replace(query, '\\s+', ' ', 'g'), 110) FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid() ORDER BY state, pid LIMIT 8"
        )
        sessions = [{"pid": p, "state": s, "query": q} for p, s, q in cursor.fetchall()]
    history = PricePoint.objects.filter(product__source__slug="demo_shop")
    latest = history.select_related("product").order_by("-id")[:12]
    return {
        "history_rows": history.count(),
        "sessions": sessions,
        "latest": [
            {"id": p.id, "title": p.product.title, "price": p.price, "at": p.observed_at.timestamp()} for p in latest
        ],
    }


def state(request):
    events = trace.read()
    token = events[0]["t"] if events else 0
    after = int(request.GET.get("after", 0)) if request.GET.get("token") == str(token) else 0
    run = CrawlRun.objects.filter(source__slug="demo_shop").first()
    return JsonResponse(
        {
            "token": str(token),
            "next": len(events),
            "events": events[after:],
            "running": running(),
            "screenshot": trace.SCREENSHOT.stat().st_mtime if trace.SCREENSHOT.exists() else None,
            "run": run
            and {
                "id": run.pk,
                "status": run.status,
                "pages": run.pages_fetched,
                "items": run.items_scraped,
                "changes": run.price_changes,
            },
            "shop": _comparison(),
            "db": _database(),
        }
    )
