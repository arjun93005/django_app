import tempfile
from pathlib import Path

from .base import *  # noqa: F403
from .base import INSTALLED_APPS, MIDDLEWARE, REST_FRAMEWORK

INSTALLED_APPS = [*INSTALLED_APPS, "apps.cockpit"]
MIDDLEWARE = ["apps.cockpit.middleware.CockpitPasswordMiddleware", *MIDDLEWARE]
COCKPIT_PASSWORD = ""
DOCKER_API_URL = "http://docker.invalid"
PGBOUNCER_URL = ""

PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}

CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_BROKER_URL = "memory://"
CELERY_RESULT_BACKEND = "cache+memory://"

REST_FRAMEWORK = {**REST_FRAMEWORK, "DEFAULT_THROTTLE_CLASSES": []}

EXPORTS_ROOT = Path(tempfile.gettempdir()) / "pricelens-test-exports"
EXPORTS_USE_X_ACCEL = False
