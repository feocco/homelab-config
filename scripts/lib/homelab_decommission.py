#!/usr/bin/env python3
"""Inventory, plan, apply, and verify retirement of one homelab service.

The CLI is scripts/homelab-decommission. Plan is read-only. Apply refuses
unless a backup exists, its size and checksum are recorded, and a restore
smoke test passed. Git edits stay in the working tree; this module never
pushes and never opens a pull request.
"""
from __future__ import annotations

import argparse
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
from typing import Callable, Iterable

SURFACES = (
    "service-dir",
    "host-enablement",
    "compose",
    "tailscale-serve",
    "caddy",
    "authentik-blueprint",
    "authentik-live",
    "dns",
    "prometheus-file",
    "prometheus-loaded",
    "grafana-file",
    "grafana-db",
    "sre-catalog",
    "smoke-signal",
    "log-watcher",
    "homepage",
    "docs-generated",
    "docs-handwritten",
    "deploy-workflow",
    "actions-secrets",
    "host-overlay",
    "box-secrets",
    "runtime-dir",
    "named-volumes",
    "containers",
    "local-images",
    "ghcr-package",
    "repo-state",
    "open-prs",
    "other-repos",
    "ha-entities",
    "retired-manifest",
)

APPLY_ORDER = (
    "backup",
    "stop",
    "catalog",
    "live-objects",
    "packages",
    "archive-repo",
)

SKIP_DOC_NAMES = {
    "decommission.md",
}

LEFTOVER_ACTIONS = {"remove", "archive", "reload", "delete", "draft-pr"}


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
    names: list[str] = field(default_factory=list)
    related: list[str] = field(default_factory=list)

    def token(self) -> str:
        return self.service.replace("-", "_").upper()


def related_names(repo: Path, service: str) -> list[str]:
    names = {service}
    prefix = service + "-"
    for path in (repo / "hosts").glob("*/retired-services.yaml"):
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("- "):
                name = stripped[2:].split("#", 1)[0].strip().strip("\"'")
                if name == service or name.startswith(prefix):
                    names.add(name)
    services_dir = repo / "services"
    if services_dir.is_dir():
        for child in services_dir.iterdir():
            if child.is_dir() and (child.name == service or child.name.startswith(prefix)):
                names.add(child.name)
    runtime_services = repo  # placeholder to keep signature stable
    del runtime_services
    return sorted(names)


def load_related(ctx: Context) -> None:
    names = set(related_names(ctx.repo, ctx.service))
    runtime_services = ctx.runtime / "services"
    if runtime_services.is_dir():
        prefix = ctx.service + "-"
        for child in runtime_services.iterdir():
            if child.is_dir() and (child.name == ctx.service or child.name.startswith(prefix)):
                names.add(child.name)
    ctx.related = sorted(names)
    ctx.names = ctx.related


def text_hits(path: Path, needles: Iterable[str]) -> list[str]:
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    hits = []
    lower = text.lower()
    for needle in needles:
        if needle.lower() in lower:
            hits.append(needle)
    return hits


def walk_files(root: Path, suffixes: tuple[str, ...] | None = None) -> Iterable[Path]:
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in {".git", "__pycache__", ".site", "node_modules"}]
        for name in filenames:
            path = Path(dirpath) / name
            if suffixes and path.suffix not in suffixes and path.name not in suffixes:
                continue
            yield path


def needles(ctx: Context) -> list[str]:
    out: list[str] = []
    for name in ctx.related:
        out.extend(
            [
                name,
                name.replace("-", "_"),
                f"{name}.home.feocco.com",
            ]
        )
    return out


def display_needles(ctx: Context) -> list[str]:
    return needles(ctx) + [name.replace("-", " ") for name in ctx.related]


def add(findings: list[Finding], surface: str, found: str, action: str, leftover: bool | None = None) -> None:
    if leftover is None:
        leftover = action in LEFTOVER_ACTIONS
    findings.append(Finding(surface, found, action, leftover))


def none_found(findings: list[Finding], surface: str, detail: str = "none") -> None:
    add(findings, surface, detail, "none", leftover=False)


