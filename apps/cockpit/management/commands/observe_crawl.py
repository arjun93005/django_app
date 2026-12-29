"""Run the normal DemoShop crawl with every step reported to the cockpit.

The production code paths are used unchanged; this only attaches observers
(a visible Chrome, HTTP hooks, a SQL wrapper, a before/after price diff) and
pauses before each API page so a human can follow along.
"""

import time

from django.core.management.base import BaseCommand
from django.db import connection
from selenium.webdriver.support.ui import WebDriverWait

from apps.analytics.services import refresh_daily_category_stats
from apps.catalog.models import Product
from apps.cockpit import trace
from apps.crawler import runner
from apps.crawler.browser import chrome_driver
from apps.crawler.discovery import NetworkRecorder
from apps.crawler.http import build_http_client
from apps.crawler.models import CrawlRun, Source
from apps.crawler.pipeline import IngestionPipeline
from apps.crawler.sources.demo_shop import SESSION_COOKIE, DemoShopSource

# First match wins: what each statement means, in plain words.
SQL_MEANING = [
    ("INSERT INTO catalog_product ", "Upsert this page of products"),
    ("INSERT INTO catalog_pricepoint", "Add history rows, only where price or stock changed"),
    ('INSERT INTO "crawler_crawlrun"', "Create the crawl run (status: running)"),
    ('INSERT INTO "catalog_category"', "Make sure the categories exist"),
    ("REFRESH MATERIALIZED", "Recalculate daily category statistics"),
    ("pg_try_advisory", "Take a lock so only one refresh runs"),
    ('SET "checkpoint"', "Save the cursor, so a crash can resume here"),
    ('SET "status"', "Mark the run as finished"),
    ('SET "last_run_started_at"', "Remember when this source was last crawled"),
    ("http_status", "Add HTTP status codes to the run's totals"),
    ('UPDATE "crawler_crawlrun"', "Add to the run's counters"),
]


def watch_sql(execute, sql, params, many, context):
    start = time.perf_counter()
    result = execute(sql, params, many, context)
    ms = (time.perf_counter() - start) * 1000
    text = " ".join(sql.split())
    if not text.startswith(("SAVEPOINT", "RELEASE")):
        meaning = next((label for needle, label in SQL_MEANING if needle in text), "Read / housekeeping")
        trace.emit("sql", meaning, ms=round(ms, 1), rows=context["cursor"].rowcount, detail=text[:900])
    return result


class ObservedSessions:
    """Same job as BrowserSessionProvider, with a visible window and commentary."""

    headless = False
    hold = 4.0

    def __init__(self, base_url: str):
        self.base_url = base_url

    def new_session(self) -> dict[str, str]:
        trace.emit("chrome", "Selenium is starting Chrome")
        with chrome_driver(headless=self.headless, block_images=False, capture_network=True) as driver:
            recorder = NetworkRecorder(driver)
            trace.emit("chrome", f"Chrome opens {self.base_url}")
            driver.get(self.base_url)
            WebDriverWait(driver, 30).until(lambda d: d.get_cookie(SESSION_COOKIE))
            recorder.wait_for_idle(quiet_seconds=1.0)
            for call in recorder.api_calls():
                note = {
                    ("GET", "/api/v2/bootstrap"): "the shop sends a JavaScript puzzle",
                    ("POST", "/api/v2/bootstrap"): "the page sends its answer and gets a session cookie",
                }.get((call.method, call.path), "the page loads its first products, with a signed request")
                trace.emit("chrome", f"{call.method} {call.path} -> {call.status}: {note}")
            driver.save_screenshot(str(trace.SCREENSHOT))
            cookies = {c["name"]: c["value"] for c in driver.get_cookies()}
            trace.emit("chrome", f"Copied session cookie {SESSION_COOKIE} (value hidden)")
            time.sleep(self.hold)
        trace.emit("chrome", "Chrome closed. Python takes over with plain HTTP")
        return cookies


class ObservedPipeline(IngestionPipeline):
    def _write(self, items):
        skus = [i.external_id for i in items]
        before = dict(
            Product.objects.filter(source=self.source, external_id__in=skus).values_list("external_id", "current_price")
        )
        result = super()._write(items)
        diffs = [
            {"sku": i.external_id, "title": i.title, "old": before.get(i.external_id), "new": i.price}
            for i in items
            if before.get(i.external_id) != i.price
        ]
        trace.emit(
            "change",
            f"Compared {len(items)} products: {len(diffs)} new prices, {result.price_changes} history rows added",
            diffs=diffs,
        )
        return result


class Command(BaseCommand):
    help = "Crawl DemoShop with every step visible in the cockpit (/cockpit/)."

    def add_arguments(self, parser):
        parser.add_argument("--pace", type=float, default=1.5, help="seconds to pause before each API page")
        parser.add_argument("--headless", action="store_true", help="don't show the Chrome window")

    def handle(self, *args, **opts):
        trace.reset()
        ObservedSessions.headless = opts["headless"]
        DemoShopSource.session_provider_factory = ObservedSessions
        runner.IngestionPipeline = ObservedPipeline
        source = Source.objects.get(slug="demo_shop")
        started: dict[int, float] = {}

        def on_request(request):
            if request.url.path != "/robots.txt":
                time.sleep(opts["pace"])
            signature = request.headers.get("X-DS-S", "")
            trace.emit(
                "http",
                f"-> {request.method} {request.url.raw_path.decode()}",
                detail=f"signature {signature[:16]}... at {request.headers['X-DS-T']}" if signature else "",
            )
            started[id(request)] = time.perf_counter()

        def on_response(response):
            response.read()
            ms = (time.perf_counter() - started.pop(id(response.request))) * 1000
            is_json = "json" in response.headers.get("content-type", "")
            count = len(response.json().get("data", [])) if is_json else 0
            what = f"{count} products" if count else f"{len(response.content)} bytes"
            trace.emit("http", f"<- {response.status_code} {what}", ms=round(ms, 1))

        run = None
        try:
            with connection.execute_wrapper(watch_sql):
                trace.emit("stage", "Crawl started")
                run = runner.start_run(source, trigger="cockpit")
                with build_http_client(source) as http:
                    http._client.event_hooks = {"request": [on_request], "response": [on_response]}
                    runner.run_stream(run, http=http)
                run = runner.finalize_run(run.pk)
                refresh_daily_category_stats()
            trace.emit(
                "done",
                f"Run #{run.pk} {run.status}: {run.items_scraped} products, {run.price_changes} history rows added",
            )
        except BaseException as exc:
            if isinstance(run, CrawlRun):
                runner.fail_run(run.pk, repr(exc))
            trace.emit("error", f"{exc.__class__.__name__}: {str(exc)[:300]}")
            raise
