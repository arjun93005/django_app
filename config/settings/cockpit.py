"""The production settings plus the operator cockpit (see `cockpit` in docker-compose.yml)."""

from .prod import *  # noqa: F403
from .prod import INSTALLED_APPS, env

INSTALLED_APPS = [*INSTALLED_APPS, "apps.cockpit"]
USE_X_FORWARDED_HOST = False  # nothing sits in front of it

DOCKER_API_URL = env("DOCKER_API_URL", default="http://docker-proxy:2375")
PGBOUNCER_URL = env("PGBOUNCER_URL", default="")

# Always opened as http://localhost, also through an SSH tunnel to a server.
ALLOWED_HOSTS = ["localhost", "127.0.0.1"]
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = False
