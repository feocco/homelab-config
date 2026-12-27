#!/usr/bin/env python3
"""Plan, apply, and verify retirement of one homelab service."""
from __future__ import annotations

import argparse, json, os, re, shutil, subprocess, sys, time
import urllib.error, urllib.parse, urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import homelab_catalog as catalog  # noqa: E402

LEFTOVER = {"remove", "archive", "reload", "delete", "handoff", "manual"}
RETAINED_REPOS = {"feocco/homelab-changelog", "feocco/deploy-gate"}
RETAINED_PATHS = {"feocco/homelab-incident-worker:test/health-auth-config.test.ts"}
SKIP_DOCS = {"decommission.md", "verification-gaps.md"}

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
            names.update(c.name for c in root.iterdir() if c.is_dir() and (c.name == ctx.service or c.name.startswith(prefix)))
    ctx.related = sorted(names)
    return ctx.related

def needles(ctx: Context, display: bool = False) -> list[str]:
    out = []
    for name in ctx.related:
        out.extend([name, name.replace("-", "_"), f"{name}.home.feocco.com"] + ([name.replace("-", " ")] if display else []))
    return out

def hits_in(text: str, words: list[str]) -> list[str]:
    return [word for word in words if word.lower() in text.lower()]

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
    return sorted(p for p in root.glob(rel) if p.is_file()) if any(c in rel for c in "*?[") else ([root / rel] if (root / rel).is_file() else [])

def walk(root: Path) -> list[Path]:
    out = []
    if root.exists():
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [n for n in dirnames if n not in {".git", "__pycache__", "node_modules"}]
            out.extend(Path(dirpath) / n for n in filenames)
    return out

def live_json(ctx: Context, name: str) -> Any:
    path = (ctx.live_dir / name) if ctx.live_dir else None
    if not path or not path.is_file():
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

def grafana_match(uid: str, title: str, ctx: Context) -> bool:
    hay = f"{uid} {title}".lower().replace("_", "-")
    return (ctx.service == "streaming-sessions" and uid == "homelab_kafka_gc_pressure") or any(n.lower() in hay for n in ctx.related)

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
        return [f"{p.relative_to(root)}: {', '.join(n for n in catalog.parse_host_services(p) if n in related)}"
                for p in sorted((root / "hosts").glob("*/services.yaml")) if any(n in related for n in catalog.parse_host_services(p))]
    if helper == "compose":
        return [f"{c}: {', '.join(catalog.parse_compose(c)['containers'] or [name])}" for name in ctx.related
                for c in (root / "services" / name / "docker-compose.yml", root / "services" / name / "compose.yml", ctx.runtime / "services" / name / "docker-compose.yml") if c.is_file()]
    if helper == "prometheus":
        return [f"{path}: {', '.join(matched)}" for path in (root / "services/homelab-monitor/prometheus/prometheus.yml", ctx.runtime / "services/homelab-monitor/prometheus/prometheus.yml")
                if (matched := sorted(n for n in catalog.parse_prometheus_services(path) if n in related))]
    if helper == "sre":
        path = root / "services/homelab-sre-agent/config/services.yaml"
        matched = sorted(n for n in catalog.parse_sre(path) if n in related)
        hits = [f"{path}: {', '.join(matched)}"] if matched else []
        repo_file = ctx.repo / "services/homelab-sre-agent/config/services.yaml"
        if root == ctx.runtime and path.is_file() and repo_file.is_file() and path.resolve() != repo_file.resolve() and path.read_text() != repo_file.read_text():
            hits.append("runtime SRE catalog differs from git")
        return hits
    if helper == "caddy":
        hits = [f"{e['service']} {e['hostname']}" for e in catalog.route_entries(root) if e["service"] in related]
        hits += [f"retired-routes.yaml: {i.get('hostname', '')}" for i in catalog.caddy_retired_redirects(root) if any(n in i.get("hostname", "") for n in ctx.related)]
        generated = ctx.runtime / "services/caddy/Caddyfile"
        if generated.is_file() and (found := hits_in(generated.read_text(encoding="utf-8", errors="replace"), needles(ctx))):
            hits.append(f"runtime Caddyfile: {', '.join(found)}")
        return hits
    hits = [f"services/{n}/ops.yaml dashboard fields" for n in ctx.related if any(str(k).startswith("dashboard_") for k in catalog.service_manifests(root).get(n, {}))]
    hits += [str(path) for path in (root / "services/homepage/manual-links.yaml", root / "services/homepage/config/services.yaml", ctx.runtime / "services/homepage/config/services.yaml")
             if path.is_file() and hits_in(path.read_text(encoding="utf-8", errors="replace"), needles(ctx, True))]
    return hits

