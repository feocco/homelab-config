"""Test double for django.utils.timezone (fixed clock via FAKE_AK_NOW)."""
import datetime
import os


def now():
    raw = os.environ.get("FAKE_AK_NOW")
    if raw:
        return datetime.datetime.fromisoformat(raw)
    return datetime.datetime.now(datetime.timezone.utc)
