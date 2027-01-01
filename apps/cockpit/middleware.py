"""One shared password in front of the cockpit (and the admin and API it also serves).

The cockpit is only published on 127.0.0.1. This is the second lock: everything else
that runs on the server, and a port that is opened by mistake, still needs the password.
"""

import base64
import binascii
import secrets

from django.conf import settings
from django.http import HttpResponse


class CockpitPasswordMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # /healthz says nothing but "ok", and Docker asks it without a password.
        if not settings.COCKPIT_PASSWORD or request.path == "/healthz" or self._knows_password(request):
            return self.get_response(request)
        return HttpResponse(
            "The cockpit needs its password (any user name).",
            status=401,
            headers={"WWW-Authenticate": 'Basic realm="PriceLens cockpit", charset="UTF-8"'},
        )

    @staticmethod
    def _knows_password(request) -> bool:
        scheme, _, value = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "basic":
            return False
        try:
            _, _, password = base64.b64decode(value, validate=True).partition(b":")
        except binascii.Error:
            return False
        return secrets.compare_digest(password, settings.COCKPIT_PASSWORD.encode())
