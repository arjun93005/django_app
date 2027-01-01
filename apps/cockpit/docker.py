"""List, read the logs of, start and stop the stack's containers.

Talks to the Docker API through a proxy that allows nothing else
(deploy/cockpit/docker-proxy.conf).
"""

import json
import re
import struct
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import httpx
from django.conf import settings

SWITCHABLE = {"web", "worker", "crawler", "beat", "redis", "pgbouncer"}
SILENT = {"cockpit", "docker-proxy", "migrate", "caddy"}  # not part of the system being watched
MAX_LINES = 300
EVERYONE = "0.0.0.0"  # noqa: S104 - compared with, not listened on

_client = httpx.Client(base_url=settings.DOCKER_API_URL, timeout=5)
_readers = ThreadPoolExecutor(max_workers=8, thread_name_prefix="logs")

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# The time is shown separately, so drop the copy each program writes itself.
_OWN_TIME = re.compile(
    r"^(\[\d{4}-\d\d-\d\d [\d:,.]+: (?P<celery>\w+)/\S+\] "  # Celery
    r"|\d{4}-\d\d-\d\d [\d:.,]+ (IST |UTC )?"  # Postgres, PgBouncer, Selenium
    r"|\d+:\w \d+ \w+ \d{4} [\d:.]+ [*#.-] "  # Redis
    r"|[\d.]+ - - \[[^\]]+\] )"  # DemoShop (Flask)
)

_NGINX_ERROR = re.compile(
    r"^\d{4}/\d\d/\d\d [\d:]+ \[(?P<level>\w+)\] \S+ (\*\d+ )?(?P<text>.*?)"
    r'(, client: .*?request: "(?P<request>[^"]*?)( HTTP/[\d.]+)?".*)?$'
)


def containers() -> list[dict]:
    filters = json.dumps({"label": ["com.docker.compose.project=pricelens"]})
    response = _client.get("/containers/json", params={"all": "1", "filters": filters})
    response.raise_for_status()
    found = [
        {
            "name": c["Names"][0].lstrip("/"),
            "service": c["Labels"]["com.docker.compose.service"],
            "running": c["State"] == "running",
            "status": c["Status"],
            "ips": [n.get("IPAddress") for n in c.get("NetworkSettings", {}).get("Networks", {}).values()],
            "public": sorted({p["PublicPort"] for p in c.get("Ports", []) if p.get("IP") == EVERYONE}),
        }
        for c in response.json()
        if c["Labels"].get("com.docker.compose.oneoff") != "True"
    ]
    return sorted((c for c in found if c["service"] not in SILENT), key=lambda c: c["name"])


def switch_one(name: str, *, on: bool) -> None:
    # Stopping waits for the program to finish what it is doing.
    _client.post(f"/containers/{name}/{'start' if on else 'stop'}", timeout=80).raise_for_status()


def switch(service: str, *, on: bool) -> None:
    for container in containers():
        if container["service"] == service and container["running"] != on:
            switch_one(container["name"], on=on)


def django_copies(found: list[dict]) -> dict[str, str]:
    """{address: "Django copy 1"}, to name who answered in Nginx's log."""
    return {
        f"{ip}:8000": f"Django copy {c['name'].rsplit('-', 1)[-1]}"
        for c in found
        if c["service"] == "web"
        for ip in c["ips"]
    }


def nginx_lines(tag: str, since: float, expect: int) -> list[str]:
    """Nginx's own access log lines that contain ``tag``, unchanged. It writes them about a second late."""
    params = {"stdout": "1", "stderr": "0", "since": f"{since:.3f}"}
    lines = []
    for _ in range(12):
        response = _client.get("/containers/pricelens-nginx-1/logs", params=params)
        response.raise_for_status()
        text = b"".join(frames(response.content)).decode(errors="replace")
        lines = [line for line in text.splitlines() if tag in line and line.startswith("{")]
        if len(lines) >= expect:
            break
        time.sleep(0.5)
    return lines


