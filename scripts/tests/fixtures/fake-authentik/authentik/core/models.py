"""In-memory test double for the few Authentik ORM calls scripts/authentik-sa uses.

State persists between `ak shell` runs in the JSON file named by FAKE_AK_STATE.
"""
import atexit
import datetime
import json
import os

_PATH = os.environ["FAKE_AK_STATE"]
with open(_PATH) as handle:
    _STATE = json.load(handle)


def _dump():
    with open(_PATH, "w") as handle:
        json.dump(_STATE, handle, indent=1, sort_keys=True)


atexit.register(_dump)


def _dt(value):
    return datetime.datetime.fromisoformat(value) if isinstance(value, str) else value


class TokenIntents:
    INTENT_APP_PASSWORD = "app_password"
    INTENT_API = "api"


class _Role:
    def __init__(self, name):
        self.name = name


class _Roles:
    def __init__(self, names):
        self._names = names

    def all(self):
        return [_Role(n) for n in self._names]


class _Group:
    def __init__(self, name, is_superuser=False, roles=()):
        self.name = name
        self.is_superuser = is_superuser
        self.roles = _Roles(list(roles))


class _Groups:
    def __init__(self, names, superuser=(), group_roles=None):
        self._names = names
        self._superuser = set(superuser)
        self._group_roles = group_roles or {}

    def all(self):
        return [_Group(n, n in self._superuser, self._group_roles.get(n, ())) for n in self._names]


class _Query(list):
    def first(self):
        return self[0] if self else None

    def count(self):
        return len(self)

    def exclude(self, **kw):
        return _Query(o for o in self if not _match(o, kw))

    def delete(self):
        for o in list(self):
            o.delete()


def _match(obj, kw):
    for key, want in kw.items():
        if key.endswith("__lt"):
            have = getattr(obj, key[:-4])
            if have is None or not have < want:
                return False
        else:
            if key == "user":
                have, want = obj.user_id, want.pk
            else:
                have = getattr(obj, key)
            if have != want:
                return False
    return True


class User:
    def __init__(self, row):
        self.pk = row["pk"]
        self.username = row["username"]
        self.type = row["type"]
        self.is_active = row["is_active"]
        self.groups = _Groups(row.get("groups", []), row.get("superuser_groups", []), row.get("group_roles", {}))
        self.roles = _Roles(row.get("roles", []))

    class objects:
        @staticmethod
        def filter(**kw):
            return _Query(o for o in (User(r) for r in _STATE["users"]) if _match(o, kw))


class Token:
    _fields = ("identifier", "user_id", "intent", "key", "expiring", "expires", "description")

    def __init__(self, row):
        for field in self._fields:
            value = row.get(field)
            setattr(self, field, _dt(value) if field == "expires" else value)

    def _row(self):
        row = {f: getattr(self, f) for f in self._fields}
        row["expires"] = row["expires"].isoformat() if row["expires"] else None
        return row

    def save(self):
        _STATE["tokens"] = [r for r in _STATE["tokens"] if r["identifier"] != self.identifier] + [self._row()]

    def delete(self):
        _STATE["tokens"] = [r for r in _STATE["tokens"] if r["identifier"] != self.identifier]

    class objects:
        @staticmethod
        def filter(**kw):
            return _Query(o for o in (Token(r) for r in _STATE["tokens"]) if _match(o, kw))

        @staticmethod
        def create(user, **kw):
            token = Token({**kw, "user_id": user.pk})
            token.save()
            return token


class AuthenticatedSession:
    def __init__(self, row):
        self.id = row["id"]
        self.user_id = row["user_id"]

    def delete(self):
        _STATE["sessions"] = [r for r in _STATE["sessions"] if r["id"] != self.id]

    class objects:
        @staticmethod
        def filter(**kw):
            return _Query(o for o in (AuthenticatedSession(r) for r in _STATE["sessions"]) if _match(o, kw))
