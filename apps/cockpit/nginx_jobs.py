"""Nginx's five jobs, each shown with real requests and Nginx's own log of them.

Every request carries ``?demo=<job>-<time>``, so its log lines can be found again.
"""

import json
import time
from collections import Counter

import httpx
from django.contrib.staticfiles.storage import staticfiles_storage
from rest_framework.authtoken.models import Token

from apps.exports.models import Export

from . import docker
from .system import SITE, Unavailable, cockpit_user

SIGNED_IN = {"Cookie": "sessionid=cockpit"}  # Nginx passes these to Django instead of using its copies
PRODUCTS = "/api/v1/products/"


class Demo:
    def __init__(self, job: str):
        self.tag = f"{job}-{time.time_ns() // 1_000_000}"
        self.started = time.time() - 1
        self.sent = 0
        self.client = httpx.Client(base_url=SITE, timeout=15)

    def get(self, path: str, headers: dict | None = None, **params) -> tuple[httpx.Response, float]:
        start = time.perf_counter()
        response = self.client.get(path, params={**params, "demo": self.tag}, headers=headers)
        self.sent += 1
        return response, (time.perf_counter() - start) * 1000

    def result(self, steps: list[str], lines: list[str], show: int = 4) -> dict:
        return {"message": f"Nginx: {steps[0]}", "steps": steps, "log": lines[:show], "lines": len(lines)}

    def log(self) -> list[str]:
        return docker.nginx_lines(self.tag, self.started, self.sent)


def _copies() -> list[dict]:
    running = [c for c in docker.containers() if c["service"] == "web" and c["running"]]
    if not running:
        raise Unavailable("Django is off, so there is nobody behind Nginx to pass this to")
    return running


def _who(lines: list[str], copies: list[dict]) -> str:
    """How many requests each copy of Django answered, from Nginx's log."""
    names = docker.django_copies(copies)
    addresses = [json.loads(line)["upstream_addr"].split(", ")[-1] for line in lines]
    count = Counter(names.get(a, "nobody") for a in addresses)
    return ", ".join(f"{name}: {n}" for name, n in sorted(count.items()))


def front_door() -> dict:
    copies, demo = _copies(), Demo("front")
    public = [f"{c['service']} (port {c['public'][0]})" for c in docker.containers() if c["public"]]
    response, ms = demo.get(PRODUCTS, SIGNED_IN, page_size=10)
    lines = demo.log()
    return demo.result(
        [
            f"open to the outside: {', '.join(public) or 'nothing'}. Django has no public port.",
            f"One visit went to Nginx, which passed it on. Answered by {_who(lines, copies).split(':')[0]}.",
            f"Nginx handed the answer back: {response.status_code} in {ms:.0f} ms.",
        ],
        lines,
    )


def cache() -> dict:
    _copies()
    demo = Demo("cache")
    _, first = demo.get(PRODUCTS, page_size=10)
    repeats = [demo.get(PRODUCTS, page_size=10) for _ in range(9)]
    _, signed_in = demo.get(PRODUCTS, SIGNED_IN, page_size=10)
    hits = [ms for r, ms in repeats if r.headers.get("X-Cache-Status") in ("HIT", "STALE", "UPDATING")]
    average = f", {sum(hits) / len(hits):.1f} ms each" if hits else ""
    lines = demo.log()
    return demo.result(
        [
            f"first visit: no saved copy, so Django was asked ({first:.0f} ms).",
            f"Same page 9 more times: {len(hits)} answered from Nginx's copy{average}. Django wasn't asked.",
            f"Signed-in visitor: the copy is never used, Django was asked ({signed_in:.0f} ms).",
        ],
        lines[:2] + lines[-1:],
    ) | {"lines": len(lines)}


def balance() -> dict:
    copies, demo = _copies(), Demo("balance")
    ok = sum(demo.get(PRODUCTS, SIGNED_IN, page_size=10)[0].status_code == 200 for _ in range(20))
    lines = demo.log()
    return demo.result([f"20 visits, {ok} answered. {_who(lines, copies)}."], lines)


def failover() -> dict:
    copies, demo = _copies(), Demo("failover")
    if len(copies) < 2:
        raise Unavailable("Only one copy of Django is running, so there is no other to take over")
    victim = copies[-1]
    try:
        docker.switch_one(victim["name"], on=False)
        answers = [demo.get(PRODUCTS, SIGNED_IN, page_size=10) for _ in range(20)]
    finally:
        docker.switch_one(victim["name"], on=True)
    ok, slowest = sum(r.status_code == 200 for r, _ in answers), max(ms for _, ms in answers)
    lines = demo.log()
    return demo.result(
        [
            f"copy {victim['name'].rsplit('-', 1)[-1]} was stopped, then 20 visits: {ok} answered.",
            f"{_who(lines, copies)}. The slowest visit took {slowest:.0f} ms.",
            "The stopped copy is on again.",
        ],
        lines,
    )


def rate_limit() -> dict:
    _copies()
    demo = Demo("limit")
    search = PRODUCTS + "search/"
    count = Counter(demo.get(search, q="book")[0].status_code for _ in range(40))
    time.sleep(1)
    after, _ = demo.get(search, q="book")
    lines = demo.log()
    refused = [line for line in lines if '"status":429' in line]
    return demo.result(
        [
            f"40 quick searches from one visitor: {count[200]} answered, {count[429]} refused with error 429.",
            "The limit is 5 searches a second, plus a burst of 10. Refused ones never reach Django.",
            f"One second later the same visitor gets {after.status_code} again.",
        ],
        lines[:1] + refused[:2] + lines[-1:],
    ) | {"lines": len(lines)}


def files() -> dict:
    demo = Demo("files")
    style, _ = demo.get(staticfiles_storage.url("admin/css/base.css"))
    steps = [
        f"a stylesheet: {style.status_code}, {len(style.content) / 1024:.0f} KB straight from Nginx's disk. "
        "Django wasn't asked."
    ]
    user = cockpit_user()
    export = Export.objects.filter(requested_by=user, status=Export.Status.READY).order_by("-created_at").first()
    if export is None:
        steps.append("Click Export a CSV first to see a download too.")
        return demo.result(steps, demo.log())

    # A key that exists only for this one download.
    Token.objects.filter(user=user).delete()
    token = Token.objects.create(user=user)
    try:
        download, _ = demo.get(f"/api/v1/exports/{export.pk}/download/", {"Authorization": f"Token {token.key}"})
    finally:
        token.delete()
    direct, _ = demo.get(f"/protected-exports/{export.file_name}")
    lines = demo.log()
    if download.status_code == 200:
        sent = next(json.loads(line) for line in lines if "/download/" in line)
        steps.append(
            f"A CSV: Django checked who was asking ({float(sent['upstream_time']) * 1000:.0f} ms), "
            f"then Nginx sent the {len(download.content) / 1024:.0f} KB file, "
            f"compressed to {sent['bytes'] / 1024:.0f} KB."
        )
    elif download.status_code == 429:
        steps.append("A CSV: refused, because an account may only download 20 times an hour.")
    else:
        steps.append(f"A CSV: error {download.status_code}. Django has to check who is asking, and it didn't.")
    steps.append(f"The same CSV without asking Django: {direct.status_code}, Nginx won't give it out.")
    return demo.result(steps, lines)


JOBS = {
    "nginx-front": front_door,
    "nginx-cache": cache,
    "nginx-balance": balance,
    "nginx-failover": failover,
    "nginx-limit": rate_limit,
    "nginx-files": files,
}
