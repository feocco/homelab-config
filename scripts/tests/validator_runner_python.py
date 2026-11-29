#!/usr/bin/env python3
"""Import and unit-test validate-service-rollout on the NAS runner Python."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import pathlib
import sys
import tempfile
from datetime import datetime


def main() -> int:
    if sys.version_info >= (3, 9):
        raise SystemExit(
            "This check must run under Python < 3.9 (NAS runner is 3.8), got %s"
            % ".".join(map(str, sys.version_info[:3]))
        )

    repo = pathlib.Path(__file__).resolve().parents[2]
    loader = importlib.machinery.SourceFileLoader(
        "validate_service_rollout", str(repo / "scripts/validate-service-rollout")
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)

    env_file = pathlib.Path(tempfile.mkdtemp()) / "test.env"
    env_file.write_text("export DEMO_TOKEN=secret\nPLAIN=1\n")
    parsed = module.parse_env(env_file)
    assert parsed.get("DEMO_TOKEN") == "secret", parsed
    assert parsed.get("PLAIN") == "1", parsed

    now = datetime(2026, 11, 29, 16, 0, tzinfo=module.HOMELAB_TZ)
    assert module.skip_until_state("2026-11-30", now)[0] == "ok"
    assert module.skip_until_state("2026-11-28", now)[0] == "expired"
    assert module.skip_until_state("2026-12-15", now)[0] == "invalid"
    assert module.decide_skip({"skip_until": "2026-11-30"}, "cannot reach x", now)[0] == "skip"
    assert module.decide_skip({"skip_until": "2026-11-28"}, "cannot reach x", now)[0] == "fail"
    assert module.decide_skip({}, "cannot reach x", now)[0] == "fail"

    offset = now.utcoffset()
    assert offset is not None
    # 2026-11-29 is standard time (EST, UTC-5).
    assert offset.total_seconds() == -5 * 3600, offset

    print(
        "validate-service-rollout imports and skip_until checks pass on Python %s"
        % sys.version.split()[0]
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
