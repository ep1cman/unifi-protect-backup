"""Tests for Apprise startup and notification routing."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import apprise
import pytest
from click.testing import CliRunner

from unifi_protect_backup import cli, notifications
from unifi_protect_backup.unifi_protect_backup_core import UnifiProtectBackup
from unifi_protect_backup.utils import AppriseStreamHandler


@pytest.fixture
def delivery(monkeypatch):
    """Use a fresh notifier and record delivery without sending requests."""
    monkeypatch.setattr(notifications, "notifier", apprise.Apprise())
    deliveries = []

    def send(service, *args, **kwargs):
        deliveries.append(service.host)
        return True

    monkeypatch.setattr(type(apprise.Apprise.instantiate("json://fixture.invalid")), "send", send)
    return deliveries


@pytest.mark.parametrize("configured", [False, True])
async def test_startup_reaches_rclone_check(monkeypatch, delivery, configured):
    """Start with or without a notifier, broadcasting only when configured."""
    if configured:
        notifications.add_notification_service("json://startup.invalid")

    # Stop before making any connections.
    check = AsyncMock(side_effect=asyncio.CancelledError)
    backup = SimpleNamespace(_check_rclone=check, _protect=None, _db=None)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    await UnifiProtectBackup.start(backup)

    check.assert_awaited_once()
    assert delivery == (["startup.invalid"] if configured else [])


@pytest.mark.parametrize("configured", [False, True])
def test_log_handler_routes_untagged_notifiers_to_errors(delivery, configured):
    """Deliver ERROR logs and suppress WARNING logs for an untagged URL."""
    if configured:
        notifications.add_notification_service("json://default.invalid")

    handler = AppriseStreamHandler(color_logging=False)
    with asyncio.Runner() as runner:
        runner.get_loop()
        for level in (logging.WARNING, logging.ERROR):
            handler._emit_apprise(logging.LogRecord("test", level, "", 0, "test", (), None))

    assert delivery == (["default.invalid"] if configured else [])


async def test_config_text_preserves_explicit_tags_and_query(delivery):
    """Parse multiple lines and keep query punctuation and explicit tags."""
    notifications.add_notification_service(
        "WARNING,INFO=json://tagged.invalid/path?+X-Test=a=b,c\njson://default.invalid/path?+X-Test=a=b,c"
    )
    for service in notifications.notifier:
        assert parse_qs(urlsplit(service.url()).query)["+X-Test"] == ["a=b,c"]

    for tag in ("WARNING", "INFO", "ERROR"):
        await notifications.notifier.async_notify("test", tag=[tag])

    assert delivery == ["tagged.invalid", "tagged.invalid", "default.invalid"]


def test_notifier_environment_preserves_tokenization(monkeypatch, delivery):
    """Pass the same whitespace-delimited values from the environment to Apprise."""
    values = (
        "WARNING,INFO=json://tagged.invalid/path,",
        "json://bare.invalid/path?+X-Test=a=b,c",
    )
    backup = Mock()
    monkeypatch.setattr(cli, "UnifiProtectBackup", backup)
    monkeypatch.setattr(cli, "run", Mock())
    result = CliRunner().invoke(
        cli.main,
        ["--address", "127.0.0.1", "--username", "test", "--password", "test", "--rclone-destination", "local:/tmp"],
        env={"APPRISE_NOTIFIERS": "\n".join(values)},
    )
    assert result.exit_code == 0, result.output
    assert backup.call_args.kwargs["apprise_notifiers"] == values
    for value in values:
        notifications.add_notification_service(value)
    assert [service.host for service in notifications.notifier] == ["tagged.invalid", "bare.invalid"]


def test_invalid_notifier_raises_clear_error(delivery):
    """Reject a config with no valid notification services."""
    with pytest.raises(ValueError, match="No valid Apprise notification URLs"):
        notifications.add_notification_service("unknown://invalid")

    assert not notifications.notifier
