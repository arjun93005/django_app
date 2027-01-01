"""Check the whole system once a minute and send alerts (the `watch` service).

python manage.py watch           keep watching
python manage.py watch --once    print what is wrong now; exit code 1 if anything is
python manage.py watch --test    send a test message to every channel that is set up
"""

import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.core import alerts


class Command(BaseCommand):
    help = "Watch the running system and send alerts."

    def add_arguments(self, parser):
        parser.add_argument("--every", type=int, default=60, help="seconds between checks")
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--test", action="store_true")

    def handle(self, *args, every, once, test, **options):
        channels = [name for name in ("WEBHOOK_URL", "EMAIL_TO") if settings.ALERTS[name]]
        if test:
            if not channels:
                raise CommandError("No channel is set up: fill in ALERT_WEBHOOK_URL or ALERT_EMAIL_TO.")
            if not alerts.send("Test message", ["If you can read this, alerts reach you."]):
                raise CommandError("The message could not be delivered; the log says why.")
            self.stdout.write("Sent.")
            return
        if once:
            problems = alerts.find_problems()
            for text in problems.values():
                self.stdout.write(text)
            if problems:
                raise CommandError(f"{len(problems)} problem(s)")
            self.stdout.write("Everything works.")
            return

        where = (
            "webhook and email"
            if len(channels) == 2
            else {"WEBHOOK_URL": "webhook", "EMAIL_TO": "email"}.get(
                "".join(channels), "this log only (no webhook or email is set up)"
            )
        )
        self.stdout.write(f"watching every {every} s, alerts go to: {where}")
        watcher = alerts.Watcher()
        while True:
            time.sleep(every)  # first, so a stack that is still starting isn't reported
            watcher.update(alerts.find_problems())
            alerts.heartbeat()
