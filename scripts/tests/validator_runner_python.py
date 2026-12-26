#!/usr/bin/env python3
"""Import and unit-test validate-service-rollout on the NAS runner Python."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import pathlib
import shutil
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
    # Bare NAS Python has no PyYAML. Hide it even if a developer machine does,
    # so this check fails if the catalog or validator imports yaml.
    sys.modules["yaml"] = None  # type: ignore[assignment]
    try:
        import yaml  # noqa: F401
    except (ImportError, TypeError):
        pass
    else:
        raise SystemExit("PyYAML imported on the NAS runner Python check")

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

    sys.path.insert(0, str(repo / "scripts/lib"))
    import homelab_catalog  # noqa: E402

    parsed = homelab_catalog.parse_sre(repo / "services/homelab-sre-agent/config/sre-policy.yaml")
    assert "hello-nas" in parsed, parsed
    assert parsed["homebox"]["source_repo"] == "feocco/homelab-config", parsed["homebox"]
    assert parsed["netalertx"]["source_repo"] == "feocco/homelab-config", parsed["netalertx"]

    fixture = pathlib.Path(tempfile.mkdtemp())
    shutil.copytree(repo / "services", fixture / "services")
    shutil.copytree(repo / "hosts", fixture / "hosts")
    catalog = fixture / "services/homelab-sre-agent/config/services.yaml"
    if catalog.exists():
        catalog.unlink()
    written = homelab_catalog.ensure_sre_services(fixture)
    assert written == catalog, written
    assert catalog.is_file() and catalog.stat().st_size > 0
    text = catalog.read_text()
    assert "\n  hello-nas:\n" in text, text[:200]
    assert "issue_repo: feocco/homelab-config" in text
    generated = homelab_catalog.parse_sre(repo / "services/homelab-sre-agent/config/sre-policy.yaml")
    assert set(generated) == set(parsed)

    print(
        "validate-service-rollout imports and skip_until checks pass on Python %s"
        % sys.version.split()[0]
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