def find_yaml_key(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    root = ctx.runtime if row["spec"].get("root") == "runtime" else ctx.repo
    findings: list[Finding] = []
    for hit in yaml_hits(ctx, row["spec"]["helper"], root):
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
        if m := re.match(r"^\s+- uid:\s*(\S+)\s*$", line):
            if uid and grafana_match(uid, title, ctx):
                live.append(uid)
            uid, title = m.group(1), ""
        elif uid and (m := re.match(r"^\s+title:\s*(.+?)\s*$", line)):
            title = m.group(1)
    if uid and grafana_match(uid, title, ctx):
        live.append(uid)
    if live:
        add(findings, row["name"], "rules.yml still defines " + ", ".join(live), "remove")
        if missing := [i for i in live if i not in kept]:
            add(findings, row["name"], "deleteRules missing " + ", ".join(missing), "remove")
    return finish(findings, row)

def find_path(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    kind, findings = row["spec"].get("kind", ""), []
    if kind == "overlay":
        for name in ctx.related:
            path = ctx.overlay_root / ctx.host / f"{name}.env"
            if path.is_file():
                keys = [ln.split("=", 1)[0].strip() for ln in path.read_text().splitlines() if "=" in ln and not ln.strip().startswith("#")]
                add(findings, row["name"], f"{path.name} keys: {', '.join(keys) or '(empty file)'}", "remove")
        return finish(findings, row)
    if kind in {"box-secrets", "deploy-state", "image-history"}:
        paths = walk(ctx.secrets_root) if kind == "box-secrets" else (
            list((ctx.runtime / ".homelab-deploy-state").glob("*/image-history/*.json")) if kind == "image-history" else walk(ctx.runtime / ".homelab-deploy-state"))
        for path in paths:
            hit = any(n in str(path) for n in ctx.related) if kind == "box-secrets" else (
                any(path.stem == n or path.stem.startswith(n + "-") for n in ctx.related) if kind == "image-history"
                else "image-history" not in path.parts and any(path.name.startswith(n) for n in ctx.related))
            if hit:
                add(findings, row["name"], str(path), "remove")
        return finish(findings, row)
    if kind == "backup":
        data = ctx.runtime / "services/homelab-backup/data"
        if not data.is_dir():
            return unchecked(row, f"backup data dir missing: {data}")
        for path in data.iterdir():
            if related_child(path.name, ctx.related):
                add(findings, row["name"], str(path), "remove")
        state = data / "state.json"
        payload = {}
        if state.is_file():
            try:
                payload = json.loads(state.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                payload = {}
        if isinstance(payload, dict):
            for key in payload:
                if any(n in str(key) for n in ctx.related):
                    add(findings, row["name"], f"{state}: key {key}", "remove")
        return finish(findings, row)
    if kind == "dev":
        fixture = live_json(ctx, "dev-checkouts.json")
        if not ctx.home.is_dir() and not isinstance(fixture, list):
            return unchecked(row, f"host home missing: {ctx.home}")
        paths: list[Path] = []
        docs, projects = ctx.home / "Documents", ctx.home / ".cursor/projects"
        if docs.is_dir():
            paths.extend(c for c in docs.iterdir() if related_child(c.name, ctx.related))
        if projects.is_dir():
            paths.extend(c for c in projects.iterdir() if any(n in c.name for n in ctx.related))
        if isinstance(fixture, list):
            paths.extend(Path(str(i)) for i in fixture)
        action = "remove" if ctx.remove_dev_checkouts else "report"
        for path in dict.fromkeys(paths):
            add(findings, row["name"], str(path), action, leftover=ctx.remove_dev_checkouts)
        return finish(findings, row)
    root = ctx.runtime / "services" if kind == "runtime-dir" else ctx.repo / "services"
    if root.is_dir():
        for child in sorted(root.iterdir()):
            if any(child.name == n or child.name.startswith(n + "-") for n in ctx.related):
                action = "archive" if ctx.keep_data and kind == "runtime-dir" else row["action"]
                add(findings, row["name"], str(child.relative_to(ctx.repo) if kind == "service-dir" else child), action)
    return finish(findings, row)

def docker_payload(ctx: Context) -> dict[str, Any] | None:
    payload = live_json(ctx, "docker.json")
    if isinstance(payload, dict):
        return payload
    docker = shutil.which("docker")
    if ctx.offline or not docker:
        return None
    try:
        dangling = [i for i in subprocess.check_output([docker, "images", "-f", "dangling=true", "--format", "{{.ID}}"], text=True).splitlines()
                    if any(n in subprocess.check_output([docker, "image", "inspect", i], text=True) for n in ctx.related)]
        return {key: [ln for ln in subprocess.check_output(cmd, text=True).splitlines() if ln] for key, cmd in (
            ("containers", [docker, "ps", "-a", "--format", "{{.Names}}"]),
            ("volumes", [docker, "volume", "ls", "-q"]),
            ("images", [docker, "images", "--format", "{{.Repository}}:{{.Tag}}"]),
        )} | {"dangling": dangling}
    except subprocess.CalledProcessError:
        return None

def find_docker(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    payload = docker_payload(ctx)
    if payload is None:
        return unchecked(row, "docker not reachable")
    key, items = row["spec"]["key"], [str(i) for i in (payload.get(row["spec"]["key"]) or [])]
    findings: list[Finding] = []
    for item in items if key == "dangling" else [i for i in items if any(n in i for n in ctx.related)]:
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
                payload = {"blob": "".join(json.dumps(http_json(base + p, token)).lower() for p in ("/api/v3/core/applications/?page_size=100", "/api/v3/providers/oauth2/?page_size=100", "/api/v3/core/groups/?page_size=100"))}
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
                return unchecked(row, f"Authentik API not reachable ({exc.__class__.__name__})")
        if matched := [n for n in ctx.related if n.lower() in json.dumps(payload).lower()]:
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
                payload = http_json("https://cloudflare-dns.com/dns-query?" + urllib.parse.urlencode({"name": host, "type": "A"}), headers={"accept": "application/dns-json"})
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
        if found := hits_in(str(loaded), needles(ctx)):
            add(findings, row["name"], "loaded config still names " + ", ".join(found), "reload")
        disk = ctx.runtime / "services/homelab-monitor/prometheus/prometheus.yml"
        disk = disk if disk.is_file() else ctx.repo / "services/homelab-monitor/prometheus/prometheus.yml"
        norm = lambda text: "\n".join(ln.rstrip() for ln in str(text).replace("\r\n", "\n").splitlines() if ln.strip())
        if disk.is_file() and norm(loaded) != norm(disk.read_text(encoding="utf-8")):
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
        if hits := [str(r.get("uid") or r.get("title")) for r in rules if grafana_match(str(r.get("uid") or ""), str(r.get("title") or ""), ctx)]:
            add(findings, row["name"], "DB rules: " + ", ".join(hits), "delete")
        return finish(findings, row)
    payload = live_json(ctx, "ha.json")
    if payload is None:
        return finish(findings, row, "no Home Assistant fixture or live dump")
    if matched := [n for n in ctx.related if n.lower() in json.dumps(payload).lower()]:
        add(findings, row["name"], ", ".join(matched), "delete")
    return finish(findings, row)

def find_gh(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    kind, findings = row["spec"]["kind"], []
    if kind == "secrets":
        declared = ctx.repo / "service-secrets.yaml"
        if declared.is_file() and (found := hits_in(declared.read_text(encoding="utf-8"), ctx.related)):
            add(findings, row["name"], f"service-secrets.yaml: {', '.join(found)}", "remove")
        fixture, names_file, names = live_json(ctx, "actions-secrets.txt"), os.environ.get("HOMELAB_ACTIONS_SECRET_NAMES_FILE"), []
        if isinstance(fixture, str):
            names = [ln.strip() for ln in fixture.splitlines() if ln.strip()]
        elif names_file and Path(names_file).is_file():
            names = [ln.strip() for ln in Path(names_file).read_text().splitlines() if ln.strip()]
        elif not ctx.offline:
            try:
                names = [ln.strip() for ln in gh_out(["secret", "list", "-R", "feocco/homelab-config", "--json", "name", "-q", ".[].name"]).splitlines() if ln.strip()]
            except (subprocess.CalledProcessError, FileNotFoundError, RuntimeError):
                add(findings, row["name"], "gh secret list unavailable", "unchecked", leftover=False)
        token = ctx.service.replace("-", "_").upper()
        for name in names:
            if name.startswith(token + "__") or any(r.replace("-", "_").upper() in name for r in ctx.related):
                add(findings, row["name"], f"Actions secret name {name}", "remove")
        return finish(findings, row, "no matching secret names")
    if kind == "ghcr":
        payload, names = live_json(ctx, "ghcr.json"), []
        if isinstance(payload, list):
            names = [str(i) for i in payload]
        elif isinstance(payload, dict):
            names = [str(i) for i in payload.get("packages") or []]
        elif ctx.offline:
            return unchecked(row, "offline and no ghcr.json fixture")
        else:
            try:
                parsed = json.loads(gh_out(["api", "users/feocco/packages?package_type=container&per_page=100"]))
                names = [str(i.get("name") or "") for i in parsed] if isinstance(parsed, list) else []
            except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError, RuntimeError):
                add(findings, row["name"], "GHCR package list unavailable; delete needs a packages-scoped token or a manual step", "manual")
                return findings
        for name in names:
            if any(r == name or name.startswith(r) for r in ctx.related):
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
            if any(n.lower() in json.dumps(item).lower() for n in ctx.related):
                add(findings, row["name"], f"#{item.get('number')} {item.get('title')}", "none", leftover=True)
        return finish(findings, row)
    payload = live_json(ctx, "code-search.json")
    hits = [str(i) for i in payload] if isinstance(payload, list) else []
    if payload is None and ctx.offline:
        return finish(findings, row, "offline")
    if payload is None:
        try:
            parsed = json.loads(gh_out(["search", "code", ctx.service, "--owner", "feocco", "--limit", "20", "--json", "repository,path"], retries=6) or "[]")
        except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError, RuntimeError) as exc:
            return unchecked(row, f"gh search code unavailable ({exc.__class__.__name__})")
        hits = [f"{(i.get('repository') or {}).get('nameWithOwner')}:{i.get('path') or ''}" for i in parsed if not str((i.get("repository") or {}).get("nameWithOwner") or "").endswith("/homelab-config")]
    for hit in hits:
        repo = hit.split(":", 1)[0]
        kept = repo in RETAINED_REPOS or hit in RETAINED_PATHS
        add(findings, row["name"], f"{hit} (owned by {repo}{'; retained history' if kept else ''})", "keep" if kept else "handoff", leftover=not kept)
    return finish(findings, row)

FINDERS = {"grep": find_grep, "yaml-key": find_yaml_key, "path": find_path, "docker": find_docker, "http": find_http, "gh": find_gh}

def inventory(ctx: Context) -> list[Finding]:
    related_names(ctx)
    findings: list[Finding] = []
    for row in SURFACES:
        if row.get("needs") == "runtime" and not ctx.runtime.is_dir():
            detail = f"backup data dir missing: {ctx.runtime / 'services/homelab-backup/data'}" if row["name"] == "backup-copies" else f"runtime root missing: {ctx.runtime}"
            findings.extend(unchecked(row, detail))
        else:
            findings.extend(FINDERS[row["find"]](ctx, row))
    return findings

def format_table(findings: list[Finding]) -> str:
    rows = [("surface", "found", "action"), *((i.surface, i.found.replace("\n", " "), i.action) for i in findings)]
    widths = [max(len(r[i]) for r in rows) for i in range(3)]
    lines = []
    for idx, row in enumerate(rows):
        lines.append("  ".join(row[i].ljust(widths[i]) for i in range(3)))
        if idx == 0:
            lines.append("  ".join("-" * widths[i] for i in range(3)))
    return "\n".join(lines) + "\n"

from homelab_decommission_apply import (  # noqa: E402
    apply, edit_grafana_rules, edit_prometheus_yml, ensure_delete_rules, on_docker_host, run_apply,
)

def run_verify(ctx: Context) -> int:
    findings = inventory(ctx)
    leftovers = [i for i in findings if i.leftover]
    missing = [i for i in findings if i.action == "unchecked"]
    print(format_table(findings), end="")
    for label, rows in (("leftovers", leftovers), ("unchecked", missing)):
        if rows:
            print(f"{label}:", file=sys.stderr)
            for item in rows:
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
    if args.apply and args.verify or args.keep_data and args.remove:
        print("choose one mode", file=sys.stderr)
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
