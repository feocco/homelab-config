"""Read config/model-config.yaml, the default Grok model for this repo."""

from __future__ import annotations

import re
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[2] / "config" / "model-config.yaml"

# Only plain versioned ids match. This skips TTS, image, embedding and
# multi-agent variants, moving aliases, and ids such as grok-420-reasoning.
GROK_ID = re.compile(r"grok-(\d{1,2})(?:\.(\d{1,2}))?(?:-(beta|preview))?")
REQUIRED = (
    "model",
    "reasoning_effort",
    "context",
    "max_input_usd_per_mtok",
    "max_output_usd_per_mtok",
    "max_added_usd_per_month",
)


def grok_rank(model_id: str) -> tuple[int, int, int] | None:
    """Sort key for a Grok release. A stable release outranks its beta."""
    match = GROK_ID.fullmatch(model_id)
    if not match:
        return None
    major, minor, prerelease = match.groups()
    return int(major), int(minor or 0), 0 if prerelease else 1


def load_model_config(path: Path = CONFIG) -> dict[str, str]:
    if not path.is_file():
        raise SystemExit(f"{path} is missing. Run this from a homelab-config checkout.")
    config: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        key, sep, value = line.partition(":")
        value = value.strip().strip("\"'")
        if not sep or not value:
            raise SystemExit(f"{path}: expected 'key: value', got {raw!r}")
        config[key.strip()] = value
    missing = [key for key in REQUIRED if key not in config]
    if missing:
        raise SystemExit(f"{path} is missing {', '.join(missing)}")
    if grok_rank(config["model"]) is None:
        raise SystemExit(f"{path}: model {config['model']!r} is not a versioned Grok id")
    return config