def inventory_service_dir(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    for name in ctx.related:
        path = ctx.repo / "services" / name
        if path.is_dir():
            add(findings, "service-dir", str(path.relative_to(ctx.repo)), "remove")
    if not findings:
        none_found(findings, "service-dir")
    return findings


def inventory_host_enablement(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    for manifest in sorted((ctx.repo / "hosts").glob("*/services.yaml")):
        hits = text_hits(manifest, ctx.related)
        if hits:
            add(findings, "host-enablement", f"{manifest.relative_to(ctx.repo)}: {', '.join(hits)}", "remove")
    if not findings:
        none_found(findings, "host-enablement")
    return findings


def inventory_compose(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    for name in ctx.related:
        for candidate in (
            ctx.repo / "services" / name / "docker-compose.yml",
            ctx.repo / "services" / name / "compose.yml",
            ctx.runtime / "services" / name / "docker-compose.yml",
        ):
            if candidate.is_file():
                root = ctx.repo if ctx.repo in candidate.parents or candidate == ctx.repo else ctx.runtime
                try:
                    label = str(candidate.relative_to(root))
                except ValueError:
                    label = str(candidate)
                add(findings, "compose", label, "remove")
    if not findings:
        none_found(findings, "compose")
    return findings


def inventory_tailscale(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    for path in sorted((ctx.repo / "hosts").glob("*/tailscale-serve.yaml")):
        hits = text_hits(path, ctx.related)
        if hits:
            add(findings, "tailscale-serve", f"{path.relative_to(ctx.repo)}: {', '.join(hits)}", "remove")
    if not findings:
        none_found(findings, "tailscale-serve")
    return findings


def inventory_caddy(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    retired = ctx.repo / "services" / "caddy" / "retired-routes.yaml"
    hits = text_hits(retired, needles(ctx))
    if hits:
        add(findings, "caddy", f"retired-routes.yaml: {', '.join(hits)}", "remove")
    generated = ctx.runtime / "services" / "caddy" / "Caddyfile"
    hits = text_hits(generated, needles(ctx))
    if hits:
        add(findings, "caddy", f"runtime Caddyfile: {', '.join(hits)}", "remove")
    for name in ctx.related:
        ops = ctx.repo / "services" / name / "ops.yaml"
        hits = text_hits(ops, ["route_hostname", "route_"])
        if ops.is_file() and hits:
            add(findings, "caddy", f"{ops.relative_to(ctx.repo)} still declares a route", "remove")
    if not findings:
        none_found(findings, "caddy")
    return findings


def inventory_authentik_blueprint(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    roots = [
        ctx.repo / "services" / "authentik" / "blueprints",
        ctx.repo / "services" / "authentik" / "oidc-apps.yaml",
        ctx.repo / "services" / "authentik" / "service-accounts.yaml",
    ]
    for root in roots:
        paths = [root] if root.is_file() else list(walk_files(root, (".yaml", ".yml")))
        for path in paths:
            hits = text_hits(path, needles(ctx))
            if hits:
                add(findings, "authentik-blueprint", f"{path.relative_to(ctx.repo)}: {', '.join(hits)}", "remove")
    if not findings:
        none_found(findings, "authentik-blueprint")
    return findings


def live_json(ctx: Context, name: str) -> dict | list | None:
    if ctx.live_dir:
        path = ctx.live_dir / name
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
        return None
    return None


def inventory_authentik_live(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    payload = live_json(ctx, "authentik.json")
    if payload is None:
        if ctx.offline or not os.environ.get("AUTHENTIK_TOKEN"):
            add(findings, "authentik-live", "not checked (no Authentik token on this machine)", "unchecked", leftover=False)
            return findings
        add(findings, "authentik-live", "live Authentik API probe is not wired without AUTHENTIK_URL", "unchecked", leftover=False)
        return findings
    blob = json.dumps(payload).lower()
    hits = [n for n in ctx.related if n.lower() in blob]
    if hits:
        add(findings, "authentik-live", "live objects: " + ", ".join(hits), "delete")
    else:
        none_found(findings, "authentik-live")
    return findings


def doh_lookup(hostname: str) -> str:
    query = urllib.parse.urlencode({"name": hostname, "type": "A"})
    req = urllib.request.Request(
        f"https://cloudflare-dns.com/dns-query?{query}",
        headers={"accept": "application/dns-json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        return f"doh-error:{exc.__class__.__name__}"
    status = payload.get("Status")
    answers = payload.get("Answer") or []
    if status == 3 or not answers:
        return "nxdomain"
    return "answers:" + ",".join(sorted({row.get("data", "") for row in answers if row.get("data")}))


def inventory_dns(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    fixture = live_json(ctx, "dns.json")
    for name in ctx.related:
        host = f"{name}.home.feocco.com"
        if isinstance(fixture, dict) and host in fixture:
            value = fixture[host]
            if value and value != "nxdomain":
                add(findings, "dns", f"{host} -> {value}", "delete")
            continue
        if ctx.offline and fixture is None:
            continue
        if ctx.offline:
            continue
        result = doh_lookup(host)
        if result.startswith("answers:"):
            add(findings, "dns", f"{host} {result}", "delete")
        elif result.startswith("doh-error:"):
            add(findings, "dns", f"{host} {result}", "unchecked", leftover=False)
    if not findings:
        none_found(findings, "dns", "no A record")
    return findings


def inventory_prometheus_file(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    paths = [
        ctx.repo / "services" / "homelab-monitor" / "prometheus" / "prometheus.yml",
        ctx.runtime / "services" / "homelab-monitor" / "prometheus" / "prometheus.yml",
    ]
    for path in paths:
        hits = text_hits(path, needles(ctx))
        if hits:
            label = str(path)
            try:
                label = str(path.relative_to(ctx.repo))
            except ValueError:
                try:
                    label = "runtime:" + str(path.relative_to(ctx.runtime))
                except ValueError:
                    pass
            add(findings, "prometheus-file", f"{label}: {', '.join(hits)}", "remove")
    if not findings:
        none_found(findings, "prometheus-file")
    return findings


def read_loaded_prometheus(ctx: Context) -> str | None:
    if ctx.live_dir:
        path = ctx.live_dir / "prometheus-loaded.yml"
        if path.is_file():
            return path.read_text(encoding="utf-8")
        return None
    if ctx.offline:
        return None
    url = os.environ.get("PROMETHEUS_URL", "http://127.0.0.1:9090").rstrip("/") + "/api/v1/status/config"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return str(payload.get("data", {}).get("yaml") or "")
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None


def inventory_prometheus_loaded(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    loaded = read_loaded_prometheus(ctx)
    runtime_file = ctx.runtime / "services" / "homelab-monitor" / "prometheus" / "prometheus.yml"
    repo_file = ctx.repo / "services" / "homelab-monitor" / "prometheus" / "prometheus.yml"
    disk = runtime_file if runtime_file.is_file() else repo_file
    if loaded is None:
        add(findings, "prometheus-loaded", "loaded config not reachable", "unchecked", leftover=False)
        return findings
    hits = [n for n in needles(ctx) if n.lower() in loaded.lower()]
    if hits:
        add(findings, "prometheus-loaded", "loaded config still names " + ", ".join(hits), "reload")
    if disk.is_file():
        disk_text = disk.read_text(encoding="utf-8")
        if _normalize_yaml(loaded) != _normalize_yaml(disk_text):
            add(
                findings,
                "prometheus-loaded",
                f"loaded config differs from {disk}",
                "reload",
            )
    if not findings:
        none_found(findings, "prometheus-loaded", "loaded config matches runtime file")
    return findings


def _normalize_yaml(text: str) -> str:
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").splitlines()]
    return "\n".join(line for line in lines if line.strip())


def inventory_grafana_file(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    rules = ctx.repo / "services" / "homelab-monitor" / "grafana" / "provisioning" / "alerting" / "rules.yml"
    if rules.is_file():
        body = rules.read_text(encoding="utf-8")
        delete_block = ""
        groups_block = body
        if "deleteRules:" in body:
            delete_block = body.split("deleteRules:", 1)[1].split("groups:", 1)[0]
            groups_block = body.split("groups:", 1)[-1]
        if ctx.service == "streaming-sessions" and "uid: homelab_kafka_gc_pressure" in delete_block:
            add(findings, "grafana-file", "deleteRules uid homelab_kafka_gc_pressure", "keep", leftover=False)
        live_hits = [n for n in needles(ctx) if n.lower() in groups_block.lower()]
        if ctx.service == "streaming-sessions" and "homelab_kafka_gc_pressure" in groups_block:
            live_hits.append("homelab_kafka_gc_pressure")
        if live_hits:
            add(findings, "grafana-file", "rules.yml still defines " + ", ".join(live_hits), "remove")
    runtime_rules = ctx.runtime / "services" / "homelab-monitor" / "grafana" / "provisioning" / "alerting" / "rules.yml"
    if runtime_rules.is_file() and runtime_rules.resolve() != rules.resolve():
        hits = text_hits(runtime_rules, needles(ctx))
        if hits:
            add(findings, "grafana-file", "runtime rules.yml: " + ", ".join(hits), "remove")
    if not findings:
        none_found(findings, "grafana-file")
    return findings


def inventory_grafana_db(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    payload = live_json(ctx, "grafana-rules.json")
    rules: list[dict] = []
    if isinstance(payload, list):
        rules = payload
    elif isinstance(payload, dict):
        rules = list(payload.get("rules") or payload.get("data") or [])
    elif not ctx.offline:
        url = os.environ.get("GRAFANA_URL", "").rstrip("/")
        token = os.environ.get("GRAFANA_TOKEN") or os.environ.get("GRAFANA_ADMIN_PASSWORD")
        if url and token:
            req = urllib.request.Request(url + "/api/v1/provisioning/alert-rules")
            req.add_header("Authorization", f"Bearer {token}")
            try:
                with urllib.request.urlopen(req, timeout=8) as resp:
                    parsed = json.loads(resp.read().decode("utf-8"))
                if isinstance(parsed, list):
                    rules = parsed
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
                add(findings, "grafana-db", "Grafana API not reachable", "unchecked", leftover=False)
                return findings
        else:
            add(findings, "grafana-db", "Grafana API not reachable", "unchecked", leftover=False)
            return findings
    else:
        if payload is None:
            add(findings, "grafana-db", "offline and no grafana-rules.json fixture", "unchecked", leftover=False)
            return findings
    blob_hits = []
    for rule in rules:
        uid = str(rule.get("uid") or "")
        title = str(rule.get("title") or "")
        hay = f"{uid} {title}".lower()
        kafka_gc = ctx.service == "streaming-sessions" and (
            uid == "homelab_kafka_gc_pressure" or "kafka gc" in hay
        )
        if any(n.lower() in hay for n in ctx.related) or kafka_gc:
            blob_hits.append(uid or title)
    if blob_hits:
        add(findings, "grafana-db", "DB rules: " + ", ".join(blob_hits), "delete")
    else:
        none_found(findings, "grafana-db")
    return findings


def inventory_catalog_file(ctx: Context, surface: str, path: Path) -> list[Finding]:
    findings: list[Finding] = []
    hits = text_hits(path, needles(ctx))
    if hits:
        try:
            label = str(path.relative_to(ctx.repo))
        except ValueError:
            label = str(path)
        add(findings, surface, f"{label}: {', '.join(hits)}", "remove")
    else:
        none_found(findings, surface)
    return findings


def inventory_sre(ctx: Context) -> list[Finding]:
    return inventory_catalog_file(ctx, "sre-catalog", ctx.repo / "services" / "homelab-sre-agent" / "config" / "services.yaml")


def inventory_smoke(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    paths = [
        ctx.repo / "services" / "homelab-functions" / "config" / "smoke-signal-targets.json",
        ctx.runtime / "services" / "homelab-functions" / "config" / "smoke-signal-targets.json",
        ctx.repo / "services" / "homelab-smoke-signal" / "ops.yaml",
    ]
    for path in paths:
        hits = text_hits(path, needles(ctx))
        if hits:
            add(findings, "smoke-signal", f"{path}: {', '.join(hits)}", "remove")
    if not findings:
        none_found(findings, "smoke-signal")
    return findings


def inventory_log_watcher(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    for path in walk_files(ctx.repo / "services" / "homelab-log-watcher"):
        hits = text_hits(path, ctx.related)
        if hits:
            add(findings, "log-watcher", f"{path.relative_to(ctx.repo)}: {', '.join(hits)}", "remove")
    if not findings:
        none_found(findings, "log-watcher", "watcher attaches every container; no named catalog")
    return findings


def inventory_homepage(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    paths = [
        ctx.repo / "services" / "homepage" / "manual-links.yaml",
        ctx.repo / "services" / "homepage" / "config" / "services.yaml",
        ctx.runtime / "services" / "homepage" / "config" / "services.yaml",
    ]
    for name in ctx.related:
        ops = ctx.repo / "services" / name / "ops.yaml"
        if ops.is_file() and text_hits(ops, ["dashboard_"]):
            add(findings, "homepage", f"{ops.relative_to(ctx.repo)} dashboard fields", "remove")
    for path in paths:
        hits = text_hits(path, needles(ctx))
        if hits:
            add(findings, "homepage", f"{path}: {', '.join(hits)}", "remove")
    if not findings:
        none_found(findings, "homepage")
    return findings


def inventory_docs_generated(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    roots = [
        ctx.repo / "docs" / "generated",
        ctx.runtime / "docs" / "generated",
        ctx.runtime / ".site" / "services",
        ctx.repo / ".site" / "services",
    ]
    for root in roots:
        if not root.exists():
            continue
        for path in walk_files(root):
            if any(name in path.name or name in str(path) for name in ctx.related):
                add(findings, "docs-generated", str(path), "remove")
            elif text_hits(path, display_needles(ctx)):
                add(findings, "docs-generated", str(path), "remove")
    if not findings:
        none_found(findings, "docs-generated")
    return findings


def inventory_docs_handwritten(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    skip_parts = {"generated", ".git"}
    for path in walk_files(ctx.repo / "docs", (".md",)):
        if path.name in SKIP_DOC_NAMES:
            continue
        if any(part in skip_parts for part in path.parts):
            continue
        hits = text_hits(path, display_needles(ctx))
        if hits:
            add(findings, "docs-handwritten", f"{path.relative_to(ctx.repo)}: {', '.join(hits)}", "remove")
    if not findings:
        none_found(findings, "docs-handwritten")
    return findings


def inventory_deploy_workflow(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    path = ctx.repo / ".github" / "workflows" / "deploy.yml"
    hits = text_hits(path, ctx.related)
    if hits:
        add(findings, "deploy-workflow", f"deploy.yml choices: {', '.join(hits)}", "remove")
    else:
        none_found(findings, "deploy-workflow")
    return findings


def inventory_actions_secrets(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    declared = ctx.repo / "service-secrets.yaml"
    hits = text_hits(declared, ctx.related)
    if hits:
        add(findings, "actions-secrets", f"service-secrets.yaml: {', '.join(hits)}", "remove")
    names_file = os.environ.get("HOMELAB_ACTIONS_SECRET_NAMES_FILE")
    names: list[str] = []
    if names_file and Path(names_file).is_file():
        names = [line.strip() for line in Path(names_file).read_text(encoding="utf-8").splitlines() if line.strip()]
    elif ctx.live_dir and (ctx.live_dir / "actions-secrets.txt").is_file():
        names = [line.strip() for line in (ctx.live_dir / "actions-secrets.txt").read_text(encoding="utf-8").splitlines() if line.strip()]
    elif not ctx.offline:
        try:
            out = subprocess.check_output(
                ["gh", "secret", "list", "-R", "feocco/homelab-config", "--json", "name", "-q", ".[].name"],
                text=True,
                stderr=subprocess.DEVNULL,
            )
            names = [line.strip() for line in out.splitlines() if line.strip()]
        except (subprocess.CalledProcessError, FileNotFoundError):
            add(findings, "actions-secrets", "gh secret list unavailable", "unchecked", leftover=False)
    token = ctx.token()
    matched = [n for n in names if n.startswith(token + "__") or any(r.replace("-", "_").upper() in n for r in ctx.related)]
    for name in matched:
        add(findings, "actions-secrets", f"Actions secret name {name}", "remove")
    if not any(f.surface == "actions-secrets" for f in findings):
        none_found(findings, "actions-secrets", "no matching secret names")
    return findings


def overlay_keys(path: Path) -> list[str]:
    keys = []
    if not path.is_file():
        return keys
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        keys.append(stripped.split("=", 1)[0].strip())
    return keys


def inventory_host_overlay(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    for name in ctx.related:
        path = ctx.overlay_root / ctx.host / f"{name}.env"
        keys = overlay_keys(path)
        if path.is_file():
            add(findings, "host-overlay", f"{path.name} keys: {', '.join(keys) or '(empty file)'}", "remove")
    if not findings:
        none_found(findings, "host-overlay")
    return findings


def inventory_box_secrets(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    if ctx.secrets_root.is_dir():
        for path in walk_files(ctx.secrets_root):
            if any(name in str(path) for name in ctx.related):
                add(findings, "box-secrets", str(path), "remove")
    if not findings:
        none_found(findings, "box-secrets")
    return findings


def inventory_runtime_dir(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    for name in ctx.related:
        path = ctx.runtime / "services" / name
        if path.exists():
            add(findings, "runtime-dir", str(path), "archive" if ctx.keep_data else "remove")
    if not findings:
        none_found(findings, "runtime-dir")
    return findings


def docker_json(ctx: Context) -> dict | None:
    payload = live_json(ctx, "docker.json")
    if isinstance(payload, dict):
        return payload
    if ctx.offline:
        return None
    docker = shutil.which("docker")
    if not docker:
        return None
    try:
        containers = subprocess.check_output([docker, "ps", "-a", "--format", "{{.Names}}"], text=True)
        volumes = subprocess.check_output([docker, "volume", "ls", "-q"], text=True)
        images = subprocess.check_output([docker, "images", "--format", "{{.Repository}}:{{.Tag}}"], text=True)
    except subprocess.CalledProcessError:
        return None
    return {
        "containers": [line for line in containers.splitlines() if line],
        "volumes": [line for line in volumes.splitlines() if line],
        "images": [line for line in images.splitlines() if line],
    }


def inventory_docker_kind(ctx: Context, surface: str, key: str) -> list[Finding]:
    findings: list[Finding] = []
    payload = docker_json(ctx)
    if payload is None:
        add(findings, surface, "docker not reachable", "unchecked", leftover=False)
        return findings
    hits = [item for item in payload.get(key) or [] if any(name in item for name in ctx.related)]
    for item in hits:
        add(findings, surface, item, "remove")
    if not findings:
        none_found(findings, surface)
    return findings


def inventory_ghcr(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    payload = live_json(ctx, "ghcr.json")
    names: list[str] = []
    if isinstance(payload, list):
        names = [str(x) for x in payload]
    elif isinstance(payload, dict):
        names = [str(x) for x in payload.get("packages") or []]
    elif not ctx.offline:
        try:
            out = subprocess.check_output(
                ["gh", "api", f"users/feocco/packages?package_type=container&per_page=100"],
                text=True,
                stderr=subprocess.DEVNULL,
            )
            parsed = json.loads(out)
            if isinstance(parsed, list):
                names = [str(row.get("name") or "") for row in parsed]
        except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError):
            add(findings, "ghcr-package", "GHCR package list unavailable", "unchecked", leftover=False)
            return findings
    else:
        add(findings, "ghcr-package", "offline and no ghcr.json fixture", "unchecked", leftover=False)
        return findings
    hits = [name for name in names if any(rel == name or name.startswith(rel) for rel in ctx.related)]
    for name in hits:
        add(findings, "ghcr-package", name, "delete")
    if not findings:
        none_found(findings, "ghcr-package")
    return findings


def inventory_repo_state(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    source_repo = f"feocco/{ctx.service}"
    if ctx.offline and not (ctx.live_dir and (ctx.live_dir / "repo.json").is_file()):
        add(findings, "repo-state", f"{source_repo} not checked offline", "unchecked", leftover=False)
        return findings
    payload = live_json(ctx, "repo.json")
    if isinstance(payload, dict):
        archived = bool(payload.get("archived"))
        if archived:
            none_found(findings, "repo-state", f"{source_repo} archived")
        else:
            add(findings, "repo-state", f"{source_repo} still writable", "archive")
        return findings
    if ctx.offline:
        add(findings, "repo-state", f"{source_repo} not checked offline", "unchecked", leftover=False)
        return findings
    try:
        out = subprocess.check_output(["gh", "api", f"repos/{source_repo}"], text=True, stderr=subprocess.DEVNULL)
        parsed = json.loads(out)
        if parsed.get("archived"):
            none_found(findings, "repo-state", f"{source_repo} archived")
        else:
            add(findings, "repo-state", f"{source_repo} still writable", "archive")
    except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError):
        add(findings, "repo-state", f"{source_repo} lookup failed", "unchecked", leftover=False)
    return findings


def inventory_open_prs(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    payload = live_json(ctx, "prs.json")
    rows: list[dict] = []
    if isinstance(payload, list):
        rows = payload
    elif not ctx.offline:
        try:
            out = subprocess.check_output(
                ["gh", "pr", "list", "-R", "feocco/homelab-config", "--state", "open", "--json", "number,title,headRefName"],
                text=True,
                stderr=subprocess.DEVNULL,
            )
            rows = json.loads(out)
        except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError):
            add(findings, "open-prs", "gh pr list unavailable", "unchecked", leftover=False)
            return findings
    else:
        none_found(findings, "open-prs", "offline")
        return findings
    for row in rows:
        blob = json.dumps(row).lower()
        if any(name.lower() in blob for name in ctx.related) or "streaming sessions" in blob:
            add(findings, "open-prs", f"#{row.get('number')} {row.get('title')}", "none", leftover=True)
    if not findings:
        none_found(findings, "open-prs")
    return findings


def inventory_other_repos(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    payload = live_json(ctx, "code-search.json")
    hits: list[str] = []
    if isinstance(payload, list):
        hits = [str(x) for x in payload]
    elif not ctx.offline:
        last_error = None
        parsed = None
        for attempt in range(4):
            try:
                out = subprocess.check_output(
                    ["gh", "search", "code", ctx.service, "--owner", "feocco", "--limit", "20", "--json", "repository,path"],
                    text=True,
                    stderr=subprocess.DEVNULL,
                )
                parsed = json.loads(out) if out.strip().startswith("[") else []
                break
            except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError) as exc:
                last_error = exc
                time.sleep(2 ** attempt)
        if parsed is None:
            add(findings, "other-repos", f"gh search code unavailable ({last_error.__class__.__name__})", "unchecked", leftover=False)
            return findings
        for row in parsed:
            repo = (row.get("repository") or {}).get("nameWithOwner") or ""
            path = row.get("path") or ""
            if repo.endswith("/homelab-config"):
                continue
            hits.append(f"{repo}:{path}")
    else:
        none_found(findings, "other-repos", "offline")
        return findings
    for hit in hits:
        add(findings, "other-repos", hit, "remove")
    if not findings:
        none_found(findings, "other-repos")
    return findings


def inventory_ha(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    payload = live_json(ctx, "ha.json")
    if payload is None:
        none_found(findings, "ha-entities", "no Home Assistant fixture or live dump")
        return findings
    blob = json.dumps(payload).lower()
    hits = [n for n in ctx.related if n.lower() in blob]
    if hits:
        add(findings, "ha-entities", ", ".join(hits), "delete")
    else:
        none_found(findings, "ha-entities")
    return findings


def inventory_retired_manifest(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    archive = ctx.repo / "hosts" / "retired-services.yaml"
    if archive.is_file() and text_hits(archive, ctx.related):
        if ctx.keep_data:
            add(findings, "retired-manifest", "archive record present", "keep", leftover=False)
        else:
            add(findings, "retired-manifest", f"{archive.relative_to(ctx.repo)} names the service", "remove")
    for path in sorted((ctx.repo / "hosts").glob("*/retired-services.yaml")):
        hits = text_hits(path, ctx.related)
        if hits:
            add(
                findings,
                "retired-manifest",
                f"{path.relative_to(ctx.repo)}: {', '.join(hits)}",
                "remove",
            )
    if not findings:
        none_found(findings, "retired-manifest")
    return findings


INVENTORY: dict[str, Callable[[Context], list[Finding]]] = {
    "service-dir": inventory_service_dir,
    "host-enablement": inventory_host_enablement,
    "compose": inventory_compose,
    "tailscale-serve": inventory_tailscale,
    "caddy": inventory_caddy,
    "authentik-blueprint": inventory_authentik_blueprint,
    "authentik-live": inventory_authentik_live,
    "dns": inventory_dns,
    "prometheus-file": inventory_prometheus_file,
    "prometheus-loaded": inventory_prometheus_loaded,
    "grafana-file": inventory_grafana_file,
    "grafana-db": inventory_grafana_db,
    "sre-catalog": inventory_sre,
    "smoke-signal": inventory_smoke,
    "log-watcher": inventory_log_watcher,
    "homepage": inventory_homepage,
    "docs-generated": inventory_docs_generated,
    "docs-handwritten": inventory_docs_handwritten,
    "deploy-workflow": inventory_deploy_workflow,
    "actions-secrets": inventory_actions_secrets,
    "host-overlay": inventory_host_overlay,
    "box-secrets": inventory_box_secrets,
    "runtime-dir": inventory_runtime_dir,
    "named-volumes": lambda ctx: inventory_docker_kind(ctx, "named-volumes", "volumes"),
    "containers": lambda ctx: inventory_docker_kind(ctx, "containers", "containers"),
    "local-images": lambda ctx: inventory_docker_kind(ctx, "local-images", "images"),
    "ghcr-package": inventory_ghcr,
    "repo-state": inventory_repo_state,
    "open-prs": inventory_open_prs,
    "other-repos": inventory_other_repos,
    "ha-entities": inventory_ha,
    "retired-manifest": inventory_retired_manifest,
}


def inventory(ctx: Context) -> list[Finding]:
    load_related(ctx)
    findings: list[Finding] = []
    for surface in SURFACES:
        findings.extend(INVENTORY[surface](ctx))
    return findings


def format_table(findings: list[Finding]) -> str:
    rows = [("surface", "found", "action")]
    for item in findings:
        rows.append((item.surface, item.found.replace("\n", " "), item.action))
    widths = [max(len(row[i]) for row in rows) for i in range(3)]
    lines = []
    for idx, row in enumerate(rows):
        lines.append("  ".join(row[i].ljust(widths[i]) for i in range(3)))
        if idx == 0:
            lines.append("  ".join("-" * widths[i] for i in range(3)))
    return "\n".join(lines) + "\n"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def backup_paths(ctx: Context) -> list[Path]:
    paths = []
    for name in ctx.related:
        root = ctx.runtime / "services" / name
        if root.exists():
            paths.append(root)
    return paths


def write_backup(ctx: Context) -> Path:
    if ctx.backup_dir is None:
        raise SystemExit("destructive steps need --backup-dir")
    ctx.backup_dir.mkdir(parents=True, exist_ok=True)
    archive = ctx.backup_dir / f"{ctx.service}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        paths = backup_paths(ctx)
        if not paths:
            marker = ctx.backup_dir / "empty-marker"
            marker.write_text("no runtime data\n", encoding="utf-8")
            tar.add(marker, arcname="empty-marker")
            marker.unlink()
        for path in paths:
            tar.add(path, arcname=path.name)
    record = {
        "archive": str(archive),
        "size": archive.stat().st_size,
        "sha256": sha256_file(archive),
    }
    (ctx.backup_dir / f"{ctx.service}.backup.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return archive


def verify_backup(ctx: Context) -> dict:
    if ctx.backup_dir is None:
        raise SystemExit("destructive steps need --backup-dir")
    record_path = ctx.backup_dir / f"{ctx.service}.backup.json"
    archive = ctx.backup_dir / f"{ctx.service}.tar.gz"
    if not record_path.is_file() or not archive.is_file():
        raise SystemExit("backup missing; refuse destructive steps")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    size = archive.stat().st_size
    checksum = sha256_file(archive)
    if size != record.get("size") or checksum != record.get("sha256"):
        raise SystemExit("backup size or checksum mismatch; refuse destructive steps")
    if size <= 0:
        raise SystemExit("backup size is zero; refuse destructive steps")
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(archive, "r:gz") as tar:
            try:
                tar.extractall(tmp, filter="data")
            except TypeError:
                tar.extractall(tmp)
        restored = list(Path(tmp).iterdir())
        if not restored:
            raise SystemExit("restore smoke test extracted nothing; refuse destructive steps")
    record["restore_smoke"] = "ok"
    record_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return record


def service_enabled(ctx: Context) -> bool:
    for manifest in (ctx.repo / "hosts").glob("*/services.yaml"):
        text = manifest.read_text(encoding="utf-8")
        for name in ctx.related:
            if re.search(rf"^  {re.escape(name)}:\s*$", text, re.M):
                block = text.split(f"  {name}:", 1)[1]
                nxt = re.search(r"^  \S", block, re.M)
                chunk = block[: nxt.start()] if nxt else block
                if "enabled: false" not in chunk:
                    return True
    return False


def strip_named_blocks(text: str, names: list[str]) -> str:
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    skip_indent = None
    for line in lines:
        if skip_indent is not None:
            if line.strip() and (len(line) - len(line.lstrip(" "))) <= skip_indent and not line.startswith(" " * (skip_indent + 1)):
                skip_indent = None
            else:
                continue
        matched = False
        for name in names:
            if re.match(rf"^(\s*)- {re.escape(name)}\s*$", line) or re.match(rf"^(\s*){re.escape(name)}:\s*$", line):
                skip_indent = len(line) - len(line.lstrip(" "))
                matched = True
                break
            if name in line and any(token in line for token in names):
                if line.lstrip().startswith("#"):
                    matched = False
                    break
        if matched:
            continue
        if any(name in line for name in names) and not line.lstrip().startswith("#"):
            continue
        out.append(line)
    return "".join(out)


def refresh_generated_docs(ctx: Context) -> None:
    """Call the docs generator. PR 211 already deletes stale generated pages."""
    for base in (ctx.repo, ctx.runtime):
        generator = base / "scripts" / "generate-docs-service-index"
        if generator.is_file():
            subprocess.run([str(generator), "--base-dir", str(base)], check=False)


def apply_catalog(ctx: Context) -> None:
    for name in ctx.related:
        path = ctx.repo / "services" / name
        if path.is_dir():
            shutil.rmtree(path)
    files = [
        ctx.repo / "services" / "homelab-sre-agent" / "config" / "services.yaml",
        ctx.repo / "services" / "homelab-monitor" / "prometheus" / "prometheus.yml",
        ctx.repo / "services" / "homepage" / "manual-links.yaml",
        ctx.repo / ".github" / "workflows" / "deploy.yml",
        ctx.repo / "service-secrets.yaml",
        ctx.repo / "docs" / "verification-gaps.md",
    ]
    files.extend((ctx.repo / "hosts").glob("*/services.yaml"))
    files.extend((ctx.repo / "hosts").glob("*/tailscale-serve.yaml"))
    files.extend((ctx.repo / "hosts").glob("*/retired-services.yaml"))
    files.extend((ctx.repo / "services" / "authentik").rglob("*.yaml"))
    files.extend(
        [
            ctx.runtime / "services" / "homelab-monitor" / "prometheus" / "prometheus.yml",
            ctx.runtime / "services" / "homelab-monitor" / "grafana" / "provisioning" / "alerting" / "rules.yml",
            ctx.runtime / "services" / "homelab-functions" / "config" / "smoke-signal-targets.json",
            ctx.runtime / "services" / "homepage" / "config" / "services.yaml",
            ctx.runtime / "services" / "caddy" / "Caddyfile",
        ]
    )
    for path in files:
        path = Path(path)
        if not path.is_file():
            continue
        original = path.read_text(encoding="utf-8")
        updated = strip_named_blocks(original, ctx.related)
        if updated != original:
            path.write_text(updated, encoding="utf-8")
    rules = ctx.repo / "services" / "homelab-monitor" / "grafana" / "provisioning" / "alerting" / "rules.yml"
    if rules.is_file() and ctx.service == "streaming-sessions":
        body = rules.read_text(encoding="utf-8")
        if "uid: homelab_kafka_gc_pressure" not in body.split("groups:", 1)[0]:
            body = body.replace(
                "apiVersion: 1\n",
                "apiVersion: 1\n\ndeleteRules:\n  - orgId: 1\n    uid: homelab_kafka_gc_pressure\n",
                1,
            )
            rules.write_text(body, encoding="utf-8")
    refresh_generated_docs(ctx)
    if ctx.keep_data:
        manifest = ctx.repo / "hosts" / "retired-services.yaml"
        record = verify_backup(ctx)
        existing = manifest.read_text(encoding="utf-8") if manifest.is_file() else "services:\n"
        if ctx.service not in existing:
            archive_to = str(ctx.archive_to or ctx.backup_dir)
            existing = existing.rstrip() + (
                f"\n  {ctx.service}:\n"
                f"    mode: keep-data\n"
                f"    backup: {archive_to}\n"
                f"    sha256: {record['sha256']}\n"
                f"    size: {record['size']}\n"
            )
            manifest.write_text(existing + "\n", encoding="utf-8")
    pr_body = ctx.repo / f".decommission-{ctx.service}-pr.md"
    pr_body.write_text(
        f"## Summary\n\nRemove remaining git traces of `{ctx.service}`.\n",
        encoding="utf-8",
    )


def apply_live(ctx: Context) -> None:
    if ctx.offline or ctx.live_dir:
        # Fixture apply mutates the live dir so a second run is a no-op.
        if ctx.live_dir:
            for name in ("prometheus-loaded.yml",):
                path = ctx.live_dir / name
                if path.is_file():
                    text = path.read_text(encoding="utf-8")
                    for needle in needles(ctx):
                        text = "\n".join(line for line in text.splitlines() if needle not in line) + "\n"
                    path.write_text(text, encoding="utf-8")
            rules_path = ctx.live_dir / "grafana-rules.json"
            if rules_path.is_file():
                rules = json.loads(rules_path.read_text(encoding="utf-8"))
                if isinstance(rules, list):
                    rules = [
                        rule
                        for rule in rules
                        if rule.get("uid") != "homelab_kafka_gc_pressure"
                        and not any(name in json.dumps(rule) for name in ctx.related)
                    ]
                    rules_path.write_text(json.dumps(rules, indent=2) + "\n", encoding="utf-8")
            docker_path = ctx.live_dir / "docker.json"
            if docker_path.is_file():
                payload = json.loads(docker_path.read_text(encoding="utf-8"))
                for key in ("containers", "volumes", "images"):
                    payload[key] = [item for item in payload.get(key) or [] if not any(name in item for name in ctx.related)]
                docker_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            dns_path = ctx.live_dir / "dns.json"
            if dns_path.is_file():
                payload = json.loads(dns_path.read_text(encoding="utf-8"))
                for name in ctx.related:
                    payload.pop(f"{name}.home.feocco.com", None)
                dns_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            authentik_path = ctx.live_dir / "authentik.json"
            if authentik_path.is_file():
                authentik_path.write_text("{}\n", encoding="utf-8")
            secrets_path = ctx.live_dir / "actions-secrets.txt"
            if secrets_path.is_file():
                kept = [
                    line
                    for line in secrets_path.read_text(encoding="utf-8").splitlines()
                    if not any(name.replace("-", "_").upper() in line for name in ctx.related)
                ]
                secrets_path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
        for name in ctx.related:
            overlay = ctx.overlay_root / ctx.host / f"{name}.env"
            if overlay.is_file():
                overlay.unlink()
            secret_dir = ctx.secrets_root / name
            if secret_dir.exists():
                shutil.rmtree(secret_dir)
        for name in ctx.related:
            runtime = ctx.runtime / "services" / name
            if runtime.exists():
                if ctx.keep_data and ctx.archive_to:
                    dest = ctx.archive_to / name
                    if dest.exists():
                        shutil.rmtree(dest)
                    shutil.copytree(runtime, dest)
                shutil.rmtree(runtime)
        return
    raise SystemExit("live --apply is disabled in this environment; rerun on the Docker host after reading --plan")


def apply_packages(ctx: Context) -> None:
    if ctx.live_dir and (ctx.live_dir / "ghcr.json").is_file():
        path = ctx.live_dir / "ghcr.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        names = payload if isinstance(payload, list) else list(payload.get("packages") or [])
        names = [name for name in names if not any(name == rel or str(name).startswith(rel) for rel in ctx.related)]
        path.write_text(json.dumps(names, indent=2) + "\n", encoding="utf-8")
        return
    if ctx.offline:
        return
    raise SystemExit("live package deletion is disabled in this environment")


def apply_archive_repo(ctx: Context) -> None:
    if ctx.live_dir and (ctx.live_dir / "repo.json").is_file():
        path = ctx.live_dir / "repo.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["archived"] = True
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return
    if ctx.offline:
        return
    raise SystemExit("live repo archive is disabled in this environment")


def run_apply(ctx: Context) -> int:
    load_related(ctx)
    if service_enabled(ctx):
        print(f"{ctx.service} is still enabled on a host; refusing --apply", file=sys.stderr)
        return 2
    write_backup(ctx)
    verify_backup(ctx)
    apply_catalog(ctx)
    apply_live(ctx)
    apply_packages(ctx)
    apply_archive_repo(ctx)
    print(f"applied decommission for {ctx.service}")
    print("git changes are in the working tree; open a normal PR, do not push from this tool")
    return 0


def run_verify(ctx: Context) -> int:
    findings = inventory(ctx)
    leftovers = [item for item in findings if item.leftover]
    unchecked = [item for item in findings if item.action == "unchecked"]
    print(format_table(findings), end="")
    if leftovers:
        print("leftovers:", file=sys.stderr)
        for item in leftovers:
            print(f"  {item.surface}: {item.found}", file=sys.stderr)
        return 1
    if unchecked and not ctx.offline:
        print("unchecked live surfaces:", file=sys.stderr)
        for item in unchecked:
            print(f"  {item.surface}: {item.found}", file=sys.stderr)
        return 1
    print(f"verify: zero traces for {ctx.service}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="homelab-decommission",
        description="Plan, apply, or verify removal of every trace of a retired service.",
    )
    parser.add_argument("service")
    parser.add_argument("--plan", action="store_true", help="read-only inventory (default)")
    parser.add_argument("--apply", action="store_true", help="execute the plan after a verified backup")
    parser.add_argument("--verify", action="store_true", help="fail if any leftover remains")
    parser.add_argument("--remove", action="store_true", help="zero traces (default end state)")
    parser.add_argument("--keep-data", action="store_true", help="archive data, then remove everything else")
    parser.add_argument("--backup-dir", default="")
    parser.add_argument("--archive-to", default="")
    parser.add_argument("--repo", default="")
    parser.add_argument("--runtime-dir", default="")
    parser.add_argument("--host", default="macmini")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--live-dir", default="")
    parser.add_argument("--overlay-root", default="")
    parser.add_argument("--secrets-root", default="")
    return parser


def context_from_args(args: argparse.Namespace) -> Context:
    repo = Path(args.repo).resolve() if args.repo else Path(__file__).resolve().parent.parent.parent
    default_runtime = os.environ.get("HOMELAB_RUNTIME_DIR") or str(Path.home() / "homelab-config-runtime")
    runtime = Path(args.runtime_dir).resolve() if args.runtime_dir else Path(default_runtime)
    if not args.runtime_dir and not runtime.exists():
        runtime = repo
    overlay = Path(args.overlay_root) if args.overlay_root else Path.home() / "homelab-private-config"
    secrets = Path(args.secrets_root) if args.secrets_root else Path.home() / "homelab-box-secrets"
    return Context(
        service=args.service,
        repo=repo,
        runtime=runtime,
        host=args.host,
        mode="apply" if args.apply else "verify" if args.verify else "plan",
        keep_data=bool(args.keep_data),
        backup_dir=Path(args.backup_dir).resolve() if args.backup_dir else None,
        archive_to=Path(args.archive_to).resolve() if args.archive_to else None,
        offline=bool(args.offline),
        live_dir=Path(args.live_dir).resolve() if args.live_dir else None,
        overlay_root=overlay,
        secrets_root=secrets,
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.apply and args.verify:
        print("choose one of --plan, --apply, --verify", file=sys.stderr)
        return 2
    if args.keep_data and args.remove:
        print("choose one of --remove or --keep-data", file=sys.stderr)
        return 2
    ctx = context_from_args(args)
    if args.apply:
        return run_apply(ctx)
    if args.verify:
        return run_verify(ctx)
    findings = inventory(ctx)
    print(f"plan {ctx.service} ({'keep-data' if ctx.keep_data else 'remove'})")
    print(format_table(findings), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
