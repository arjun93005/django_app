import base64
import json
import os
import struct
import subprocess
import sys

import httpx
import pytest
import redis
from django.test import Client

from apps.cockpit import docker, nginx_jobs, system
from apps.crawler.models import CrawlRun

from .conftest import make_source


def frame(text: str) -> bytes:
    data = text.encode()
    return b"\x01\x00\x00\x00" + struct.pack(">I", len(data)) + data


@pytest.fixture
def fake_docker(monkeypatch):
    calls = []
    containers = [
        {
            "Names": [f"/pricelens-{service}-1"],
            "State": state,
            "Status": "",
            "Labels": {"com.docker.compose.service": service},
        }
        for service, state in (("crawler", "running"), ("beat", "exited"), ("docker-proxy", "running"))
    ]
    logs = frame("2026-12-30T01:00:00.5Z [2026-12-30 06:30:00,500: INFO/MainProcess] Task received\n") + frame(
        "2026-12-30T01:00:01.25Z [2026-12-30 06:30:01,250: ERROR/ForkPoolWorker-1] crashed\n"
    )

    def handler(request):
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/containers/json":
            return httpx.Response(200, json=containers)
        if request.url.path == "/containers/pricelens-crawler-1/logs":
            return httpx.Response(200, content=logs)
        return httpx.Response(204 if request.method == "POST" else 200)

    monkeypatch.setattr(
        docker, "_client", httpx.Client(base_url="http://docker", transport=httpx.MockTransport(handler))
    )
    return calls


def test_logs_are_split_cleaned_and_resumed(fake_docker):
    found = docker.containers()
    assert [c["service"] for c in found] == ["beat", "crawler"]  # its own helpers are hidden

    lines, cursors = docker.new_logs(found, {})
    assert [(line["level"], line["text"]) for line in lines] == [("INFO", "Task received"), ("ERROR", "crashed")]
    # The same answer from Docker again: nothing is shown twice.
    assert docker.new_logs(found, cursors)[0] == []


def test_nginx_line_says_who_answered():
    raw = {"method": "GET", "uri": "/api/", "status": 200, "cache": "MISS", "upstream_time": "0.009"}
    assert docker.readable("nginx", json.dumps(raw)) == ("INFO", "GET /api/ -> 200, cache MISS, Django took 9 ms")


def test_nginx_line_names_the_copy_and_who_refused():
    raw = {"method": "GET", "uri": "/x", "status": 200, "cache": "BYPASS"}
    copies = {"10.0.0.1:8000": "Django copy 1", "10.0.0.2:8000": "Django copy 2"}

    def text(**fields):
        return docker.readable("nginx", json.dumps({**raw, **fields}), copies)[1]

    assert "Django copy 2 took 4 ms" in text(upstream_addr="10.0.0.2:8000", upstream_time="0.004")
    retried = text(upstream_addr="10.0.0.1:8000, 10.0.0.2:8000", upstream_time="3.0, 0.004")
    assert retried.endswith("Django copy 2 took 4 ms (after Django copy 1 did not answer)")
    assert "refused by Nginx" in text(status=429, cache="", upstream_addr="", upstream_time="")
    assert "sent by Nginx itself" in text(cache="", upstream_addr="", upstream_time="")

    error = (
        '2026/12/30 22:13:05 [error] 30#30: *9 limiting requests, excess: 10.8 by zone "search_per_ip", '
        'client: 172.18.0.8, server: _, request: "GET /s?q=a HTTP/1.1", host: "nginx"'
    )
    assert docker.readable("nginx", error) == (
        "ERROR",
        'limiting requests, excess: 10.8 by zone "search_per_ip", GET /s?q=a',
    )


def test_failover_turns_the_copy_back_on_even_if_the_visits_fail(client, monkeypatch):
    copies = [
        {"service": "web", "name": f"pricelens-web-{n}", "running": True, "ips": [], "public": []} for n in (1, 2)
    ]
    switched = []
    monkeypatch.setattr(docker, "containers", lambda: copies)
    monkeypatch.setattr(docker, "switch_one", lambda name, on: switched.append((name, on)))

    def fail(self, *args, **kwargs):
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(nginx_jobs.Demo, "get", fail)
    assert client.post("/cockpit/do/nginx-failover/").status_code == 503
    assert switched == [("pricelens-web-2", False), ("pricelens-web-2", True)]


def test_switch_only_touches_known_services(fake_docker, client):
    assert client.post("/cockpit/switch/beat/on/").status_code == 200
    assert "POST /containers/pricelens-beat-1/start" in fake_docker
    assert client.post("/cockpit/switch/postgres/off/").status_code == 404
    assert client.get("/cockpit/switch/beat/off/").status_code == 405
    assert Client(enforce_csrf_checks=True).post("/cockpit/switch/beat/off/").status_code == 403


@pytest.mark.django_db
def test_crawl_button_queues_the_real_task(client, monkeypatch):
    source = make_source("demo_shop")
    queued = []
    monkeypatch.setattr(system._queue, "ping", lambda: True)
    monkeypatch.setattr(system.start_crawl, "delay", lambda pk, trigger: queued.append((pk, trigger)))
    assert client.post("/cockpit/do/crawl-shop/").status_code == 200
    assert queued == [(source.pk, "cockpit")]

    def off():
        raise redis.ConnectionError

    monkeypatch.setattr(system._queue, "ping", off)
    response = client.post("/cockpit/do/crawl-shop/")
    assert response.status_code == 503 and "Redis is off" in response.json()["error"]


@pytest.mark.django_db
def test_state_survives_everything_being_off(client, monkeypatch):
    CrawlRun.objects.create(source=make_source("demo_shop"))

    def refuse(request):
        raise httpx.ConnectError("off")

    monkeypatch.setattr(docker, "_client", httpx.Client(base_url="http://x", transport=httpx.MockTransport(refuse)))
    monkeypatch.setattr(system, "queues", lambda: None)
    monkeypatch.setattr(system, "database", lambda: {})  # needs pg_stat_statements
    monkeypatch.setattr(system, "comparison", lambda: None)
    state = client.get("/cockpit/state/").json()
    assert state["containers"] is None and state["redis"] is None and state["runs"][0]["status"] == "running"


def test_password_guards_every_page_when_it_is_set(client, settings):
    settings.COCKPIT_PASSWORD = "open sesame"

    def status(path, password=None):
        token = base64.b64encode(f"me:{password}".encode()).decode()
        return client.get(path, headers={"Authorization": f"Basic {token}"} if password else {}).status_code

    assert client.get("/cockpit/")["WWW-Authenticate"].startswith("Basic ")
    assert client.post("/cockpit/switch/beat/off/").status_code == 401
    for path in ("/cockpit/", "/cockpit/state/", "/admin/login/", "/"):
        assert status(path) == status(path, "wrong") == 401
    assert client.get("/cockpit/", headers={"Authorization": "Basic not-base64!"}).status_code == 401
    assert status("/cockpit/", "open sesame") == 200
    assert status("/healthz") == 200  # Docker's health check has no password


def test_the_public_site_has_no_cockpit():
    code = "import django; django.setup(); from django.urls import resolve; resolve('/cockpit/')"
    env = {**os.environ, "DJANGO_SETTINGS_MODULE": "config.settings.prod", "DJANGO_SECRET_KEY": "x"}
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)  # noqa: S603
    assert "Resolver404" in result.stderr
