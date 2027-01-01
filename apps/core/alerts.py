"""Is everything working, and who needs to know if not?

``find_problems`` looks at the running system from the outside; ``Watcher`` decides what
is worth a message: a problem seen ``STRIKES`` times in a row (a restart is not an
outage), once, and again when it is over.
"""

import logging
import shutil
import smtplib
import socket
import ssl
import time
from datetime import timedelta

import httpx
import redis
from django.conf import settings
from django.core.mail import send_mail
from django.db import DatabaseError, close_old_connections
from django.db.models import F
from django.db.models.functions import Now

from apps.crawler.models import CrawlRun, Source
from config.celery import app as celery_app

logger = logging.getLogger("pricelens.alerts")

STRIKES = 3
REMIND_AFTER = 24 * 3600
LATE_CRAWL = timedelta(minutes=15)
LONG_QUEUE = 200
FULL_DISK = 0.9
CERTIFICATE_DAYS = 7
WORKERS = {"crawler": "Crawl worker", "default": "General worker"}


# --- Checks: each returns {key: what is wrong} ------------------------------
def check_site() -> dict[str, str]:
    """Through Nginx and Django to the database, like a visitor."""
    try:
        response = httpx.get(settings.ALERTS["SITE_URL"] + "/readyz", timeout=10)
    except httpx.HTTPError as exc:
        return {"site": f"The website doesn't answer ({type(exc).__name__})."}
    if response.status_code == 503 and "database" in response.text:
        return {"site": "The website is up but can't reach the database."}
    return {} if response.is_success else {"site": f"The website answers with error {response.status_code}."}


def check_jobs() -> dict[str, str]:
    """Redis and the Celery workers."""
    try:
        with redis.Redis.from_url(settings.CELERY_BROKER_URL, socket_timeout=5, socket_connect_timeout=5) as queue:
            waiting = queue.llen("crawl") + queue.llen("default")
        answers = celery_app.control.inspect(timeout=5).ping() or {}
    except (redis.RedisError, OSError, celery_app.connection_for_read().connection_errors) as exc:
        return {"redis": f"Redis doesn't answer, so no crawl or export can start ({type(exc).__name__})."}
    alive = {name.partition("@")[0] for name in answers}
    problems = {f"worker-{name}": f"{label} doesn't answer." for name, label in WORKERS.items() if name not in alive}
    if waiting > LONG_QUEUE:
        problems["queue"] = f"{waiting} jobs are waiting in the queue."
    return problems


def check_crawls() -> dict[str, str]:
    problems = {}
    try:
        late = Source.objects.due().filter(last_run_started_at__lte=Now() - F("crawl_interval") - LATE_CRAWL)
        for source in late:
            problems[f"late-{source.slug}"] = f"The scheduled crawl of {source.slug} didn't start. Is beat running?"
        for source in Source.objects.filter(enabled=True):
            run = source.runs.exclude(status__in=CrawlRun.ACTIVE_STATUSES).first()
            if run and run.status == CrawlRun.Status.FAILED:
                why = run.error_message[:200] or "no reason was saved"
                problems[f"crawl-{source.slug}"] = f"The last crawl of {source.slug} (#{run.pk}) failed: {why}"
    except DatabaseError as exc:
        return {"database": f"The database can't be reached through PgBouncer ({type(exc).__name__})."}
    return problems


def check_backups() -> dict[str, str]:
    folder = settings.ALERTS["BACKUP_DIR"]
    try:
        newest = max((f.stat().st_mtime for f in folder.glob("pricelens-*.dump")), default=None)
        disk = shutil.disk_usage(folder)
    except OSError as exc:
        return {"backup": f"The backup folder can't be read ({type(exc).__name__})."}
    problems = {}
    if newest is None:
        problems["backup"] = "There is no database backup."
    elif (age := time.time() - newest) > settings.ALERTS["BACKUP_MAX_AGE"].total_seconds():
        problems["backup"] = f"The newest database backup is {age / 3600:.0f} hours old."
    if disk.used / disk.total > FULL_DISK:
        problems["disk"] = f"The disk is {disk.used / disk.total:.0%} full."
    return problems


def check_certificate() -> dict[str, str]:
    host, domain = settings.ALERTS["TLS_HOST"], settings.ALERTS["NAME"]
    if not host:
        return {}
    try:
        with (
            socket.create_connection((host, 443), timeout=10) as raw,
            ssl.create_default_context().wrap_socket(raw, server_hostname=domain) as tls,
        ):
            left = (ssl.cert_time_to_seconds(tls.getpeercert()["notAfter"]) - time.time()) / 86400
    except OSError as exc:  # also covers ssl.SSLError: expired, wrong name, not trusted
        return {"https": f"HTTPS doesn't work for {domain} ({getattr(exc, 'verify_message', '') or exc})."}
    return {"https": f"The HTTPS certificate ends in {left:.0f} days."} if left < CERTIFICATE_DAYS else {}


CHECKS = (check_site, check_jobs, check_crawls, check_backups, check_certificate)


def find_problems() -> dict[str, str]:
    close_old_connections()
    problems: dict[str, str] = {}
    for check in CHECKS:
        try:
            problems |= check()
        except Exception as exc:  # one broken check must not silence the others
            logger.exception("%s crashed", check.__name__)
            problems[check.__name__] = f"{check.__name__} itself crashed ({type(exc).__name__})."
    return problems


# --- Messages ---------------------------------------------------------------
def send(title: str, lines: list[str]) -> bool:
    """To every channel that is set up. True if it arrived somewhere, or the log is all there is."""
    alerts = settings.ALERTS
    title = f"[{alerts['NAME']}] {title}"
    text = "\n".join([title, *(f"- {line}" for line in lines)])
    logger.warning("%s", text.replace("\n", " "))
    sent = []
    if url := alerts["WEBHOOK_URL"]:
        # Discord calls it "content" (and allows 2000 characters), Slack and most others "text".
        field = "content" if "discord" in url else "text"
        try:
            sent.append(httpx.post(url, json={field: text[:1900]}, timeout=10).is_success)
        except (httpx.HTTPError, httpx.InvalidURL):
            sent.append(False)
        if not sent[-1]:
            logger.error("the alert webhook did not accept the message")  # its address is a secret
    if alerts["EMAIL_TO"]:
        try:
            send_mail(title, text, None, alerts["EMAIL_TO"])
            sent.append(True)
        except (smtplib.SMTPException, OSError) as exc:
            logger.error("the alert email could not be sent (%s)", type(exc).__name__)
            sent.append(False)
    return any(sent) or not sent


class Watcher:
    def __init__(self) -> None:
        self.strikes: dict[str, int] = {}
        self.told: dict[str, tuple[str, float]] = {}  # key -> (text, when)

    def update(self, problems: dict[str, str], now: float | None = None) -> None:
        now = time.time() if now is None else now
        self.strikes = {key: self.strikes.get(key, 0) + 1 for key in problems}
        new = {
            key: text
            for key, text in problems.items()
            if self.strikes[key] >= STRIKES and (key not in self.told or now - self.told[key][1] >= REMIND_AFTER)
        }
        if new and send("Something is broken", list(new.values())):
            self.told |= {key: (text, now) for key, text in new.items()}
        over = [key for key in self.told if key not in problems]
        if over and send("Working again", [f"Over: {self.told[key][0]}" for key in over]):
            for key in over:
                del self.told[key]


def heartbeat() -> None:
    if url := settings.ALERTS["HEARTBEAT_URL"]:
        try:
            httpx.get(url, timeout=10)
        except (httpx.HTTPError, httpx.InvalidURL):
            logger.warning("the heartbeat address did not answer")
