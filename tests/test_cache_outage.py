"""The API must keep working from PostgreSQL when Redis is unreachable."""

import socket

import pytest
from django.core.cache import cache

from apps.core import cache_backend
from apps.core.cache import bump_namespace

pytestmark = pytest.mark.django_db


@pytest.fixture
def redis_down(settings, monkeypatch):
    with socket.socket() as s:  # a port that nothing listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr(cache_backend, "_skip_until", 0.0)
    settings.CACHES = {
        "default": {
            "BACKEND": "apps.core.cache_backend.FailOpenRedisCache",
            "LOCATION": f"redis://127.0.0.1:{port}/0",
            "OPTIONS": {"socket_connect_timeout": 0.5},
        }
    }


@pytest.mark.parametrize("url", ["/api/v1/products/", "/api/v1/categories/", "/api/v1/analytics/overview/"])
def test_api_serves_from_the_database(redis_down, api_client, url):
    for _ in range(2):
        response = api_client.get(url)
        assert response.status_code == 200
        assert response.headers.get("X-App-Cache", "MISS") == "MISS"


def test_readyz_stays_ready_but_reports_the_cache(redis_down, api_client):
    response = api_client.get("/readyz")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "degraded"
    assert body["checks"]["database"] == "ok"
    assert body["checks"]["cache"] != "ok"


def test_cache_operations_fall_back(redis_down):
    cache.set("k", 1)
    assert cache.get("k", "default") == "default"
    assert cache.add("k", 1) is False
    assert cache.get_many(["k"]) == {}
    assert cache.set_many({"k": 1}) == ["k"]
    with pytest.raises(ValueError):
        cache.incr("k")
    bump_namespace("catalog")  # a crawl finishing mid-outage must not crash


def test_redis_is_not_retried_on_every_call(redis_down, monkeypatch):
    cache.get("k")
    calls = []
    monkeypatch.setattr("django.core.cache.backends.redis.RedisCache.get", lambda *a: calls.append(a))
    cache.get("k")
    assert calls == []
    monkeypatch.setattr(cache_backend, "_skip_until", 0.0)
    cache.get("k")
    assert len(calls) == 1
