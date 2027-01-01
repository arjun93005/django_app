import os
import time
from datetime import timedelta

import httpx
import pytest
from django.core import mail
from django.core.management import CommandError, call_command
from django.utils import timezone

from apps.core import alerts
from apps.crawler.models import CrawlRun

from .conftest import make_source


@pytest.fixture
def config(settings, tmp_path):
    settings.ALERTS = {
        **settings.ALERTS,
        "BACKUP_DIR": tmp_path,
        "WEBHOOK_URL": "",
        "EMAIL_TO": [],
        "NAME": "shop.test",
    }
    return settings.ALERTS


@pytest.fixture
def sent(monkeypatch):
    messages = []
    monkeypatch.setattr(alerts, "send", lambda title, lines: messages.append((title, lines)) or True)
    return messages


def test_a_problem_is_reported_once_and_again_when_it_is_over(sent):
    watcher = alerts.Watcher()
    broken = {"site": "The website doesn't answer."}
    watcher.update(broken, now=0)
    watcher.update(broken, now=60)
    assert sent == []  # a restart is not an outage
    for minute in range(2, 30):
        watcher.update(broken, now=minute * 60)
    assert sent == [("Something is broken", ["The website doesn't answer."])]
    watcher.update({}, now=1800)
    watcher.update({}, now=1860)
    assert sent[1:] == [("Working again", ["Over: The website doesn't answer."])]


def test_a_short_hiccup_starts_counting_from_zero(sent):
    watcher = alerts.Watcher()
    for problems in ({"a": "x"}, {"a": "x"}, {}, {"a": "x"}, {"a": "x"}):
        watcher.update(problems)
    assert sent == []


def test_an_undelivered_alert_is_tried_again(monkeypatch):
    results = iter([False, True])
    tries = []
    monkeypatch.setattr(alerts, "send", lambda title, lines: tries.append(title) or next(results))
    watcher = alerts.Watcher()
    for minute in range(6):
        watcher.update({"a": "x"}, now=minute * 60)
    assert len(tries) == 2


def test_a_lasting_problem_is_repeated_daily(sent):
    watcher = alerts.Watcher()
    for hour in range(30):
        watcher.update({"a": "x"}, now=hour * 3600)
    assert len(sent) == 2


@pytest.mark.parametrize(("url", "field"), [("https://discord.com/api/x", "content"), ("https://hooks.test/x", "text")])
def test_webhook_gets_the_text_in_the_right_field(config, monkeypatch, url, field):
    posts = []
    config["WEBHOOK_URL"] = url
    monkeypatch.setattr(alerts.httpx, "post", lambda url, json, timeout: posts.append(json) or httpx.Response(204))
    assert alerts.send("Title", ["one"])
    assert posts == [{field: "[shop.test] Title\n- one"}]


def test_a_failing_webhook_is_noticed_without_logging_its_secret_address(config, monkeypatch, caplog):
    def refuse(url, **kwargs):
        raise httpx.ConnectError(f"cannot reach {url}")

    config["WEBHOOK_URL"] = "https://hooks.test/secret-token"
    monkeypatch.setattr(alerts.httpx, "post", refuse)
    assert not alerts.send("Title", ["one"])
    assert "did not accept" in caplog.text and "secret-token" not in caplog.text


def test_email(config):
    config["EMAIL_TO"] = ["ops@shop.test"]
    assert alerts.send("Title", ["one"])
    assert mail.outbox[0].to == ["ops@shop.test"] and "- one" in mail.outbox[0].body


def test_the_configured_backup_folder_can_be_read(settings):
    settings.ALERTS["BACKUP_DIR"].mkdir(exist_ok=True)
    assert set(alerts.check_backups()) <= {"backup", "disk"}


def test_backups_missing_old_and_fresh(config, tmp_path):
    assert alerts.check_backups()["backup"] == "There is no database backup."
    dump = tmp_path / "pricelens-20270101-000000.dump"
    dump.touch()
    assert "backup" not in alerts.check_backups()
    os.utime(dump, (time.time() - 40 * 3600,) * 2)
    assert "40 hours old" in alerts.check_backups()["backup"]


@pytest.mark.django_db
def test_late_and_failed_crawls():
    now = timezone.now()
    make_source("on_time", crawl_interval=timedelta(hours=1), last_run_started_at=now - timedelta(minutes=70))
    make_source("late", crawl_interval=timedelta(hours=1), last_run_started_at=now - timedelta(minutes=80))
    make_source("off", crawl_interval=timedelta(hours=1), last_run_started_at=now - timedelta(days=9), enabled=False)
    failing = make_source("failing", last_run_started_at=now)
    CrawlRun.objects.create(source=failing, status="succeeded", started_at=now - timedelta(hours=2))
    CrawlRun.objects.create(source=failing, status="failed", error_message="boom", started_at=now)
    problems = alerts.check_crawls()
    assert {key for key in problems if key.startswith("late-")} == {"late-late"}
    assert "boom" in problems["crawl-failing"]


def test_one_crashing_check_does_not_silence_the_others(monkeypatch):
    def crash():
        raise ValueError

    monkeypatch.setattr(alerts, "close_old_connections", lambda: None)
    monkeypatch.setattr(alerts, "CHECKS", (crash, lambda: {"b": "broken"}))
    assert set(alerts.find_problems()) == {"crash", "b"}


def test_the_test_message_needs_a_channel(config):
    with pytest.raises(CommandError, match="No channel"):
        call_command("watch", "--test")
