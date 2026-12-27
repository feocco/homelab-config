#!/usr/bin/env python3
"""Plan, apply, and verify retirement of one homelab service."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import homelab_catalog as catalog

LEFTOVER = {"remove", "archive", "reload", "delete", "draft-pr", "handoff", "manual"}
SKIP_DOCS = {"decommission.md", "verification-gaps.md"}
RETAINED_REPOS = {"feocco/homelab-changelog", "feocco/deploy-gate"}
RETAINED_PATHS = {"feocco/homelab-incident-worker:test/health-auth-config.test.ts"}


def S(name: str, find: str, action: str, **spec: Any) -> dict[str, Any]:
    return {"name": name, "find": find, "action": action, "needs": spec.pop("needs", ""), "spec": spec}


SURFACES = (
    S("service-dir", "path", "remove", kind="service-dir"),
    S("host-enablement", "yaml-key", "remove", helper="host"),
    S("compose", "yaml-key", "remove", helper="compose"),
    S("tailscale-serve", "grep", "remove", globs=["hosts/*/tailscale-serve.yaml"]),
    S("caddy", "yaml-key", "remove", helper="caddy"),
    S("authentik-blueprint", "grep", "remove", globs=["services/authentik/**/*.yaml"]),
    S("authentik-live", "http", "delete", kind="authentik"),
    S("dns", "http", "delete", kind="dns"),
    S("prometheus-file", "yaml-key", "remove", helper="prometheus"),
    S("prometheus-loaded", "http", "reload", kind="prometheus"),
    S("grafana-file", "grep", "remove", kind="grafana-file"),
    S("grafana-db", "http", "delete", kind="grafana"),
    S("sre-catalog", "yaml-key", "remove", helper="sre", root="repo"),
    S("smoke-signal", "grep", "remove", globs=["services/homelab-functions/config/smoke-signal-targets.json", "runtime/services/homelab-functions/config/smoke-signal-targets.json", "services/homelab-smoke-signal/ops.yaml"]),
    S("log-watcher", "grep", "remove", globs=["services/homelab-log-watcher/**"], empty="watcher attaches every container; no named catalog"),
    S("homepage", "yaml-key", "remove", helper="homepage"),
    S("docs-generated", "grep", "remove", globs=["docs/generated/**", "runtime/docs/generated/**", ".site/services/**", "runtime/.site/services/**"]),
    S("docs-handwritten", "grep", "remove", globs=["docs/**/*.md"], skip=True),
    S("deploy-workflow", "grep", "remove", globs=[".github/workflows/deploy.yml"]),
    S("actions-secrets", "gh", "remove", kind="secrets"),
    S("host-overlay", "path", "remove", kind="overlay"),
    S("box-secrets", "path", "remove", kind="box-secrets"),
    S("runtime-dir", "path", "remove", needs="runtime", kind="runtime-dir"),
    S("deploy-state", "path", "remove", needs="runtime", kind="deploy-state"),
    S("image-history", "path", "remove", needs="runtime", kind="image-history"),
    S("named-volumes", "docker", "remove", key="volumes"),
    S("containers", "docker", "remove", key="containers"),
    S("local-images", "docker", "remove", key="images"),
    S("dangling-images", "docker", "remove", key="dangling"),
    S("backup-copies", "path", "remove", needs="runtime", kind="backup"),
    S("sre-runtime", "yaml-key", "remove", needs="runtime", helper="sre", root="runtime"),
    S("homepage-runtime", "grep", "reload", needs="runtime", globs=["runtime/services/homepage/config/services.yaml", "services/homepage/config/services.yaml"], display=True),
    S("ghcr-package", "gh", "delete", kind="ghcr"),
    S("repo-state", "gh", "archive", kind="repo"),
    S("open-prs", "gh", "none", kind="prs"),
    S("other-repos", "gh", "handoff", kind="search"),
    S("ha-entities", "http", "delete", kind="ha"),
    S("developer-checkouts", "path", "report", kind="dev"),
    S("retired-manifest", "grep", "keep", globs=["hosts/*/retired-services.yaml", "hosts/retired-services.yaml"], keep="deploy stop control"),
)


@dataclass
class Finding:
    surface: str
    found: str
    action: str
    leftover: bool = False


@dataclass
class Context:
    service: str
    repo: Path
    runtime: Path
    host: str
    mode: str
    keep_data: bool
    backup_dir: Path | None
    archive_to: Path | None
    offline: bool
    live_dir: Path | None
    overlay_root: Path
    secrets_root: Path
    home: Path
    remove_dev_checkouts: bool = False
    related: list[str] = field(default_factory=list)


def related_names(ctx: Context) -> list[str]:
    names = {ctx.service}
    prefix = ctx.service + "-"
    for path in (ctx.repo / "hosts").glob("*/retired-services.yaml"):
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("- "):
                name = stripped[2:].split("#", 1)[0].strip().strip("\"'")
                if name == ctx.service or name.startswith(prefix):
                    names.add(name)
    for root in (ctx.repo / "services", ctx.runtime / "services"):
        if root.is_dir():
            names.update(child.name for child in root.iterdir() if child.is_dir() and (child.name == ctx.service or child.name.startswith(prefix)))
    ctx.related = sorted(names)
    return ctx.related


def needles(ctx: Context, display: bool = False) -> list[str]:
    extra = [name.replace("-", " ") for name in ctx.related] if display else []
    return [word for name in ctx.related for word in (name, name.replace("-", "_"), f"{name}.home.feocco.com")] + extra


def hits_in(text: str, words: list[str]) -> list[str]:
    return [word for word in words if word.lower() in text.lower()]


def add(findings: list[Finding], surface: str, found: str, action: str, leftover: bool | None = None) -> None:
    findings.append(Finding(surface, found, action, leftover if leftover is not None else action in LEFTOVER))


def finish(findings: list[Finding], row: dict[str, Any], empty: str = "none") -> list[Finding]:
    if not findings:
        add(findings, row["name"], row.get("spec", {}).get("empty", empty), "none", leftover=False)
    return findings


def unchecked(row: dict[str, Any], detail: str) -> list[Finding]:
    return [Finding(row["name"], detail, "unchecked", False)]


def glob_files(ctx: Context, pattern: str) -> list[Path]:
    root, rel = (ctx.runtime, pattern[8:]) if pattern.startswith("runtime/") else (ctx.repo, pattern)
    if any(char in rel for char in "*?["):
        return sorted(path for path in root.glob(rel) if path.is_file())
    return [root / rel] if (root / rel).is_file() else []


def walk(root: Path) -> list[Path]:
    if not root.exists():
        return []
    out: list[Path] = []
    failed: list[OSError] = []

    def onerror(err: OSError) -> None:
        failed.append(err)

    for dirpath, dirnames, filenames in os.walk(root, onerror=onerror):
        dirnames[:] = [name for name in dirnames if name not in {".git", "__pycache__", "node_modules"}]
        out.extend(Path(dirpath) / name for name in filenames)
    if failed:
        raise failed[0]
    return out


def live_json(ctx: Context, name: str) -> Any:
    path = ctx.live_dir / name if ctx.live_dir else None
    if not path or not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    return json.loads(text) if path.suffix == ".json" else text


def http_json(url: str, token: str = "", headers: dict[str, str] | None = None, basic: tuple[str, str] | None = None) -> Any:
    req = urllib.request.Request(url, headers=headers or {})
    if basic:
        raw = base64.b64encode(f"{basic[0]}:{basic[1]}".encode("utf-8")).decode("ascii")
        req.add_header("Authorization", f"Basic {raw}")
    elif token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read().decode("utf-8"))


def env_files(ctx: Context) -> list[Path]:
    files: list[Path] = []
    host_dir = ctx.overlay_root / ctx.host
    shared = host_dir / "shared.env"
    if shared.is_file():
        files.append(shared)
    if host_dir.is_dir():
        files.extend(sorted(path for path in host_dir.glob("*.env") if path != shared))
    for root in (ctx.runtime, ctx.repo):
        services = root / "services"
        if services.is_dir():
            files.extend(sorted(services.glob("*/.env")))
            files.extend(sorted(services.glob("*/.env.config")))
    if ctx.secrets_root.is_dir():
        files.extend(sorted(path for path in ctx.secrets_root.rglob("*.env") if path.is_file()))
    return files


def secret_value(ctx: Context, *keys: str) -> str:
    for key in keys:
        value = os.environ.get(key, "").strip()
        if value:
            return value
    wanted = set(keys)
    for path in env_files(ctx):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, value = stripped.split("=", 1)
            cleaned = value.strip().strip("\"'")
            if key.strip() in wanted and cleaned:
                return cleaned
    return ""


def default_secrets_root() -> Path:
    for key in ("HOMELAB_BOX_SECRETS", "AUTHENTIK_SA_SECRETS_ROOT"):
        if os.environ.get(key):
            return Path(os.environ[key])
    for path in (Path.home() / "homelab-box-secrets", Path.home() / "agent-data" / "secrets"):
        if path.is_dir():
            return path
    return Path.home() / "homelab-box-secrets"


def scrape_identity(text: str) -> tuple[frozenset[str], frozenset[tuple[str, str]], frozenset[str]]:
    jobs: set[str] = set()
    targets: set[tuple[str, str]] = set()
    services: set[str] = set()
    job = ""
    in_targets = False
    for raw in str(text).splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        job_match = re.match(r"^\s*-?\s*job_name:\s*['\"]?([^'\"]+?)['\"]?\s*$", line)
        if job_match:
            job = job_match.group(1).strip()
            jobs.add(job)
            in_targets = False
            continue
        inline_targets = re.match(r"^\s*-?\s*targets:\s*\[(.*)\]\s*$", line)
        if inline_targets:
            for item in inline_targets.group(1).split(","):
                target = item.strip().strip("\"'")
                if target:
                    targets.add((job, target))
            in_targets = False
            continue
        if re.match(r"^\s*-?\s*targets:\s*$", line):
            in_targets = True
            continue
        if in_targets:
            target_match = re.match(r"^\s*-\s+['\"]?([^'\"]+?)['\"]?\s*$", line)
            if target_match:
                targets.add((job, target_match.group(1).strip()))
                continue
            in_targets = False
        service_match = re.match(r"^\s*service:\s*['\"]?([^'\"]+?)['\"]?\s*$", line)
        if service_match:
            services.add(service_match.group(1).strip())
    return frozenset(jobs), frozenset(targets), frozenset(services)


def scrape_mentions(text: str, ctx: Context) -> list[str]:
    jobs, targets, services = scrape_identity(text)
    hay = " ".join([*jobs, *services, *(target for _, target in targets)]).lower()
    return [word for word in needles(ctx) if word.lower() in hay]


def gh_out(args: list[str], retries: int = 1) -> str:
    last: Exception | None = None
    for attempt in range(retries):
        try:
            return subprocess.check_output(["gh", *args], text=True, stderr=subprocess.DEVNULL)
        except (subprocess.CalledProcessError, FileNotFoundError) as exc:
            last = exc
            time.sleep(min(8, 2 ** attempt))
    raise last or RuntimeError("gh failed")


def gh_run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["gh", *args], text=True, capture_output=True, check=False)


def search_code(query: str) -> list[str]:
    hits: list[str] = []
    page = 1
    while page <= 10:
        parsed = json.loads(
            gh_out(
                ["api", "-X", "GET", "search/code", "-f", f"q={query} user:feocco", "-F", "per_page=100", "-F", f"page={page}"],
                retries=6,
            )
            or "{}"
        )
        items = parsed.get("items") if isinstance(parsed, dict) else parsed
        rows = items if isinstance(items, list) else []
        for item in rows:
            repo = str((item.get("repository") or {}).get("full_name") or (item.get("repository") or {}).get("nameWithOwner") or "")
            if repo and not repo.endswith("/homelab-config"):
                hits.append(f"{repo}:{item.get('path') or ''}")
        if len(rows) < 100:
            break
        page += 1
    return hits


def grafana_match(uid: str, title: str, ctx: Context) -> bool:
    hay = f"{uid} {title}".lower().replace("_", "-")
    return (ctx.service == "streaming-sessions" and uid == "homelab_kafka_gc_pressure") or any(name.lower() in hay for name in ctx.related)


def related_child(name: str, related: list[str]) -> bool:
    return any(name == item or name.startswith(item) for item in related)


def find_grep(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    spec = row["spec"]
    if spec.get("kind") == "grafana-file":
        return find_grafana_file(ctx, row)
    words = needles(ctx, display=bool(spec.get("display")))
    findings: list[Finding] = []
    for pattern in spec["globs"]:
        for path in glob_files(ctx, pattern):
            if spec.get("skip") and (path.name in SKIP_DOCS or "generated" in path.parts):
                continue
            found = hits_in(path.read_text(encoding="utf-8", errors="replace"), ctx.related if spec.get("keep") else words)
            if found:
                label = str(path.relative_to(ctx.repo)) if ctx.repo in path.parents or path == ctx.repo else str(path)
                extra = f" ({spec['keep']})" if spec.get("keep") else ""
                add(findings, row["name"], f"{label}: {', '.join(found)}{extra}", row["action"], leftover=row["action"] in LEFTOVER)
    return finish(findings, row)


def yaml_hits(ctx: Context, helper: str, root: Path) -> list[str]:
    related = set(ctx.related)
    if helper == "host":
        return [f"{path.relative_to(root)}: {', '.join(name for name in catalog.parse_host_services(path) if name in related)}" for path in sorted((root / "hosts").glob("*/services.yaml")) if any(name in related for name in catalog.parse_host_services(path))]
    if helper == "compose":
        return [f"{compose}: {', '.join(catalog.parse_compose(compose)['containers'] or [name])}" for name in ctx.related for compose in (root / "services" / name / "docker-compose.yml", root / "services" / name / "compose.yml", ctx.runtime / "services" / name / "docker-compose.yml") if compose.is_file()]
    if helper == "prometheus":
        return [f"{path}: {', '.join(matched)}" for path in (root / "services/homelab-monitor/prometheus/prometheus.yml", ctx.runtime / "services/homelab-monitor/prometheus/prometheus.yml") if (matched := sorted(name for name in catalog.parse_prometheus_services(path) if name in related))]
    if helper == "sre":
        return find_sre_runtime(ctx, root)
    if helper == "caddy":
        hits = [f"{entry['service']} {entry['hostname']}" for entry in catalog.route_entries(root) if entry["service"] in related]
        hits += [f"retired-routes.yaml: {item.get('hostname', '')}" for item in catalog.caddy_retired_redirects(root) if any(name in item.get("hostname", "") for name in ctx.related)]
        generated = ctx.runtime / "services/caddy/Caddyfile"
        if generated.is_file():
            found = hits_in(generated.read_text(encoding="utf-8", errors="replace"), needles(ctx))
            if found:
                hits.append(f"runtime Caddyfile: {', '.join(found)}")
        return hits
    hits = [f"services/{name}/ops.yaml dashboard fields" for name in ctx.related if any(str(key).startswith("dashboard_") for key in catalog.service_manifests(root).get(name, {}))]
    return hits + [str(path) for path in (root / "services/homepage/manual-links.yaml", root / "services/homepage/config/services.yaml", ctx.runtime / "services/homepage/config/services.yaml") if path.is_file() and hits_in(path.read_text(encoding="utf-8", errors="replace"), needles(ctx, True))]


def find_yaml_key(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    findings: list[Finding] = []
    root = ctx.runtime if row["spec"].get("root") == "runtime" else ctx.repo
    for hit in yaml_hits(ctx, row["spec"]["helper"], root):
        add(findings, row["name"], hit, row["action"])
    return finish(findings, row)


def find_sre_runtime(ctx: Context, root: Path) -> list[str]:
    path = root / "services/homelab-sre-agent/config/services.yaml"
    repo_file = ctx.repo / "services/homelab-sre-agent/config/services.yaml"
    matched = sorted(name for name in catalog.parse_sre(path) if name in set(ctx.related))
    hits = [f"{path}: {', '.join(matched)}"] if matched else []
    if root == ctx.runtime and path.is_file() and repo_file.is_file() and path.resolve() != repo_file.resolve() and path.read_text() != repo_file.read_text():
        hits.append("runtime SRE catalog differs from git")
    return hits


def find_grafana_file(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    path = ctx.repo / "services/homelab-monitor/grafana/provisioning/alerting/rules.yml"
    findings: list[Finding] = []
    if not path.is_file():
        return finish(findings, row)
    body = path.read_text(encoding="utf-8")
    kept = re.findall(r"uid:\s*(\S+)", body.split("deleteRules:", 1)[1].split("groups:", 1)[0] if "deleteRules:" in body else "")
    if ctx.service == "streaming-sessions" and "homelab_kafka_gc_pressure" in kept:
        add(findings, row["name"], "deleteRules uid homelab_kafka_gc_pressure", "keep", leftover=False)
    live: list[str] = []
    uid = ""
    title = ""
    for line in body.split("groups:", 1)[-1].splitlines():
        uid_match = re.match(r"^\s+- uid:\s*(\S+)\s*$", line)
        if uid_match:
            if uid and grafana_match(uid, title, ctx):
                live.append(uid)
            uid, title = uid_match.group(1), ""
            continue
        title_match = re.match(r"^\s+title:\s*(.+?)\s*$", line)
        if title_match and uid:
            title = title_match.group(1)
    if uid and grafana_match(uid, title, ctx):
        live.append(uid)
    if live:
        add(findings, row["name"], "rules.yml still defines " + ", ".join(live), "remove")
        missing = [item for item in live if item not in kept]
        if missing:
            add(findings, row["name"], "deleteRules missing " + ", ".join(missing), "remove")
    return finish(findings, row)


def find_path(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    kind = row["spec"].get("kind", "")
    findings: list[Finding] = []
    if kind == "backup":
        return find_backup_copies(ctx, row)
    if kind == "overlay":
        for name in ctx.related:
            path = ctx.overlay_root / ctx.host / f"{name}.env"
            if path.is_file():
                keys = [line.split("=", 1)[0].strip() for line in path.read_text().splitlines() if "=" in line and not line.strip().startswith("#")]
                add(findings, row["name"], f"{path.name} keys: {', '.join(keys) or '(empty file)'}", "remove")
        return finish(findings, row)
    if kind == "box-secrets" and not ctx.secrets_root.is_dir():
        return unchecked(row, f"root missing: {ctx.secrets_root}")
    if kind in {"box-secrets", "deploy-state", "image-history"}:
        root = ctx.secrets_root if kind == "box-secrets" else ctx.runtime / ".homelab-deploy-state"
        try:
            walked = walk(root)
        except OSError as exc:
            return unchecked(row, f"unreadable: {root} ({exc.__class__.__name__})")
        paths = [path for path in walked if path.parent.name == "image-history" and path.suffix == ".json"] if kind == "image-history" else walked
        for path in paths:
            hit = any(name in str(path) for name in ctx.related) if kind == "box-secrets" else any(path.stem == name or path.stem.startswith(name + "-") for name in ctx.related) if kind == "image-history" else "image-history" not in path.parts and any(path.name.startswith(name) for name in ctx.related)
            if hit:
                add(findings, row["name"], str(path), "remove")
        return finish(findings, row)
    if kind == "dev":
        fixture = live_json(ctx, "dev-checkouts.json")
        if not ctx.home.is_dir() and not isinstance(fixture, list):
            return unchecked(row, f"host home missing: {ctx.home}")
        paths: list[Path] = []
        for folder, match in ((ctx.home / "Documents", "prefix"), (ctx.home / ".cursor/projects", "contains")):
            if folder.is_dir():
                paths.extend(child for child in folder.iterdir() if any((child.name == name or child.name.startswith(name)) if match == "prefix" else name in child.name for name in ctx.related))
        if isinstance(fixture, list):
            paths.extend(Path(str(item)) for item in fixture)
        action = "remove" if ctx.remove_dev_checkouts else "report"
        for path in dict.fromkeys(paths):
            add(findings, row["name"], str(path), action, leftover=ctx.remove_dev_checkouts)
        return finish(findings, row)
    root = ctx.runtime / "services" if kind == "runtime-dir" else ctx.repo / "services"
    if root.is_dir():
        for child in sorted(child for child in root.iterdir() if any(child.name == name or child.name.startswith(name + "-") for name in ctx.related)):
            add(findings, row["name"], str(child.relative_to(ctx.repo) if kind == "service-dir" else child), "archive" if ctx.keep_data and kind == "runtime-dir" else row["action"])
    return finish(findings, row)


COMPOSE_NAMES = ("docker-compose.yml", "compose.yml", "docker-compose.yaml", "compose.yaml")
ENV_INTERP = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}|\$([A-Za-z_][A-Za-z0-9_]*)")


def backup_service_dir(ctx: Context) -> Path:
    return ctx.runtime / "services/homelab-backup"


def backup_compose_file(ctx: Context) -> Path | None:
    service_dir = backup_service_dir(ctx)
    for name in COMPOSE_NAMES:
        path = service_dir / name
        if path.is_file():
            return path
    return None


def load_compose_env(service_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    dotenv = service_dir / ".env"
    if not dotenv.is_file():
        return env
    try:
        lines = dotenv.read_text(encoding="utf-8").splitlines()
    except OSError:
        return env
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key and key not in env:
            env[key] = value.strip().strip("\"'")
    return env


def interpolate_compose(value: str, env: dict[str, str]) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(3)
        default = match.group(2)
        if name in env:
            return env[name]
        return default if default is not None else match.group(0)

    return ENV_INTERP.sub(replace, value)


def strip_compose_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1]
    return value


def split_short_volume(entry: str) -> tuple[str, str] | None:
    text = strip_compose_quotes(entry.split(" #", 1)[0].strip())
    if not text or text.startswith("type:"):
        return None
    depth = 0
    parts: list[str] = []
    start = 0
    for index, char in enumerate(text):
        if char == "{":
            depth += 1
        elif char == "}" and depth:
            depth -= 1
        elif char == ":" and depth == 0:
            parts.append(text[start:index])
            start = index + 1
            if len(parts) == 2:
                break
    if not parts:
        return None
    source = parts[0]
    target = (parts[1] if len(parts) > 1 else text[start:]).split(":", 1)[0]
    return (source, target) if source and target else None


def compose_service_lines(compose: Path, service: str) -> list[str] | None:
    lines = compose.read_text(encoding="utf-8").splitlines()
    in_services = False
    services_indent = -1
    collecting = False
    service_indent = -1
    found = False
    out: list[str] = []
    for raw in lines:
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            if collecting:
                out.append(raw)
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if not in_services:
            if stripped == "services:":
                in_services = True
                services_indent = indent
            continue
        if indent <= services_indent:
            break
        if collecting and indent <= service_indent:
            collecting = False
        if collecting:
            out.append(raw)
            continue
        if stripped.endswith(":") and " " not in stripped[:-1] and strip_compose_quotes(stripped[:-1]) == service:
            found = True
            collecting = True
            service_indent = indent
            out.append(raw)
    return out if found else None


def compose_app_data_source(compose: Path) -> str | None:
    block = compose_service_lines(compose, "homelab-backup")
    if block is None:
        return None
    in_volumes = False
    volumes_indent = 0
    long_source = ""
    long_target = ""
    for raw in block:
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if stripped == "volumes:":
            in_volumes = True
            volumes_indent = indent
            long_source = long_target = ""
            continue
        if in_volumes and indent <= volumes_indent and stripped.endswith(":"):
            in_volumes = False
        if not in_volumes:
            continue
        if stripped.startswith("- "):
            if long_target == "/app/data" and long_source:
                return long_source
            long_source = long_target = ""
            item = stripped[2:].strip()
            if item.startswith("source:"):
                long_source = strip_compose_quotes(item.split(":", 1)[1])
                continue
            if item.startswith("target:"):
                long_target = strip_compose_quotes(item.split(":", 1)[1])
                continue
            parsed = split_short_volume(item)
            if parsed and parsed[1] == "/app/data":
                return parsed[0]
            continue
        if stripped.startswith("source:"):
            long_source = strip_compose_quotes(stripped.split(":", 1)[1])
        elif stripped.startswith("target:"):
            long_target = strip_compose_quotes(stripped.split(":", 1)[1])
        if long_target == "/app/data" and long_source:
            return long_source
    if long_target == "/app/data" and long_source:
        return long_source
    return None


def resolve_backup_bind(ctx: Context) -> tuple[Path | None, str]:
    compose = backup_compose_file(ctx)
    if compose is None:
        return None, f"runtime compose missing: {backup_service_dir(ctx)}"
    try:
        if compose_service_lines(compose, "homelab-backup") is None:
            return None, f"homelab-backup service missing: {compose}"
        source = compose_app_data_source(compose)
    except OSError as exc:
        return None, f"runtime compose unreadable: {compose} ({exc.__class__.__name__})"
    if not source:
        return None, f"compose has no /app/data bind: {compose}"
    resolved = interpolate_compose(source, load_compose_env(compose.parent))
    path = Path(resolved)
    if not path.is_absolute():
        path = compose.parent / path
    return path, ""


def leftover_backup_dir(ctx: Context) -> Path:
    return backup_service_dir(ctx) / "data"


def scan_backup_dir(ctx: Context, row_name: str, data: Path) -> list[Finding]:
    findings: list[Finding] = []
    try:
        children = list(data.iterdir())
    except OSError as exc:
        return [Finding(row_name, f"backup data dir unreadable: {data} ({exc.__class__.__name__})", "unchecked", False)]
    for path in children:
        if related_child(path.name, ctx.related):
            add(findings, row_name, str(path), "remove")
    state = data / "state.json"
    if state.exists():
        try:
            payload = json.loads(state.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            findings.append(Finding(row_name, f"backup state unreadable: {state} ({exc.__class__.__name__})", "unchecked", False))
            return findings
        if not isinstance(payload, dict):
            findings.append(Finding(row_name, f"backup state is not a JSON object: {state}", "unchecked", False))
            return findings
        for key in payload:
            if any(name in str(key) for name in ctx.related):
                add(findings, row_name, f"{state}: key {key}", "remove")
    if not findings:
        add(findings, row_name, "none", "none", leftover=False)
    return findings


def find_backup_copies(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    declared, reason = resolve_backup_bind(ctx)
    findings: list[Finding] = []
    if declared is None:
        findings.extend(unchecked(row, reason))
    elif not declared.exists():
        findings.extend(unchecked(row, f"backup data dir missing: {declared}"))
    elif not declared.is_dir():
        findings.extend(unchecked(row, f"backup data dir unreadable: {declared}"))
    else:
        findings.extend(scan_backup_dir(ctx, row["name"], declared))
    legacy = leftover_backup_dir(ctx)
    if legacy.exists() and (declared is None or legacy.resolve() != declared.resolve()):
        if not legacy.is_dir():
            findings.append(Finding("backup-copies-legacy", f"backup data dir unreadable: {legacy}", "unchecked", False))
        else:
            findings.extend(scan_backup_dir(ctx, "backup-copies-legacy", legacy))
    return findings


def backup_state_files(ctx: Context) -> list[Path]:
    paths: list[Path] = []
    declared, _reason = resolve_backup_bind(ctx)
    if declared is not None:
        paths.append(declared / "state.json")
    legacy = leftover_backup_dir(ctx) / "state.json"
    if declared is None or legacy.parent.resolve() != declared.resolve():
        paths.append(legacy)
    return paths


def find_dangling_images(ctx: Context, docker: str) -> list[str]:
    found: list[str] = []
    for image_id in subprocess.check_output([docker, "images", "-f", "dangling=true", "--format", "{{.ID}}"], text=True).splitlines():
        if any(name in subprocess.check_output([docker, "image", "inspect", image_id], text=True) for name in ctx.related):
            found.append(image_id)
    return found


def docker_payload(ctx: Context) -> dict[str, Any] | None:
    payload = live_json(ctx, "docker.json")
    if isinstance(payload, dict):
        return payload
    docker = shutil.which("docker")
    if ctx.offline or not docker:
        return None
    try:
        return {
            "containers": [line for line in subprocess.check_output([docker, "ps", "-a", "--format", "{{.Names}}"], text=True).splitlines() if line],
            "volumes": [line for line in subprocess.check_output([docker, "volume", "ls", "-q"], text=True).splitlines() if line],
            "images": [line for line in subprocess.check_output([docker, "images", "--format", "{{.Repository}}:{{.Tag}}"], text=True).splitlines() if line],
            "dangling": find_dangling_images(ctx, docker),
        }
    except subprocess.CalledProcessError:
        return None


def find_docker(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    payload = docker_payload(ctx)
    if payload is None:
        return unchecked(row, "docker not reachable")
    key = row["spec"]["key"]
    items = [str(item) for item in payload.get(key) or []]
    findings: list[Finding] = []
    for item in items if key == "dangling" else [item for item in items if any(name in item for name in ctx.related)]:
        add(findings, row["name"], item, row["action"])
    return finish(findings, row)


def find_http(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    kind = row["spec"]["kind"]
    findings: list[Finding] = []
    if kind == "prometheus":
        return find_prometheus_loaded(ctx, row)
    if kind == "authentik":
        payload = live_json(ctx, "authentik.json")
        if payload is None:
            token = secret_value(ctx, "AUTHENTIK_TOKEN")
            if ctx.offline or not token:
                return unchecked(row, "not checked (no Authentik token on this machine)")
            try:
                base = (secret_value(ctx, "AUTHENTIK_URL") or "https://auth.home.feocco.com").rstrip("/")
                blob = ""
                for path in ("/api/v3/core/applications/?page_size=100", "/api/v3/providers/oauth2/?page_size=100", "/api/v3/core/groups/?page_size=100"):
                    blob += json.dumps(http_json(base + path, token)).lower()
                payload = {"blob": blob}
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
                return unchecked(row, f"Authentik API not reachable ({exc.__class__.__name__})")
        matched = [name for name in ctx.related if name.lower() in json.dumps(payload).lower()]
        if matched:
            add(findings, row["name"], "live objects: " + ", ".join(matched), "delete")
        return finish(findings, row)
    if kind == "dns":
        fixture = live_json(ctx, "dns.json")
        if fixture is None and ctx.offline:
            return unchecked(row, "offline and no dns.json fixture")
        for name in ctx.related:
            host = f"{name}.home.feocco.com"
            if isinstance(fixture, dict) and host in fixture:
                if fixture[host] and fixture[host] != "nxdomain":
                    add(findings, row["name"], f"{host} -> {fixture[host]}", "delete")
                continue
            if ctx.offline:
                continue
            try:
                payload = http_json("https://cloudflare-dns.com/dns-query?" + urllib.parse.urlencode({"name": host, "type": "A"}), headers={"accept": "application/dns-json"})
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
                add(findings, row["name"], f"{host} doh-error:{exc.__class__.__name__}", "unchecked", leftover=False)
                continue
            if payload.get("Status") != 3 and payload.get("Answer"):
                add(findings, row["name"], f"{host} answers", "delete")
        return finish(findings, row, "no A record")
    if kind == "grafana":
        payload = live_json(ctx, "grafana-rules.json")
        rules = payload if isinstance(payload, list) else list((payload or {}).get("rules") or [])
        if payload is None:
            url = (secret_value(ctx, "GRAFANA_URL") or "http://127.0.0.1:3000").rstrip("/")
            token = secret_value(ctx, "GRAFANA_TOKEN")
            password = secret_value(ctx, "GRAFANA_ADMIN_PASSWORD")
            user = secret_value(ctx, "GRAFANA_ADMIN_USER") or "admin"
            if ctx.offline or (not token and not password):
                return unchecked(row, "Grafana API not reachable")
            try:
                parsed = http_json(url + "/api/v1/provisioning/alert-rules", token=token, basic=None if token else (user, password))
                rules = parsed if isinstance(parsed, list) else []
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
                return unchecked(row, "Grafana API not reachable")
        hits = [str(rule.get("uid") or rule.get("title")) for rule in rules if grafana_match(str(rule.get("uid") or ""), str(rule.get("title") or ""), ctx)]
        if hits:
            add(findings, row["name"], "DB rules: " + ", ".join(hits), "delete")
        return finish(findings, row)
    payload = live_json(ctx, "ha.json")
    if payload is None:
        if ctx.offline:
            return unchecked(row, "no Home Assistant fixture or live dump")
        url = secret_value(ctx, "HA_URL").rstrip("/")
        token = secret_value(ctx, "HA_LONG_LIVED_TOKEN", "HA_TOKEN")
        if not url or not token:
            return unchecked(row, "no Home Assistant fixture or live dump")
        try:
            payload = http_json(url + "/api/states", token)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            return unchecked(row, f"Home Assistant API not reachable ({exc.__class__.__name__})")
    matched = [name for name in ctx.related if name.lower() in json.dumps(payload).lower()]
    if matched:
        add(findings, row["name"], ", ".join(matched), "delete")
    return finish(findings, row)


def find_prometheus_loaded(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    loaded = live_json(ctx, "prometheus-loaded.yml")
    findings: list[Finding] = []
    if loaded is None and not ctx.offline:
        try:
            loaded = str(http_json(os.environ.get("PROMETHEUS_URL", "http://127.0.0.1:9090").rstrip("/") + "/api/v1/status/config").get("data", {}).get("yaml") or "")
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, AttributeError):
            loaded = None
    if not loaded:
        return unchecked(row, "loaded config not reachable")
    found = scrape_mentions(str(loaded), ctx)
    if found:
        add(findings, row["name"], "loaded config still names " + ", ".join(found), "reload")
    disk = ctx.runtime / "services/homelab-monitor/prometheus/prometheus.yml"
    disk = disk if disk.is_file() else ctx.repo / "services/homelab-monitor/prometheus/prometheus.yml"
    if disk.is_file() and scrape_identity(str(loaded)) != scrape_identity(disk.read_text(encoding="utf-8")):
        add(findings, row["name"], f"loaded config differs from {disk}", "reload")
    return finish(findings, row, "loaded config matches runtime file")


def find_gh(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    kind = row["spec"]["kind"]
    findings: list[Finding] = []
    if kind == "secrets":
        declared = ctx.repo / "service-secrets.yaml"
        if declared.is_file():
            found = hits_in(declared.read_text(encoding="utf-8"), ctx.related)
            if found:
                add(findings, row["name"], f"service-secrets.yaml: {', '.join(found)}", "remove")
        fixture = live_json(ctx, "actions-secrets.txt")
        names_file = os.environ.get("HOMELAB_ACTIONS_SECRET_NAMES_FILE")
        names: list[str] = []
        names_checked = False
        if isinstance(fixture, str):
            names = [line.strip() for line in fixture.splitlines() if line.strip()]
            names_checked = True
        elif names_file and Path(names_file).is_file():
            names = [line.strip() for line in Path(names_file).read_text().splitlines() if line.strip()]
            names_checked = True
        elif not ctx.offline:
            try:
                names = [line.strip() for line in gh_out(["secret", "list", "-R", "feocco/homelab-config", "--json", "name", "-q", ".[].name"]).splitlines() if line.strip()]
                names_checked = True
            except (subprocess.CalledProcessError, FileNotFoundError, RuntimeError):
                add(findings, row["name"], "gh secret list unavailable", "unchecked", leftover=False)
                names_checked = True
        if not names_checked:
            add(findings, row["name"], "offline and no actions-secrets fixture", "unchecked", leftover=False)
        token = ctx.service.replace("-", "_").upper()
        for name in names:
            if name.startswith(token + "__") or any(rel.replace("-", "_").upper() in name for rel in ctx.related):
                add(findings, row["name"], f"Actions secret name {name}", "remove")
        return finish(findings, row, "no matching secret names")
    if kind == "ghcr":
        payload = live_json(ctx, "ghcr.json")
        names: list[str] = []
        if isinstance(payload, list):
            names = [str(item) for item in payload]
        elif isinstance(payload, dict):
            names = [str(item) for item in payload.get("packages") or []]
        elif ctx.offline:
            return unchecked(row, "offline and no ghcr.json fixture")
        else:
            completed = gh_run(["api", "users/feocco/packages?package_type=container&per_page=100"])
            err = f"{completed.stderr}\n{completed.stdout}"
            if completed.returncode:
                if "403" in err or "read:packages" in err.lower():
                    return unchecked(row, "unchecked: token lacks read:packages")
                return unchecked(row, "GHCR package list unavailable")
            try:
                parsed = json.loads(completed.stdout or "[]")
                names = [str(item.get("name") or "") for item in parsed] if isinstance(parsed, list) else []
            except json.JSONDecodeError:
                return unchecked(row, "GHCR package list unavailable")
        for name in names:
            if any(rel == name or name.startswith(rel) for rel in ctx.related):
                add(findings, row["name"], name, "delete")
        return finish(findings, row)
    if kind == "repo":
        source = f"feocco/{ctx.service}"
        payload = live_json(ctx, "repo.json")
        if payload is None and ctx.offline:
            return unchecked(row, f"{source} not checked offline")
        if payload is None:
            try:
                payload = json.loads(gh_out(["api", f"repos/{source}"]))
            except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError, RuntimeError):
                return unchecked(row, f"{source} lookup failed")
        if isinstance(payload, dict) and payload.get("archived"):
            return finish(findings, row, f"{source} archived")
        add(findings, row["name"], f"{source} still writable", "archive")
        return findings
    if kind == "prs":
        payload = live_json(ctx, "prs.json")
        rows = payload if isinstance(payload, list) else []
        if payload is None and not ctx.offline:
            try:
                rows = json.loads(gh_out(["pr", "list", "-R", "feocco/homelab-config", "--state", "open", "--json", "number,title,headRefName"]) or "[]")
            except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError, RuntimeError):
                return unchecked(row, "gh pr list unavailable")
        for item in rows:
            if any(name.lower() in json.dumps(item).lower() for name in ctx.related):
                add(findings, row["name"], f"#{item.get('number')} {item.get('title')}", "none", leftover=True)
        return finish(findings, row)
    payload = live_json(ctx, "code-search.json")
    hits = [str(item) for item in payload] if isinstance(payload, list) else []
    if payload is None and ctx.offline:
        return unchecked(row, "offline and no code-search.json fixture")
    if payload is None:
        try:
            hits.extend(search_code(ctx.service))
        except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError, RuntimeError) as exc:
            return unchecked(row, f"gh search code unavailable ({exc.__class__.__name__})")
    for hit in hits:
        repo = hit.split(":", 1)[0]
        if repo in RETAINED_REPOS or hit in RETAINED_PATHS:
            add(findings, row["name"], f"{hit} (owned by {repo}; retained history)", "keep", leftover=False)
        else:
            add(findings, row["name"], f"{hit} (owned by {repo})", "handoff")
    return finish(findings, row)


FINDERS = {"grep": find_grep, "yaml-key": find_yaml_key, "path": find_path, "docker": find_docker, "http": find_http, "gh": find_gh}


def inventory(ctx: Context) -> list[Finding]:
    related_names(ctx)
    findings: list[Finding] = []
    for row in SURFACES:
        if row.get("needs") == "runtime" and not ctx.runtime.is_dir():
            detail = f"runtime compose missing: {ctx.runtime / 'services/homelab-backup'}" if row["name"] == "backup-copies" else f"runtime root missing: {ctx.runtime}"
            findings.extend(unchecked(row, detail))
        else:
            findings.extend(FINDERS[row["find"]](ctx, row))
    return findings


def format_table(findings: list[Finding]) -> str:
    rows = [("surface", "found", "action")]
    rows.extend((item.surface, item.found.replace("\n", " "), item.action) for item in findings)
    widths = [max(len(row[index]) for row in rows) for index in range(3)]
    lines = ["  ".join(cell.ljust(widths[index]) for index, cell in enumerate(row)).rstrip() for row in rows]
    lines.insert(1, "  ".join("-" * widths[index] for index in range(3)))
    return "\n".join(lines) + "\n"


def backup(ctx: Context) -> dict:
    if ctx.backup_dir is None:
        raise SystemExit("destructive steps need --backup-dir")
    ctx.backup_dir.mkdir(parents=True, exist_ok=True)
    archive = ctx.backup_dir / f"{ctx.service}.tar.gz"
    record_path = ctx.backup_dir / f"{ctx.service}.backup.json"
    if not archive.is_file():
        with tarfile.open(archive, "w:gz") as tar:
            paths = [ctx.runtime / "services" / name for name in ctx.related if (ctx.runtime / "services" / name).exists()]
            if not paths:
                marker = ctx.backup_dir / "empty-marker"
                marker.write_text("no runtime data\n", encoding="utf-8")
                tar.add(marker, arcname="empty-marker")
                marker.unlink()
            for path in paths:
                tar.add(path, arcname=path.name)
        record_path.write_text(json.dumps({"archive": str(archive), "size": archive.stat().st_size, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}) + "\n")
    record = json.loads(record_path.read_text()) if record_path.is_file() and archive.is_file() else {}
    digest = hashlib.sha256(archive.read_bytes()).hexdigest() if archive.is_file() else ""
    if not record or not archive.is_file() or archive.stat().st_size != record.get("size") or digest != record.get("sha256") or archive.stat().st_size <= 0:
        raise SystemExit("backup missing or checksum mismatch; refuse destructive steps")
    with tempfile.TemporaryDirectory() as tmp, tarfile.open(archive, "r:gz") as tar:
        tar.extractall(tmp, filter="data")
        if not list(Path(tmp).iterdir()):
            raise SystemExit("restore smoke test extracted nothing; refuse destructive steps")
    record["restore_smoke"] = "ok"
    record_path.write_text(json.dumps(record) + "\n")
    return record


def drop_named_blocks(text: str, names: list[str]) -> str:
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    skip: int | None = None
    for line in lines:
        indent = len(line) - len(line.lstrip(" "))
        if skip is not None and not (line.strip() and indent <= skip):
            continue
        skip = None
        if any(re.match(rf"^- {re.escape(name)}\s*$", line.strip()) or re.match(rf"^{re.escape(name)}:\s*$", line.strip()) for name in names):
            skip = indent
            continue
        out.append(line)
    return "".join(out)


def drop_list_items(text: str, item_re: str, keep: Callable[[str], bool]) -> str:
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    index = 0
    pattern = re.compile(item_re)
    while index < len(lines):
        if not pattern.match(lines[index]):
            out.append(lines[index])
            index += 1
            continue
        indent = len(lines[index]) - len(lines[index].lstrip(" "))
        block = [lines[index]]
        index += 1
        while index < len(lines) and not (lines[index].strip() and len(lines[index]) - len(lines[index].lstrip(" ")) <= indent):
            block.append(lines[index])
            index += 1
        if keep("".join(block)):
            out.extend(block)
    return "".join(out)


def edit_prometheus_yml(text: str, names: list[str]) -> str:
    def belongs(block: str) -> bool:
        return any(re.search(rf"^\s+service:\s*{re.escape(name)}\s*$", block, re.M) or f"{name}.home.feocco.com" in block for name in names)

    return drop_list_items(text, r"^\s+- targets:\s*$", lambda block: not belongs(block))


def edit_grafana_rules(text: str, ctx: Context) -> tuple[str, list[str]]:
    removed: list[str] = []

    def keep(block: str) -> bool:
        uid_match = re.search(r"^\s+- uid:\s*(\S+)\s*$", block, re.M)
        title_match = re.search(r"^\s+title:\s*(.+?)\s*$", block, re.M)
        uid = uid_match.group(1) if uid_match else ""
        title = title_match.group(1) if title_match else ""
        if uid and grafana_match(uid, title, ctx):
            removed.append(uid)
            return False
        return True

    return drop_list_items(text, r"^\s+- uid:\s*\S+\s*$", keep), removed


def ensure_delete_rules(text: str, uids: list[str]) -> str:
    wanted: list[str] = []
    existing = re.findall(r"uid:\s*(\S+)", text.split("groups:", 1)[0] if "deleteRules:" in text else "")
    for uid in [*uids, *existing, "homelab_kafka_gc_pressure" if "homelab_kafka_gc_pressure" in text.split("groups:", 1)[0] else ""]:
        if uid and uid not in wanted:
            wanted.append(uid)
    if not wanted:
        return text
    block = "deleteRules:\n" + "".join(f"  - orgId: 1\n    uid: {uid}\n" for uid in wanted)
    if "deleteRules:" in text:
        before, rest = text.split("deleteRules:", 1)
        return before + block + (("\ngroups:" + rest.split("groups:", 1)[1]) if "groups:" in rest else "")
    if "groups:" in text:
        return text.split("groups:", 1)[0].rstrip() + "\n\n" + block + "\ngroups:" + text.split("groups:", 1)[1]
    return text.rstrip() + "\n\n" + block


def edit_file(path: Path, ctx: Context) -> None:
    original = path.read_text(encoding="utf-8")
    name = path.name
    if name == "prometheus.yml":
        updated = edit_prometheus_yml(original, ctx.related)
    elif name == "rules.yml":
        updated, removed = edit_grafana_rules(original, ctx)
        updated = ensure_delete_rules(updated, removed + (["homelab_kafka_gc_pressure"] if ctx.service == "streaming-sessions" else []))
    elif name.endswith(".json"):
        try:
            payload = json.loads(original)
        except json.JSONDecodeError:
            return
        if not (isinstance(payload, dict) and isinstance(payload.get("targets"), list)):
            return
        payload["targets"] = [row for row in payload["targets"] if not (isinstance(row, dict) and str(row.get("service") or "") in ctx.related)]
        updated = json.dumps(payload, indent=2) + "\n"
    elif name.endswith(".md"):
        updated = "".join(line for line in original.splitlines(keepends=True) if not any(item in line or item.replace("-", " ") in line.lower() for item in ctx.related))
    else:
        updated = drop_list_items(drop_named_blocks(original, ctx.related), r"^\s+- hostname:\s*\S+\s*$", lambda block: not any(f"{rel}.home.feocco.com" in block or rel in block for rel in ctx.related))
    if updated != original:
        path.write_text(updated, encoding="utf-8")


def on_docker_host(ctx: Context) -> bool:
    addrs = [line.split(":", 1)[1].strip() for path in (ctx.repo / "hosts").glob("*/services.yaml") for line in path.read_text().splitlines() if line.strip().startswith("bind_addr:")]
    for cmd in (["ip", "addr", "show"], ["ifconfig"]):
        try:
            out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL)
        except (subprocess.CalledProcessError, FileNotFoundError):
            continue
        if any(re.search(rf"inet {re.escape(addr)}([\s/]|$)", out) for addr in addrs if addr):
            return True
    return False


def found_path(ctx: Context, found: str) -> Path | None:
    raw = found.split(":", 1)[0].strip()
    path = Path(raw)
    if path.is_absolute() and path.exists():
        return path
    for root in (ctx.repo, ctx.runtime, ctx.overlay_root / ctx.host, ctx.secrets_root, ctx.home):
        if (root / raw).exists():
            return root / raw
    return None


def apply_fixture_live(ctx: Context) -> None:
    if not ctx.live_dir:
        return
    loaded = ctx.live_dir / "prometheus-loaded.yml"
    if loaded.is_file():
        loaded.write_text("\n".join(line for line in loaded.read_text().splitlines() if not any(name in line for name in needles(ctx))) + "\n")
    rules_path = ctx.live_dir / "grafana-rules.json"
    if rules_path.is_file():
        rules = json.loads(rules_path.read_text())
        if isinstance(rules, list):
            rules_path.write_text(json.dumps([rule for rule in rules if rule.get("uid") != "homelab_kafka_gc_pressure" and not any(name in json.dumps(rule) for name in ctx.related)], indent=2) + "\n")
    docker_path = ctx.live_dir / "docker.json"
    if docker_path.is_file():
        payload = json.loads(docker_path.read_text())
        for key in ("containers", "volumes", "images"):
            payload[key] = [item for item in payload.get(key) or [] if not any(name in str(item) for name in ctx.related)]
        payload["dangling"] = []
        docker_path.write_text(json.dumps(payload, indent=2) + "\n")
    dns_path = ctx.live_dir / "dns.json"
    if dns_path.is_file():
        payload = json.loads(dns_path.read_text())
        for name in ctx.related:
            payload.pop(f"{name}.home.feocco.com", None)
        dns_path.write_text(json.dumps(payload, indent=2) + "\n")
    authentik = ctx.live_dir / "authentik.json"
    if authentik.is_file():
        authentik.write_text("{}\n")
    secrets = ctx.live_dir / "actions-secrets.txt"
    if secrets.is_file():
        kept = [line for line in secrets.read_text().splitlines() if not any(rel.replace("-", "_").upper() in line for rel in ctx.related)]
        secrets.write_text("\n".join(kept) + ("\n" if kept else ""))


def apply_live(ctx: Context) -> None:
    if ctx.offline or ctx.live_dir:
        apply_fixture_live(ctx)
        return
    if not on_docker_host(ctx):
        raise SystemExit("live --apply runs only on the Docker host; this machine must not execute destructive steps")
    docker = shutil.which("docker") or ""
    if not docker:
        raise SystemExit("docker is required for live --apply")
    for name in ctx.related:
        subprocess.run([docker, "compose", "-p", name, "down", "--remove-orphans"], check=False)
    payload = docker_payload(ctx) or {}
    for container in payload.get("containers") or []:
        if any(name in container for name in ctx.related):
            subprocess.run([docker, "rm", "-f", container], check=False)
    for volume in payload.get("volumes") or []:
        if any(name in volume for name in ctx.related):
            subprocess.run([docker, "volume", "rm", "-f", volume], check=False)
    for image in list(payload.get("images") or []) + list(payload.get("dangling") or []):
        if image in (payload.get("dangling") or []) or any(name in str(image) for name in ctx.related):
            subprocess.run([docker, "rmi", "-f", image], check=False)


def apply_packages(ctx: Context) -> None:
    path = ctx.live_dir / "ghcr.json" if ctx.live_dir else None
    if path and path.is_file():
        payload = json.loads(path.read_text())
        names = payload if isinstance(payload, list) else list(payload.get("packages") or [])
        path.write_text(json.dumps([name for name in names if not any(name == rel or str(name).startswith(rel) for rel in ctx.related)], indent=2) + "\n")
        return
    if ctx.offline:
        return
    for name in ctx.related:
        if subprocess.run(["gh", "api", "-X", "DELETE", f"user/packages/container/{name}"], check=False, capture_output=True, text=True).returncode:
            raise SystemExit(f"GHCR package {name} was not deleted; use a packages-scoped token or delete it manually")


def apply_archive_repo(ctx: Context) -> None:
    path = ctx.live_dir / "repo.json" if ctx.live_dir else None
    if path and path.is_file():
        payload = json.loads(path.read_text())
        payload["archived"] = True
        path.write_text(json.dumps(payload, indent=2) + "\n")
        return
    if not ctx.offline:
        subprocess.run(["gh", "api", "-X", "PATCH", f"repos/feocco/{ctx.service}", "-f", "archived=true"], check=True)


def draft_git_pr(ctx: Context) -> None:
    try:
        subprocess.check_output(["git", "-C", str(ctx.repo), "rev-parse", "--is-inside-work-tree"], text=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return
    if not subprocess.check_output(["git", "-C", str(ctx.repo), "status", "--porcelain"], text=True):
        return
    branch = subprocess.check_output(["git", "-C", str(ctx.repo), "rev-parse", "--abbrev-ref", "HEAD"], text=True).strip()
    if branch == "main":
        branch = f"decommission/{ctx.service}"
        subprocess.run(["git", "-C", str(ctx.repo), "checkout", "-b", branch], check=True)
    subprocess.run(["git", "-C", str(ctx.repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(ctx.repo), "commit", "-m", f"chore(decommission): remove remaining traces of {ctx.service}"], check=True)
    if ctx.offline:
        return
    subprocess.run(["git", "-C", str(ctx.repo), "push", "-u", "origin", "HEAD"], check=True)
    body_file = (ctx.backup_dir or ctx.repo) / f"decommission-{ctx.service}-pr.md"
    body_file.write_text(f"## Summary\n\nRemove remaining git traces of `{ctx.service}`.\n\n## Verification\n\n`./scripts/homelab-decommission {ctx.service} --verify`\n")
    subprocess.run(["gh", "pr", "create", "--draft", "--base", "main", "--head", branch, "--title", f"chore(decommission): remove remaining traces of {ctx.service}", "--body-file", str(body_file)], check=True, cwd=str(ctx.repo))


def apply(ctx: Context) -> None:
    record = backup(ctx)
    findings = inventory(ctx)
    files = [ctx.repo / path for path in ("services/homelab-monitor/grafana/provisioning/alerting/rules.yml", "service-secrets.yaml", "services/homelab-sre-agent/config/services.yaml", "services/homelab-monitor/prometheus/prometheus.yml", "services/caddy/retired-routes.yaml", "services/homepage/manual-links.yaml")]
    files += [ctx.runtime / path for path in ("services/homelab-sre-agent/config/services.yaml", "services/homelab-monitor/prometheus/prometheus.yml", "services/caddy/Caddyfile", "services/homepage/config/services.yaml", "services/homelab-monitor/grafana/provisioning/alerting/rules.yml")]
    files += list((ctx.repo / "hosts").glob("*/services.yaml"))
    for row in SURFACES:
        for pattern in row["spec"].get("globs", []):
            files.extend(glob_files(ctx, pattern))
    files += [path for finding in findings if (path := found_path(ctx, finding.found)) and path.is_file()]
    for path in dict.fromkeys(files):
        if path.is_file() and path.name not in SKIP_DOCS and "retired-services.yaml" not in path.name:
            edit_file(path, ctx)
    for base in (ctx.repo, ctx.runtime):
        generator = base / "scripts/generate-docs-service-index"
        if generator.is_file():
            subprocess.run([str(generator), "--base-dir", str(base)], check=False)
    if ctx.keep_data:
        manifest = ctx.repo / "hosts/retired-services.yaml"
        existing = manifest.read_text() if manifest.is_file() else "services:\n"
        if ctx.service not in existing:
            manifest.write_text(existing.rstrip() + f"\n  {ctx.service}:\n    mode: keep-data\n    backup: {ctx.archive_to or ctx.backup_dir}\n    sha256: {record['sha256']}\n    size: {record['size']}\n\n")
    for finding in findings:
        path = found_path(ctx, finding.found) if finding.leftover and finding.action in {"remove", "archive"} else None
        if path is None or (finding.surface in {"backup-copies", "backup-copies-legacy"} and path.name == "state.json"):
            continue
        if finding.surface == "runtime-dir" and ctx.keep_data and ctx.archive_to and path.is_dir():
            dest = ctx.archive_to / path.name
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(path, dest)
        if finding.surface == "host-overlay":
            overlay = ctx.overlay_root / ctx.host / finding.found.split()[0]
            overlay.unlink(missing_ok=True)
            continue
        if path.is_file() and path.suffix in {".yml", ".yaml", ".md", ".json"} and "services" in path.parts and not related_child(path.parent.name, ctx.related):
            continue
        shutil.rmtree(path) if path.is_dir() else path.unlink(missing_ok=True)
    for state in backup_state_files(ctx):
        if state.is_file():
            try:
                payload = json.loads(state.read_text())
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict):
                updated = {key: value for key, value in payload.items() if not any(name in str(key) for name in ctx.related)}
                if updated != payload:
                    state.write_text(json.dumps(updated) + "\n")
    runtime_sre = ctx.runtime / "services/homelab-sre-agent/config/services.yaml"
    repo_sre = ctx.repo / "services/homelab-sre-agent/config/services.yaml"
    if runtime_sre.is_file() and repo_sre.is_file() and runtime_sre.resolve() != repo_sre.resolve():
        runtime_sre.write_text(repo_sre.read_text(encoding="utf-8"), encoding="utf-8")
    apply_live(ctx)
    apply_packages(ctx)
    apply_archive_repo(ctx)
    draft_git_pr(ctx)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="homelab-decommission", description="Plan, apply, or verify retirement of one homelab service.")
    parser.add_argument("service")
    for flag in ("--plan", "--apply", "--verify", "--remove", "--keep-data", "--remove-dev-checkouts"):
        parser.add_argument(flag, action="store_true")
    parser.add_argument("--offline", action="store_true", help="Skip live API and gh lookups. Read --live-dir fixtures instead. A missing fixture is unchecked.")
    for opt in ("--backup-dir", "--archive-to", "--repo", "--runtime-dir", "--live-dir", "--overlay-root", "--secrets-root", "--home"):
        parser.add_argument(opt, default="")
    parser.add_argument("--host", default="macmini")
    args = parser.parse_args(argv)
    try:
        return run_mode(args)
    except SystemExit:
        raise
    except Exception as exc:
        print(f"decommission failed: {exc.__class__.__name__}", file=sys.stderr)
        return 2


def run_mode(args: argparse.Namespace) -> int:
    if (args.apply and args.verify) or (args.keep_data and args.remove):
        print("choose one mode", file=sys.stderr)
        return 2
    repo = Path(args.repo).resolve() if args.repo else Path(__file__).resolve().parent.parent.parent
    runtime = Path(args.runtime_dir).resolve() if args.runtime_dir else Path(os.environ.get("HOMELAB_RUNTIME_DIR") or Path.home() / "homelab-config-runtime")
    ctx = Context(args.service, repo, runtime, args.host, "apply" if args.apply else "verify" if args.verify else "plan", bool(args.keep_data), Path(args.backup_dir).resolve() if args.backup_dir else None, Path(args.archive_to).resolve() if args.archive_to else None, bool(args.offline), Path(args.live_dir).resolve() if args.live_dir else None, Path(args.overlay_root) if args.overlay_root else Path.home() / "homelab-private-config", Path(args.secrets_root) if args.secrets_root else default_secrets_root(), Path(args.home).resolve() if args.home else Path.home(), bool(args.remove_dev_checkouts))
    if args.apply:
        related_names(ctx)
        if any(name in catalog.parse_host_services(path) and catalog.parse_host_services(path)[name].get("enabled") is not False for path in (ctx.repo / "hosts").glob("*/services.yaml") for name in ctx.related):
            print(f"{ctx.service} is still enabled on a host; refusing --apply", file=sys.stderr)
            return 2
        if not ctx.offline and not ctx.live_dir and not on_docker_host(ctx):
            raise SystemExit("live --apply runs only on the Docker host; this machine must not execute destructive steps")
        apply(ctx)
        print(f"applied decommission for {ctx.service}")
        print("git changes are on a draft pull request; this tool does not push to main")
        return 0
    findings = inventory(ctx)
    if not args.verify:
        print(f"plan {ctx.service} ({'keep-data' if ctx.keep_data else 'remove'})")
    print(format_table(findings), end="")
    if not args.verify:
        return 0
    leftovers = [item for item in findings if item.leftover]
    missing = [item for item in findings if item.action == "unchecked"]
    for label, rows in (("leftovers", leftovers), ("unchecked", missing)):
        if rows:
            print(label + ":", file=sys.stderr)
            for item in rows:
                print(f"  {item.surface}: {item.found}", file=sys.stderr)
    if leftovers:
        return 1
    if missing:
        print(f"verify: incomplete for {ctx.service}; unchecked surfaces remain")
        for item in missing:
            print(f"  {item.surface}: {item.found}")
        return 2
    print(f"verify: zero traces for {ctx.service}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
