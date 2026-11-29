"""A 'singleton' module for registering apprise notifiers."""

import re

import apprise

notifier = apprise.Apprise()


def add_notification_service(url):
    """Add apprise URI with support for tags e.g. TAG1,TAG2=PROTOCOL://settings."""
    # Let Apprise parse the default tag on each untagged URL line.
    text = re.sub(r"(?im)^[ \t]*(?:=[ \t]*)?(?=[a-z0-9]+://)", "ERROR=", url)
    config = apprise.AppriseConfig()
    config.add_config(text, format="text")
    if not any(config):
        raise ValueError("No valid Apprise notification URLs")

    notifier.add(config)
