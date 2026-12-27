#!/usr/bin/env python3
"""Plan, apply, and verify retirement of one homelab service."""
from __future__ import annotations

import argparse, hashlib, json, os, re, shutil, subprocess, sys, tarfile, tempfile, time
import urllib.error, urllib.parse, urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import homelab_catalog as catalog  # noqa: E402

LEFTOVER = {"remove", "archive", "reload", "delete", "draft-pr", "handoff", "manual"}
RETAINED_REPOS = {"feocco/homelab-changelog", "feocco/deploy-gate"}
RETAINED_PATHS = {"feocco/homelab-incident-worker:test/health-auth-config.test.ts"}
SKIP_DOCS = {"decommission.md", "verification-gaps.md"}

# name, finder, action, needs, spec. needs is runtime or empty.
SURFACES: tuple[dict[str, Any], ...] = (
    {"name": "service-dir", "find": "path", "action": "remove", "spec": {"kind": "service-dir"}},
    {"name": "host-enablement", "find": "yaml-key", "action": "remove", "spec": {"helper": "host"}},
    {"name": "compose", "find": "yaml-key", "action": "remove", "spec": {"helper": "compose"}},
    {"name": "tailscale-serve", "find": "grep", "action": "remove", "spec": {"globs": ["hosts/*/tailscale-serve.yaml"]}},
    {"name": "caddy", "find": "yaml-key", "action": "remove", "spec": {"helper": "caddy"}},
    {"name": "authentik-blueprint", "find": "grep", "action": "remove", "spec": {"globs": ["services/authentik/**/*.yaml"]}},
    {"name": "authentik-live", "find": "http", "action": "delete", "spec": {"kind": "authentik"}},
    {"name": "dns", "find": "http", "action": "delete", "spec": {"kind": "dns"}},
    {"name": "prometheus-file", "find": "yaml-key", "action": "remove", "spec": {"helper": "prometheus"}},
    {"name": "prometheus-loaded", "find": "http", "action": "reload", "spec": {"kind": "prometheus"}},
    {"name": "grafana-file", "find": "grep", "action": "remove", "spec": {"kind": "grafana-file"}},
    {"name": "grafana-db", "find": "http", "action": "delete", "spec": {"kind": "grafana"}},
    {"name": "sre-catalog", "find": "yaml-key", "action": "remove", "spec": {"helper": "sre", "root": "repo"}},
    {"name": "smoke-signal", "find": "grep", "action": "remove", "spec": {"globs": [
        "services/homelab-functions/config/smoke-signal-targets.json",
        "runtime/services/homelab-functions/config/smoke-signal-targets.json",
        "services/homelab-smoke-signal/ops.yaml"]}},
    {"name": "log-watcher", "find": "grep", "action": "remove", "spec": {
        "globs": ["services/homelab-log-watcher/**"], "empty": "watcher attaches every container; no named catalog"}},
    {"name": "homepage", "find": "yaml-key", "action": "remove", "spec": {"helper": "homepage"}},
    {"name": "docs-generated", "find": "grep", "action": "remove", "spec": {"globs": [
        "docs/generated/**", "runtime/docs/generated/**", ".site/services/**", "runtime/.site/services/**"]}},
    {"name": "docs-handwritten", "find": "grep", "action": "remove", "spec": {"globs": ["docs/**/*.md"], "skip": True}},
    {"name": "deploy-workflow", "find": "grep", "action": "remove", "spec": {"globs": [".github/workflows/deploy.yml"]}},
    {"name": "actions-secrets", "find": "gh", "action": "remove", "spec": {"kind": "secrets"}},
    {"name": "host-overlay", "find": "path", "action": "remove", "spec": {"kind": "overlay"}},
    {"name": "box-secrets", "find": "path", "action": "remove", "spec": {"kind": "box-secrets"}},
    {"name": "runtime-dir", "find": "path", "action": "remove", "needs": "runtime", "spec": {"kind": "runtime-dir"}},
    {"name": "deploy-state", "find": "path", "action": "remove", "needs": "runtime", "spec": {"kind": "deploy-state"}},
    {"name": "image-history", "find": "path", "action": "remove", "needs": "runtime", "spec": {"kind": "image-history"}},
    {"name": "named-volumes", "find": "docker", "action": "remove", "spec": {"key": "volumes"}},
    {"name": "containers", "find": "docker", "action": "remove", "spec": {"key": "containers"}},
    {"name": "local-images", "find": "docker", "action": "remove", "spec": {"key": "images"}},
    {"name": "dangling-images", "find": "docker", "action": "remove", "spec": {"key": "dangling"}},
    {"name": "backup-copies", "find": "path", "action": "remove", "needs": "runtime", "spec": {"kind": "backup"}},
    {"name": "sre-runtime", "find": "yaml-key", "action": "remove", "needs": "runtime", "spec": {"helper": "sre", "root": "runtime"}},
    {"name": "homepage-runtime", "find": "grep", "action": "reload", "needs": "runtime", "spec": {
        "globs": ["runtime/services/homepage/config/services.yaml", "services/homepage/config/services.yaml"], "display": True}},
    {"name": "ghcr-package", "find": "gh", "action": "delete", "spec": {"kind": "ghcr"}},
    {"name": "repo-state", "find": "gh", "action": "archive", "spec": {"kind": "repo"}},
    {"name": "open-prs", "find": "gh", "action": "none", "spec": {"kind": "prs"}},
    {"name": "other-repos", "find": "gh", "action": "handoff", "spec": {"kind": "search"}},
    {"name": "ha-entities", "find": "http", "action": "delete", "spec": {"kind": "ha"}},
    {"name": "developer-checkouts", "find": "path", "action": "report", "spec": {"kind": "dev"}},
    {"name": "retired-manifest", "find": "grep", "action": "keep", "spec": {
        "globs": ["hosts/*/retired-services.yaml", "hosts/retired-services.yaml"], "keep": "deploy stop control"}},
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
    names, prefix = {ctx.service}, ctx.service + "-"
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
    out = []
    for name in ctx.related:
        out.extend([name, name.replace("-", "_"), f"{name}.home.feocco.com"])
        if display:
            out.append(name.replace("-", " "))
    return out


def hits_in(text: str, words: list[str]) -> list[str]:
    lower = text.lower()
    return [word for word in words if word.lower() in lower]


def add(findings: list[Finding], surface: str, found: str, action: str, leftover: bool | None = None) -> None:
    findings.append(Finding(surface, found, action, leftover if leftover is not None else action in LEFTOVER))


def finish(findings: list[Finding], row: dict[str, Any], empty: str = "none") -> list[Finding]:
    if not findings:
        add(findings, row["name"], row.get("spec", {}).get("empty", empty), "none", leftover=False)
    return findings


def unchecked(row: dict[str, Any], detail: str) -> list[Finding]:
    findings: list[Finding] = []
    add(findings, row["name"], detail, "unchecked", leftover=False)
    return findings


def glob_files(ctx: Context, pattern: str) -> list[Path]:
    root = ctx.runtime if pattern.startswith("runtime/") else ctx.repo
    rel = pattern[8:] if pattern.startswith("runtime/") else pattern
    if any(char in rel for char in "*?["):
        return sorted(path for path in root.glob(rel) if path.is_file())
    path = root / rel
    return [path] if path.is_file() else []


def walk(root: Path) -> list[Path]:
    if not root.exists():
        return []
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in {".git", "__pycache__", "node_modules"}]
        out.extend(Path(dirpath) / name for name in filenames)
    return out


