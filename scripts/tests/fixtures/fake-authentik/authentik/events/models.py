"""In-memory test double for Authentik Event queries used by authentik-sa delete."""
from authentik.core.models import _Query, _STATE, _dt, _match


class Event:
    def __init__(self, row):
        self.action = row["action"]
        self.created = _dt(row.get("created"))
        self.user = row.get("user") or {}

    class objects:
        @staticmethod
        def filter(**kw):
            return _Query(o for o in (Event(r) for r in _STATE.get("events") or []) if _match(o, kw))
