"""Redis cache that fails open: losing Redis makes the site slower, not broken.

Django's own backend lets connection errors escape, so a Redis outage turns
every cached or throttled endpoint into a 500 while PostgreSQL is healthy.
Here a failed read is a miss and a failed write is dropped.

After a failure this process skips Redis for ``RETRY_AFTER`` seconds, so
requests don't each pay the connection timeout during an outage.

Trade-offs while Redis is unreachable:
* DRF throttling lets everything through (Nginx still rate limits).
* An invalidation can be lost, so an entry may be stale until it expires.
"""

import logging
import time

from django.core.cache.backends.base import DEFAULT_TIMEOUT
from django.core.cache.backends.redis import RedisCache
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

logger = logging.getLogger(__name__)

RETRY_AFTER = 5.0  # seconds

# Module level because Django creates one backend instance per thread.
_skip_until = 0.0


class FailOpenRedisCache(RedisCache):
    def _attempt(self, operation, fallback):
        global _skip_until
        if time.monotonic() < _skip_until:
            return fallback
        try:
            return operation()
        except (RedisConnectionError, RedisTimeoutError) as exc:
            _skip_until = time.monotonic() + RETRY_AFTER
            logger.warning("Redis cache unavailable, skipping it for %.0fs: %r", RETRY_AFTER, exc)
            return fallback

    def add(self, key, value, timeout=DEFAULT_TIMEOUT, version=None):
        return self._attempt(lambda: super(FailOpenRedisCache, self).add(key, value, timeout, version), False)

    def get(self, key, default=None, version=None):
        return self._attempt(lambda: super(FailOpenRedisCache, self).get(key, default, version), default)

    def set(self, key, value, timeout=DEFAULT_TIMEOUT, version=None):
        return self._attempt(lambda: super(FailOpenRedisCache, self).set(key, value, timeout, version), None)

    def touch(self, key, timeout=DEFAULT_TIMEOUT, version=None):
        return self._attempt(lambda: super(FailOpenRedisCache, self).touch(key, timeout, version), False)

    def delete(self, key, version=None):
        return self._attempt(lambda: super(FailOpenRedisCache, self).delete(key, version), False)

    def get_many(self, keys, version=None):
        return self._attempt(lambda: super(FailOpenRedisCache, self).get_many(keys, version), {})

    def has_key(self, key, version=None):
        return self._attempt(lambda: super(FailOpenRedisCache, self).has_key(key, version), False)

    def incr(self, key, delta=1, version=None):
        result = self._attempt(lambda: super(FailOpenRedisCache, self).incr(key, delta, version), None)
        if result is None:
            raise ValueError(f"Key '{key}' not found")  # what Django documents for a missing key
        return result

    def set_many(self, data, timeout=DEFAULT_TIMEOUT, version=None):
        return self._attempt(lambda: super(FailOpenRedisCache, self).set_many(data, timeout, version), list(data))

    def delete_many(self, keys, version=None):
        return self._attempt(lambda: super(FailOpenRedisCache, self).delete_many(keys, version), None)

    def clear(self):
        return self._attempt(super().clear, False)