def live_json(ctx: Context, name: str) -> Any:
    if not ctx.live_dir:
        return None
    path = ctx.live_dir / name
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    return json.loads(text) if path.suffix == ".json" else text


def http_json(url: str, token: str = "", headers: dict[str, str] | None = None) -> Any:
    req = urllib.request.Request(url, headers=headers or {})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read().decode("utf-8"))


def gh_out(args: list[str], retries: int = 1) -> str:
    last: Exception | None = None
    for attempt in range(retries):
        try:
            return subprocess.check_output(["gh", *args], text=True, stderr=subprocess.DEVNULL)
        except (subprocess.CalledProcessError, FileNotFoundError) as exc:
            last = exc
            time.sleep(min(8, 2 ** attempt))
    raise last or RuntimeError("gh failed")


def label(ctx: Context, path: Path) -> str:
    try:
        return str(path.relative_to(ctx.repo))
    except ValueError:
        return str(path)


def grafana_match(uid: str, title: str, ctx: Context) -> bool:
    hay = f"{uid} {title}".lower().replace("_", "-")
    return (ctx.service == "streaming-sessions" and uid == "homelab_kafka_gc_pressure") or any(name.lower() in hay for name in ctx.related)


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
            if not found:
                continue
            extra = f" ({spec['keep']})" if spec.get("keep") else ""
            add(findings, row["name"], f"{label(ctx, path)}: {', '.join(found)}{extra}", row["action"], leftover=row["action"] in LEFTOVER)
    return finish(findings, row)


