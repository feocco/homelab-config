"""Shared guards for managed DNS prune in the UniFi and Cloudflare sync scripts.

The default cap is 2 deletions per apply. The only supported way to raise it
is the Route DNS workflow_dispatch input `max_deletes`, which the workflow
copies into DNS_SYNC_MAX_DELETES. There is no script CLI flag for the cap,
so CI cannot raise it on its own.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from typing import Any, TypeVar

DEFAULT_MAX_DELETES = 2
MAX_DELETES_ENV = "DNS_SYNC_MAX_DELETES"
APPLY_LOG_ENV = "DNS_SYNC_APPLY_LOG"

Record = TypeVar("Record", bound=dict[str, Any])


def max_deletes() -> int:
    raw = os.environ.get(MAX_DELETES_ENV, "").strip()
    if raw == "":
        return DEFAULT_MAX_DELETES
    try:
        value = int(raw)
    except ValueError as exc:
        raise SystemExit(f"{MAX_DELETES_ENV} must be a positive integer") from exc
    if value < 1:
        raise SystemExit(f"{MAX_DELETES_ENV} must be a positive integer")
    return value


def require_desired_records(records: Sequence[Record] | None) -> list[Record]:
    """Refuse to prune when the desired set is empty or missing."""
    if records is None:
        raise SystemExit("Refusing to prune: desired DNS set failed to load. Delete nothing.")
    if len(records) == 0:
        raise SystemExit("Refusing to prune: desired DNS set is empty. Delete nothing.")
    return list(records)


def load_desired_records(loader: Callable[[], Sequence[Record] | None]) -> list[Record]:
    try:
        records = loader()
    except SystemExit:
        raise
    except Exception as exc:
        raise SystemExit(f"Refusing to prune: desired DNS set failed to load: {exc}. Delete nothing.") from exc
    return require_desired_records(records)


def prune_cap_error(prunes: Sequence[Record], limit: int | None = None) -> str:
    cap = DEFAULT_MAX_DELETES if limit is None else limit
    return (
        f"Refusing to apply: {len(prunes)} managed leftovers exceed the cap of {cap}. "
        "The delete plan is printed above. Delete nothing. "
        "To raise the cap, start the Route DNS workflow with the max_deletes "
        "workflow_dispatch input (not a script CLI flag)."
    )


def over_delete_cap(prunes: Sequence[Record], limit: int | None = None) -> bool:
    cap = max_deletes() if limit is None else limit
    return len(prunes) > cap


def apply_log_path() -> str:
    return os.environ.get(APPLY_LOG_ENV, "").strip()


def write_apply_log(action: str, record: dict[str, Any]) -> bool:
    """Append a stub mutation and return True when apply is stubbed for tests."""
    path = apply_log_path()
    if not path:
        return False
    line = f"{action} {record.get('type', '')} {record.get('name', '')} -> {record.get('value', '')}\n"
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line)
    return True