def frames(data: bytes) -> Iterator[bytes]:
    """Split Docker's log format: 8-byte header (stream, length) before each chunk."""
    position = 0
    while position + 8 <= len(data):
        (size,) = struct.unpack(">I", data[position + 4 : position + 8])
        yield data[position + 8 : position + 8 + size]
        position += 8 + size


def _stamp(text: str) -> str:
    """'2026-12-30T01:02:03.5Z' -> 'seconds.nanoseconds', fixed width so it sorts as text."""
    whole, _, fraction = text.rstrip("Z").partition(".")
    return f"{int(datetime.fromisoformat(whole + '+00:00').timestamp())}.{fraction.ljust(9, '0')}"


def readable(service: str, line: str, copies: dict[str, str] | None = None) -> tuple[str, str]:
    """(level, text) of a raw log line."""
    line = _ANSI.sub("", line).rstrip()
    if service == "nginx" and line.startswith("{"):
        try:
            r = json.loads(line)
            level = "ERROR" if r["status"] >= 500 else "WARNING" if r["status"] >= 400 else "INFO"
            text = f"{r['method']} {r['uri']} -> {r['status']}"
            if not r["upstream_time"] and not r["cache"]:  # Django was never asked
                if r["status"] == 429:
                    return level, f"{text}, refused by Nginx: too many requests"
                return level, f"{text}, sent by Nginx itself"
            # After a retry these hold one value per copy that was tried, the last one answered.
            asked = [(copies or {}).get(a, "Django") for a in r.get("upstream_addr", "").split(", ")]
            took = r["upstream_time"].split(", ")[-1]
            django = f", {asked[-1]} took {float(took) * 1000:.0f} ms" if took not in ("", "-") else ""
            retry = f" (after {asked[0]} did not answer)" if len(asked) > 1 else ""
            cache = f"cache {r['cache']}" if r["cache"] else "not cached"
            return level, f"{text}, {cache}{django}{retry}"
        except (ValueError, KeyError):
            return "INFO", line
    if service == "nginx" and (error := _NGINX_ERROR.match(line)):
        level = "ERROR" if error["level"] in ("error", "crit", "alert", "emerg") else "WARNING"
        return level, f"{error['text']}{', ' + error['request'] if error['request'] else ''}"
    match = _OWN_TIME.match(line)
    level = (match and match["celery"]) or next((w for w in ("ERROR", "FATAL", "WARNING") if w in line), "INFO")
    return level, line[match.end() :] if match else line


def _read(container: dict, since: str | None, copies: dict[str, str]) -> list[dict]:
    params = {"stdout": "1", "stderr": "1", "timestamps": "1", "tail": str(MAX_LINES if since else 25)}
    if since:
        params["since"] = since
    try:
        response = _client.get(f"/containers/{container['name']}/logs", params=params)
        response.raise_for_status()
    except httpx.HTTPError:
        return []
    lines = []
    for raw in b"".join(frames(response.content)).decode(errors="replace").splitlines():
        stamp, _, text = raw.partition(" ")
        try:
            at = _stamp(stamp)
        except ValueError:
            continue  # the rest of an over-long line
        # Docker's "since" includes the line we already have. /ops/ is the cockpit itself.
        if (since and at <= since) or not text.strip() or "/ops/price" in text:
            continue
        level, text = readable(container["service"], text, copies)
        lines.append(
            {"at": at, "from": container["name"], "service": container["service"], "level": level, "text": text[:600]}
        )
    return lines


def new_logs(running: list[dict], cursors: dict[str, str]) -> tuple[list[dict], dict[str, str]]:
    """Lines written since ``cursors`` ({container name: last stamp seen}), oldest first."""
    copies = django_copies(running)
    batches = _readers.map(lambda c: _read(c, cursors.get(c["name"]), copies), running)
    lines = sorted((line for batch in batches for line in batch), key=lambda line: line["at"])
    return lines, {**cursors, **{line["from"]: line["at"] for line in lines}}