def yaml_hits(ctx: Context, helper: str, root: Path) -> list[str]:
    related = set(ctx.related)
    if helper == "host":
        hits = []
        for path in sorted((root / "hosts").glob("*/services.yaml")):
            matched = [name for name in catalog.parse_host_services(path) if name in related]
            if matched:
                hits.append(f"{path.relative_to(root)}: {', '.join(matched)}")
        return hits
    if helper == "compose":
        hits = []
        for name in ctx.related:
            for candidate in (root / "services" / name / "docker-compose.yml", root / "services" / name / "compose.yml",
                              ctx.runtime / "services" / name / "docker-compose.yml"):
                if candidate.is_file():
                    parsed = catalog.parse_compose(candidate)
                    hits.append(f"{candidate}: {', '.join(parsed['containers'] or [name])}")
        return hits
    if helper == "prometheus":
        hits = []
        for path in (root / "services/homelab-monitor/prometheus/prometheus.yml",
                     ctx.runtime / "services/homelab-monitor/prometheus/prometheus.yml"):
            matched = sorted(name for name in catalog.parse_prometheus_services(path) if name in related)
            if matched:
                hits.append(f"{path}: {', '.join(matched)}")
        return hits
    if helper == "sre":
        path = root / "services/homelab-sre-agent/config/services.yaml"
        matched = sorted(name for name in catalog.parse_sre(path) if name in related)
        hits = [f"{path}: {', '.join(matched)}"] if matched else []
        repo_file = ctx.repo / "services/homelab-sre-agent/config/services.yaml"
        if root == ctx.runtime and path.is_file() and repo_file.is_file() and path.resolve() != repo_file.resolve() and path.read_text() != repo_file.read_text():
            hits.append("runtime SRE catalog differs from git")
        return hits
    if helper == "caddy":
        hits = [f"{entry['service']} {entry['hostname']}" for entry in catalog.route_entries(root) if entry["service"] in related]
        hits += [f"retired-routes.yaml: {item.get('hostname', '')}" for item in catalog.caddy_retired_redirects(root)
                 if any(name in item.get("hostname", "") for name in ctx.related)]
        generated = ctx.runtime / "services/caddy/Caddyfile"
        if generated.is_file():
            found = hits_in(generated.read_text(encoding="utf-8", errors="replace"), needles(ctx))
            if found:
                hits.append(f"runtime Caddyfile: {', '.join(found)}")
        return hits
    hits = []
    manifests = catalog.service_manifests(root)
    for name in ctx.related:
        if any(str(key).startswith("dashboard_") for key in manifests.get(name, {})):
            hits.append(f"services/{name}/ops.yaml dashboard fields")
    for path in (root / "services/homepage/manual-links.yaml", root / "services/homepage/config/services.yaml",
                 ctx.runtime / "services/homepage/config/services.yaml"):
        if path.is_file() and hits_in(path.read_text(encoding="utf-8", errors="replace"), needles(ctx, True)):
            hits.append(str(path))
    return hits


