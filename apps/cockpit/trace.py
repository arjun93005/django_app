"""Event log shared by the crawl process (writer) and the cockpit page (reader)."""

import json
import time
from pathlib import Path

from django.conf import settings

DIR = Path(settings.BASE_DIR) / "var" / "cockpit"
EVENTS = DIR / "events.jsonl"
SCREENSHOT = DIR / "chrome.png"


def reset() -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    EVENTS.write_text("", encoding="utf-8")
    SCREENSHOT.unlink(missing_ok=True)


def emit(kind: str, message: str, **data) -> None:
    line = json.dumps({"t": time.time(), "kind": kind, "message": message, **data}, default=str)
    with open(EVENTS, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def read() -> list[dict]:
    if not EVENTS.exists():
        return []
    # Ignore a last line that is still being written.
    lines = EVENTS.read_text(encoding="utf-8").split("\n")[:-1]
    return [json.loads(line) for line in lines if line]