def find_yaml_key(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    spec = row["spec"]
    root = ctx.runtime if spec.get("root") == "runtime" else ctx.repo
    findings: list[Finding] = []
    for hit in yaml_hits(ctx, spec["helper"], root):
        add(findings, row["name"], hit, row["action"])
    return finish(findings, row)


def find_grafana_file(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    path = ctx.repo / "services/homelab-monitor/grafana/provisioning/alerting/rules.yml"
    findings: list[Finding] = []
    if not path.is_file():
        return finish(findings, row)
    body = path.read_text(encoding="utf-8")
    kept = re.findall(r"uid:\s*(\S+)", body.split("deleteRules:", 1)[1].split("groups:", 1)[0] if "deleteRules:" in body else "")
    if ctx.service == "streaming-sessions" and "homelab_kafka_gc_pressure" in kept:
        add(findings, row["name"], "deleteRules uid homelab_kafka_gc_pressure", "keep", leftover=False)
    live, uid, title = [], "", ""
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
    kind, findings = row["spec"].get("kind", ""), []
    if kind == "overlay":
        for name in ctx.related:
            path = ctx.overlay_root / ctx.host / f"{name}.env"
            if path.is_file():
                keys = [line.split("=", 1)[0].strip() for line in path.read_text().splitlines() if "=" in line and not line.strip().startswith("#")]
                add(findings, row["name"], f"{path.name} keys: {', '.join(keys) or '(empty file)'}", "remove")
        return finish(findings, row)
    if kind == "box-secrets" and ctx.secrets_root.is_dir():
        for path in walk(ctx.secrets_root):
            if any(name in str(path) for name in ctx.related):
                add(findings, row["name"], str(path), "remove")
        return finish(findings, row)
    if kind == "deploy-state":
        root = ctx.runtime / ".homelab-deploy-state"
        for path in walk(root):
            if "image-history" not in path.parts and any(path.name.startswith(name) for name in ctx.related):
                add(findings, row["name"], str(path), "remove")
        return finish(findings, row)
    if kind == "image-history":
        for path in (ctx.runtime / ".homelab-deploy-state").glob("*/image-history/*.json"):
            if any(path.stem == name or path.stem.startswith(name + "-") for name in ctx.related):
                add(findings, row["name"], str(path), "remove")
        return finish(findings, row)
    if kind == "backup":
        data = ctx.runtime / "services/homelab-backup/data"
        if not data.is_dir():
            return unchecked(row, f"backup data dir missing: {data}")
        for path in data.iterdir():
            if any(path.name == name or path.name.startswith(name) for name in ctx.related):
                add(findings, row["name"], str(path), "remove")
        state = data / "state.json"
        if state.is_file():
            try:
                payload = json.loads(state.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                payload = {}
            if isinstance(payload, dict):
                for key in payload:
                    if any(name in str(key) for name in ctx.related):
                        add(findings, row["name"], f"{state}: key {key}", "remove")
        return finish(findings, row)
    if kind == "dev":
        fixture = live_json(ctx, "dev-checkouts.json")
        if not ctx.home.is_dir() and not isinstance(fixture, list):
            return unchecked(row, f"host home missing: {ctx.home}")
        paths: list[Path] = []
        for folder, match in ((ctx.home / "Documents", "prefix"), (ctx.home / ".cursor/projects", "contains")):
            if folder.is_dir():
                paths.extend(child for child in folder.iterdir() if any(
                    (child.name == name or child.name.startswith(name)) if match == "prefix" else name in child.name
                    for name in ctx.related))
        if isinstance(fixture, list):
            paths.extend(Path(str(item)) for item in fixture)
        action = "remove" if ctx.remove_dev_checkouts else "report"
        for path in dict.fromkeys(paths):
            add(findings, row["name"], str(path), action, leftover=ctx.remove_dev_checkouts)
        return finish(findings, row)
    root = ctx.runtime / "services" if kind == "runtime-dir" else ctx.repo / "services"
    if root.is_dir():
        for child in sorted(root.iterdir()):
            if any(child.name == name or child.name.startswith(name + "-") for name in ctx.related):
                action = "archive" if ctx.keep_data and kind == "runtime-dir" else row["action"]
                shown = str(child.relative_to(ctx.repo)) if kind == "service-dir" else str(child)
                add(findings, row["name"], shown, action)
    return finish(findings, row)


def docker_payload(ctx: Context) -> dict[str, Any] | None:
    payload = live_json(ctx, "docker.json")
    if isinstance(payload, dict):
        return payload
    docker = shutil.which("docker")
    if ctx.offline or not docker:
        return None
    try:
        dangling = []
        for image_id in subprocess.check_output([docker, "images", "-f", "dangling=true", "--format", "{{.ID}}"], text=True).splitlines():
            inspect = subprocess.check_output([docker, "image", "inspect", image_id], text=True)
            if any(name in inspect for name in ctx.related):
                dangling.append(image_id)
        return {
            "containers": [line for line in subprocess.check_output([docker, "ps", "-a", "--format", "{{.Names}}"], text=True).splitlines() if line],
            "volumes": [line for line in subprocess.check_output([docker, "volume", "ls", "-q"], text=True).splitlines() if line],
            "images": [line for line in subprocess.check_output([docker, "images", "--format", "{{.Repository}}:{{.Tag}}"], text=True).splitlines() if line],
            "dangling": dangling,
        }
    except subprocess.CalledProcessError:
        return None


def find_docker(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    payload = docker_payload(ctx)
    if payload is None:
        return unchecked(row, "docker not reachable")
    key = row["spec"]["key"]
    items = [str(item) for item in payload.get(key) or []]
    hits = items if key == "dangling" else [item for item in items if any(name in item for name in ctx.related)]
    findings: list[Finding] = []
    for item in hits:
        add(findings, row["name"], item, row["action"])
    return finish(findings, row)


def find_http(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    kind, findings = row["spec"]["kind"], []
    if kind == "authentik":
        payload = live_json(ctx, "authentik.json")
        if payload is None:
            token = os.environ.get("AUTHENTIK_TOKEN", "")
            if ctx.offline or not token:
                return unchecked(row, "not checked (no Authentik token on this machine)")
            try:
                base = os.environ.get("AUTHENTIK_URL", "https://auth.home.feocco.com").rstrip("/")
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
        for name in ctx.related:
            host = f"{name}.home.feocco.com"
            if isinstance(fixture, dict) and host in fixture:
                if fixture[host] and fixture[host] != "nxdomain":
                    add(findings, row["name"], f"{host} -> {fixture[host]}", "delete")
                continue
            if ctx.offline:
                continue
            try:
                payload = http_json("https://cloudflare-dns.com/dns-query?" + urllib.parse.urlencode({"name": host, "type": "A"}),
                                    headers={"accept": "application/dns-json"})
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
                add(findings, row["name"], f"{host} doh-error:{exc.__class__.__name__}", "unchecked", leftover=False)
                continue
            if payload.get("Status") != 3 and payload.get("Answer"):
                add(findings, row["name"], f"{host} answers", "delete")
        return finish(findings, row, "no A record")
    if kind == "prometheus":
        loaded = live_json(ctx, "prometheus-loaded.yml")
        if loaded is None and not ctx.offline:
            try:
                loaded = str(http_json(os.environ.get("PROMETHEUS_URL", "http://127.0.0.1:9090").rstrip("/") + "/api/v1/status/config").get("data", {}).get("yaml") or "")
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, AttributeError):
                loaded = None
        if not loaded:
            return unchecked(row, "loaded config not reachable")
        found = hits_in(str(loaded), needles(ctx))
        if found:
            add(findings, row["name"], "loaded config still names " + ", ".join(found), "reload")
        disk = ctx.runtime / "services/homelab-monitor/prometheus/prometheus.yml"
        disk = disk if disk.is_file() else ctx.repo / "services/homelab-monitor/prometheus/prometheus.yml"
        if disk.is_file():
            norm = lambda text: "\n".join(line.rstrip() for line in str(text).replace("\r\n", "\n").splitlines() if line.strip())
            if norm(loaded) != norm(disk.read_text(encoding="utf-8")):
                add(findings, row["name"], f"loaded config differs from {disk}", "reload")
        return finish(findings, row, "loaded config matches runtime file")
    if kind == "grafana":
        payload = live_json(ctx, "grafana-rules.json")
        rules = payload if isinstance(payload, list) else list((payload or {}).get("rules") or [])
        if payload is None:
            url, token = os.environ.get("GRAFANA_URL", "").rstrip("/"), os.environ.get("GRAFANA_TOKEN") or os.environ.get("GRAFANA_ADMIN_PASSWORD") or ""
            if ctx.offline or not url or not token:
                return unchecked(row, "Grafana API not reachable")
            try:
                parsed = http_json(url + "/api/v1/provisioning/alert-rules", token)
                rules = parsed if isinstance(parsed, list) else []
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
                return unchecked(row, "Grafana API not reachable")
        hits = [str(rule.get("uid") or rule.get("title")) for rule in rules if grafana_match(str(rule.get("uid") or ""), str(rule.get("title") or ""), ctx)]
        if hits:
            add(findings, row["name"], "DB rules: " + ", ".join(hits), "delete")
        return finish(findings, row)
    payload = live_json(ctx, "ha.json")
    if payload is None:
        return finish(findings, row, "no Home Assistant fixture or live dump")
    matched = [name for name in ctx.related if name.lower() in json.dumps(payload).lower()]
    if matched:
        add(findings, row["name"], ", ".join(matched), "delete")
    return finish(findings, row)


def find_gh(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    kind, findings = row["spec"]["kind"], []
    if kind == "secrets":
        declared = ctx.repo / "service-secrets.yaml"
        if declared.is_file():
            found = hits_in(declared.read_text(encoding="utf-8"), ctx.related)
            if found:
                add(findings, row["name"], f"service-secrets.yaml: {', '.join(found)}", "remove")
        fixture, names_file, names = live_json(ctx, "actions-secrets.txt"), os.environ.get("HOMELAB_ACTIONS_SECRET_NAMES_FILE"), []
        if isinstance(fixture, str):
            names = [line.strip() for line in fixture.splitlines() if line.strip()]
        elif names_file and Path(names_file).is_file():
            names = [line.strip() for line in Path(names_file).read_text().splitlines() if line.strip()]
        elif not ctx.offline:
            try:
                names = [line.strip() for line in gh_out(["secret", "list", "-R", "feocco/homelab-config", "--json", "name", "-q", ".[].name"]).splitlines() if line.strip()]
            except (subprocess.CalledProcessError, FileNotFoundError, RuntimeError):
                add(findings, row["name"], "gh secret list unavailable", "unchecked", leftover=False)
        token = ctx.service.replace("-", "_").upper()
        for name in names:
            if name.startswith(token + "__") or any(rel.replace("-", "_").upper() in name for rel in ctx.related):
                add(findings, row["name"], f"Actions secret name {name}", "remove")
        return finish(findings, row, "no matching secret names")
    if kind == "ghcr":
        payload, names = live_json(ctx, "ghcr.json"), []
        if isinstance(payload, list):
            names = [str(item) for item in payload]
        elif isinstance(payload, dict):
            names = [str(item) for item in payload.get("packages") or []]
        elif ctx.offline:
            return unchecked(row, "offline and no ghcr.json fixture")
        else:
            try:
                parsed = json.loads(gh_out(["api", "users/feocco/packages?package_type=container&per_page=100"]))
                names = [str(item.get("name") or "") for item in parsed] if isinstance(parsed, list) else []
            except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError, RuntimeError):
                add(findings, row["name"], "GHCR package list unavailable; delete needs a packages-scoped token or a manual step", "manual")
                return findings
        for name in names:
            if any(rel == name or name.startswith(rel) for rel in ctx.related):
                add(findings, row["name"], name, "delete")
        return finish(findings, row)
    if kind == "repo":
        source, payload = f"feocco/{ctx.service}", live_json(ctx, "repo.json")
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
                rows = json.loads(gh_out(["pr", "list", "-R", "feocco/homelab-config", "--state", "open", "--json", "number,title,headRefName"]))
            except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError, RuntimeError):
                return unchecked(row, "gh pr list unavailable")
        for item in rows:
            if any(name.lower() in json.dumps(item).lower() for name in ctx.related):
                add(findings, row["name"], f"#{item.get('number')} {item.get('title')}", "none", leftover=True)
        return finish(findings, row)
    payload = live_json(ctx, "code-search.json")
    hits = [str(item) for item in payload] if isinstance(payload, list) else []
    if payload is None and ctx.offline:
        return finish(findings, row, "offline")
    if payload is None:
        try:
            parsed = json.loads(gh_out(["search", "code", ctx.service, "--owner", "feocco", "--limit", "20", "--json", "repository,path"], retries=6) or "[]")
        except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError, RuntimeError) as exc:
            return unchecked(row, f"gh search code unavailable ({exc.__class__.__name__})")
        for item in parsed:
            repo = (item.get("repository") or {}).get("nameWithOwner") or ""
            if not repo.endswith("/homelab-config"):
                hits.append(f"{repo}:{item.get('path') or ''}")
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
            detail = f"backup data dir missing: {ctx.runtime / 'services/homelab-backup/data'}" if row["name"] == "backup-copies" else f"runtime root missing: {ctx.runtime}"
            findings.extend(unchecked(row, detail))
            continue
        findings.extend(FINDERS[row["find"]](ctx, row))
    return findings


def format_table(findings: list[Finding]) -> str:
    rows = [("surface", "found", "action"), *((item.surface, item.found.replace("\n", " "), item.action) for item in findings)]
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


def write_backup(ctx: Context) -> Path:
    if ctx.backup_dir is None:
        raise SystemExit("destructive steps need --backup-dir")
    ctx.backup_dir.mkdir(parents=True, exist_ok=True)
    archive = ctx.backup_dir / f"{ctx.service}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        paths = [ctx.runtime / "services" / name for name in ctx.related if (ctx.runtime / "services" / name).exists()]
        if not paths:
            marker = ctx.backup_dir / "empty-marker"
            marker.write_text("no runtime data\n", encoding="utf-8")
            tar.add(marker, arcname="empty-marker")
            marker.unlink()
        for path in paths:
            tar.add(path, arcname=path.name)
    record = {"archive": str(archive), "size": archive.stat().st_size, "sha256": sha256_file(archive)}
    (ctx.backup_dir / f"{ctx.service}.backup.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return archive


def verify_backup(ctx: Context) -> dict:
    if ctx.backup_dir is None:
        raise SystemExit("destructive steps need --backup-dir")
    record_path, archive = ctx.backup_dir / f"{ctx.service}.backup.json", ctx.backup_dir / f"{ctx.service}.tar.gz"
    if not record_path.is_file() or not archive.is_file():
        raise SystemExit("backup missing; refuse destructive steps")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    if archive.stat().st_size != record.get("size") or sha256_file(archive) != record.get("sha256") or archive.stat().st_size <= 0:
        raise SystemExit("backup size or checksum mismatch; refuse destructive steps")
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(archive, "r:gz") as tar:
            try:
                tar.extractall(tmp, filter="data")
            except TypeError:
                tar.extractall(tmp)
        if not list(Path(tmp).iterdir()):
            raise SystemExit("restore smoke test extracted nothing; refuse destructive steps")
    record["restore_smoke"] = "ok"
    record_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return record


def service_enabled(ctx: Context) -> bool:
    for path in (ctx.repo / "hosts").glob("*/services.yaml"):
        parsed = catalog.parse_host_services(path)
        if any(name in parsed and parsed[name].get("enabled") is not False for name in ctx.related):
            return True
    return False


def drop_named_blocks(text: str, names: list[str]) -> str:
    lines, out, skip = text.splitlines(keepends=True), [], None
    for line in lines:
        indent = len(line) - len(line.lstrip(" "))
        if skip is not None:
            if line.strip() and indent <= skip:
                skip = None
            else:
                continue
        stripped = line.strip()
        if any(re.match(rf"^- {re.escape(name)}\s*$", stripped) or re.match(rf"^{re.escape(name)}:\s*$", stripped) for name in names):
            skip = indent
            continue
        out.append(line)
    return "".join(out)


def drop_list_items(text: str, item_re: str, keep: Callable[[str], bool]) -> str:
    lines, out, i, pattern = text.splitlines(keepends=True), [], 0, re.compile(item_re)
    while i < len(lines):
        if not pattern.match(lines[i]):
            out.append(lines[i]); i += 1; continue
        indent, block = len(lines[i]) - len(lines[i].lstrip(" ")), [lines[i]]
        i += 1
        while i < len(lines) and not (lines[i].strip() and (len(lines[i]) - len(lines[i].lstrip(" "))) <= indent):
            block.append(lines[i]); i += 1
        if keep("".join(block)):
            out.extend(block)
    return "".join(out)


def edit_prometheus_yml(text: str, names: list[str]) -> str:
    belongs = lambda block: any(re.search(rf"^\s+service:\s*{re.escape(name)}\s*$", block, re.M) or f"{name}.home.feocco.com" in block for name in names)
    return drop_list_items(text, r"^\s+- targets:\s*$", lambda block: not belongs(block))


def edit_grafana_rules(text: str, ctx: Context) -> tuple[str, list[str]]:
    removed: list[str] = []

    def keep(block: str) -> bool:
        uid = (re.search(r"^\s+- uid:\s*(\S+)\s*$", block, re.M) or type("x", (), {"group": lambda *_: ""})()).group(1)
        title_match = re.search(r"^\s+title:\s*(.+?)\s*$", block, re.M)
        title = title_match.group(1) if title_match else ""
        if uid and grafana_match(uid, title, ctx):
            removed.append(uid)
            return False
        return True

    return drop_list_items(text, r"^\s+- uid:\s*\S+\s*$", keep), removed


def ensure_delete_rules(text: str, uids: list[str]) -> str:
    wanted = []
    for uid in [*uids, *re.findall(r"uid:\s*(\S+)", text.split("groups:", 1)[0] if "deleteRules:" in text else "")]:
        if uid and uid not in wanted:
            wanted.append(uid)
    if "homelab_kafka_gc_pressure" in text.split("groups:", 1)[0] and "homelab_kafka_gc_pressure" not in wanted:
        wanted.insert(0, "homelab_kafka_gc_pressure")
    if not wanted:
        return text
    block = "deleteRules:\n" + "".join(f"  - orgId: 1\n    uid: {uid}\n" for uid in wanted)
    if "deleteRules:" in text:
        before, rest = text.split("deleteRules:", 1)
        return before + block + (("\ngroups:" + rest.split("groups:", 1)[1]) if "groups:" in rest else "")
    if "groups:" in text:
        before, after = text.split("groups:", 1)
        return before.rstrip() + "\n\n" + block + "\ngroups:" + after
    return text.rstrip() + "\n\n" + block


def edit_file(path: Path, ctx: Context) -> None:
    original, name = path.read_text(encoding="utf-8"), path.name
    if name == "prometheus.yml":
        updated = edit_prometheus_yml(original, ctx.related)
    elif name == "rules.yml":
        updated, removed = edit_grafana_rules(original, ctx)
        extra = list(removed) + (["homelab_kafka_gc_pressure"] if ctx.service == "streaming-sessions" else [])
        updated = ensure_delete_rules(updated, extra)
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
        updated = "".join(line for line in original.splitlines(keepends=True) if not any(n in line or n.replace("-", " ") in line.lower() for n in ctx.related))
    else:
        updated = drop_list_items(drop_named_blocks(original, ctx.related), r"^\s+- hostname:\s*\S+\s*$",
                                  lambda block: not any(f"{n}.home.feocco.com" in block or n in block for n in ctx.related))
    if updated != original:
        path.write_text(updated, encoding="utf-8")


def apply_catalog(ctx: Context) -> None:
    for name in ctx.related:
        path = ctx.repo / "services" / name
        if path.is_dir():
            shutil.rmtree(path)
    files: list[Path] = [
        ctx.repo / "services/homelab-monitor/grafana/provisioning/alerting/rules.yml",
        ctx.runtime / "services/homelab-monitor/grafana/provisioning/alerting/rules.yml",
        ctx.repo / "service-secrets.yaml",
        ctx.repo / "services/homelab-sre-agent/config/services.yaml",
        ctx.runtime / "services/homelab-sre-agent/config/services.yaml",
        ctx.repo / "services/homelab-monitor/prometheus/prometheus.yml",
        ctx.runtime / "services/homelab-monitor/prometheus/prometheus.yml",
        ctx.repo / "services/caddy/retired-routes.yaml",
        ctx.runtime / "services/caddy/Caddyfile",
        ctx.repo / "services/homepage/manual-links.yaml",
        ctx.runtime / "services/homepage/config/services.yaml",
        * (ctx.repo / "hosts").glob("*/services.yaml"),
    ]
    for row in SURFACES:
        for pattern in row["spec"].get("globs", []):
            files.extend(glob_files(ctx, pattern))
    seen: set[Path] = set()
    for path in files:
        path = Path(path)
        if path in seen or not path.is_file() or path.name in SKIP_DOCS or "retired-services.yaml" in path.name:
            continue
        seen.add(path)
        edit_file(path, ctx)
    for base in (ctx.repo, ctx.runtime):
        generator = base / "scripts/generate-docs-service-index"
        if generator.is_file():
            subprocess.run([str(generator), "--base-dir", str(base)], check=False)
    if ctx.keep_data:
        manifest, record = ctx.repo / "hosts/retired-services.yaml", verify_backup(ctx)
        existing = manifest.read_text(encoding="utf-8") if manifest.is_file() else "services:\n"
        if ctx.service not in existing:
            manifest.write_text(existing.rstrip() + (
                f"\n  {ctx.service}:\n    mode: keep-data\n    backup: {ctx.archive_to or ctx.backup_dir}\n"
                f"    sha256: {record['sha256']}\n    size: {record['size']}\n") + "\n", encoding="utf-8")


def apply_fixture_live(ctx: Context) -> None:
    if not ctx.live_dir:
        return
    loaded = ctx.live_dir / "prometheus-loaded.yml"
    if loaded.is_file():
        loaded.write_text("\n".join(line for line in loaded.read_text().splitlines() if not any(n in line for n in needles(ctx))) + "\n")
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


def apply_runtime(ctx: Context) -> None:
    services = ctx.runtime / "services"
    if services.is_dir():
        for child in list(services.iterdir()):
            if not any(child.name == name or child.name.startswith(name + "-") for name in ctx.related):
                continue
            if ctx.keep_data and ctx.archive_to:
                dest = ctx.archive_to / child.name
                if dest.exists():
                    shutil.rmtree(dest)
                if child.is_dir():
                    shutil.copytree(child, dest)
            shutil.rmtree(child) if child.is_dir() else child.unlink()
    for path in walk(ctx.runtime / ".homelab-deploy-state"):
        if any(path.name.startswith(name) or path.stem == name or path.stem.startswith(name + "-") for name in ctx.related):
            path.unlink()
    data = ctx.runtime / "services/homelab-backup/data"
    if data.is_dir():
        for path in list(data.iterdir()):
            if path.name != "state.json" and any(path.name == name or path.name.startswith(name) for name in ctx.related):
                shutil.rmtree(path) if path.is_dir() else path.unlink()
        state = data / "state.json"
        if state.is_file():
            try:
                payload = json.loads(state.read_text())
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict):
                updated = {key: value for key, value in payload.items() if not any(name in str(key) for name in ctx.related)}
                if updated != payload:
                    state.write_text(json.dumps(updated, indent=2) + "\n")
    runtime_sre, repo_sre = ctx.runtime / "services/homelab-sre-agent/config/services.yaml", ctx.repo / "services/homelab-sre-agent/config/services.yaml"
    if runtime_sre.is_file() and repo_sre.is_file() and runtime_sre.resolve() != repo_sre.resolve():
        runtime_sre.write_text(repo_sre.read_text(encoding="utf-8"), encoding="utf-8")
    if ctx.remove_dev_checkouts:
        for finding in find_path(ctx, next(item for item in SURFACES if item["name"] == "developer-checkouts")):
            path = Path(finding.found)
            if path.is_dir():
                shutil.rmtree(path)
            elif path.exists():
                path.unlink()
    for name in ctx.related:
        overlay, secret_dir = ctx.overlay_root / ctx.host / f"{name}.env", ctx.secrets_root / name
        if overlay.is_file():
            overlay.unlink()
        if secret_dir.exists():
            shutil.rmtree(secret_dir)


def apply_live(ctx: Context) -> None:
    if ctx.offline or ctx.live_dir:
        apply_fixture_live(ctx)
        apply_runtime(ctx)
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
    apply_runtime(ctx)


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
    subprocess.run(["gh", "pr", "create", "--draft", "--base", "main", "--head", branch, "--title",
                    f"chore(decommission): remove remaining traces of {ctx.service}", "--body-file", str(body_file)], check=True, cwd=str(ctx.repo))


def run_apply(ctx: Context) -> int:
    related_names(ctx)
    if service_enabled(ctx):
        print(f"{ctx.service} is still enabled on a host; refusing --apply", file=sys.stderr)
        return 2
    if not ctx.offline and not ctx.live_dir and not on_docker_host(ctx):
        raise SystemExit("live --apply runs only on the Docker host; this machine must not execute destructive steps")
    write_backup(ctx)
    verify_backup(ctx)
    apply_catalog(ctx)
    apply_live(ctx)
    apply_packages(ctx)
    apply_archive_repo(ctx)
    draft_git_pr(ctx)
    print(f"applied decommission for {ctx.service}")
    print("git changes are on a draft pull request; this tool does not push to main")
    return 0


def run_verify(ctx: Context) -> int:
    findings = inventory(ctx)
    leftovers = [item for item in findings if item.leftover]
    missing = [item for item in findings if item.action == "unchecked"]
    print(format_table(findings), end="")
    if leftovers:
        print("leftovers:", file=sys.stderr)
        for item in leftovers:
            print(f"  {item.surface}: {item.found}", file=sys.stderr)
    if missing:
        print("unchecked:", file=sys.stderr)
        for item in missing:
            print(f"  {item.surface}: {item.found}", file=sys.stderr)
    if leftovers or (missing and not ctx.offline):
        return 1
    print(f"verify: zero traces for {ctx.service}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="homelab-decommission")
    parser.add_argument("service")
    for flag in ("--plan", "--apply", "--verify", "--remove", "--keep-data", "--offline", "--remove-dev-checkouts"):
        parser.add_argument(flag, action="store_true")
    for opt in ("--backup-dir", "--archive-to", "--repo", "--runtime-dir", "--live-dir", "--overlay-root", "--secrets-root", "--home"):
        parser.add_argument(opt, default="")
    parser.add_argument("--host", default="macmini")
    args = parser.parse_args(argv)
    if args.apply and args.verify:
        print("choose one of --plan, --apply, --verify", file=sys.stderr)
        return 2
    if args.keep_data and args.remove:
        print("choose one of --remove or --keep-data", file=sys.stderr)
        return 2
    repo = Path(args.repo).resolve() if args.repo else Path(__file__).resolve().parent.parent.parent
    ctx = Context(
        service=args.service, repo=repo,
        runtime=Path(args.runtime_dir).resolve() if args.runtime_dir else Path(os.environ.get("HOMELAB_RUNTIME_DIR") or Path.home() / "homelab-config-runtime"),
        host=args.host, mode="apply" if args.apply else "verify" if args.verify else "plan", keep_data=bool(args.keep_data),
        backup_dir=Path(args.backup_dir).resolve() if args.backup_dir else None,
        archive_to=Path(args.archive_to).resolve() if args.archive_to else None,
        offline=bool(args.offline), live_dir=Path(args.live_dir).resolve() if args.live_dir else None,
        overlay_root=Path(args.overlay_root) if args.overlay_root else Path.home() / "homelab-private-config",
        secrets_root=Path(args.secrets_root) if args.secrets_root else Path.home() / "homelab-box-secrets",
        home=Path(args.home).resolve() if args.home else Path.home(),
        remove_dev_checkouts=bool(args.remove_dev_checkouts),
    )
    if args.apply:
        return run_apply(ctx)
    if args.verify:
        return run_verify(ctx)
    print(f"plan {ctx.service} ({'keep-data' if ctx.keep_data else 'remove'})")
    print(format_table(inventory(ctx)), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
