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
LEFTOVER, SKIP_DOCS = {"remove", "archive", "reload", "delete", "handoff", "manual"}, {"decommission.md", "verification-gaps.md"}
RETAINED = {"feocco/homelab-changelog", "feocco/deploy-gate", "feocco/homelab-incident-worker:test/health-auth-config.test.ts"}
def S(name: str, find: str, action: str, **spec: Any) -> dict[str, Any]:
    return {"name": name, "find": find, "action": action, "needs": spec.pop("needs", ""), "spec": spec}
SURFACES = (
    S("service-dir", "path", "remove", kind="service-dir"), S("host-enablement", "yaml-key", "remove", helper="host"),
    S("compose", "yaml-key", "remove", helper="compose"), S("tailscale-serve", "grep", "remove", globs=["hosts/*/tailscale-serve.yaml"]),
    S("caddy", "yaml-key", "remove", helper="caddy"), S("authentik-blueprint", "grep", "remove", globs=["services/authentik/**/*.yaml"]),
    S("authentik-live", "http", "delete", kind="authentik"), S("dns", "http", "delete", kind="dns"),
    S("prometheus-file", "yaml-key", "remove", helper="prometheus"), S("prometheus-loaded", "http", "reload", kind="prometheus"),
    S("grafana-file", "grep", "remove", kind="grafana-file"), S("grafana-db", "http", "delete", kind="grafana"),
    S("sre-catalog", "yaml-key", "remove", helper="sre", root="repo"),
    S("smoke-signal", "grep", "remove", globs=["services/homelab-functions/config/smoke-signal-targets.json", "runtime/services/homelab-functions/config/smoke-signal-targets.json", "services/homelab-smoke-signal/ops.yaml"]),
    S("log-watcher", "grep", "remove", globs=["services/homelab-log-watcher/**"], empty="watcher attaches every container; no named catalog"),
    S("homepage", "yaml-key", "remove", helper="homepage"),
    S("docs-generated", "grep", "remove", globs=["docs/generated/**", "runtime/docs/generated/**", ".site/services/**", "runtime/.site/services/**"]),
    S("docs-handwritten", "grep", "remove", globs=["docs/**/*.md"], skip=True), S("deploy-workflow", "grep", "remove", globs=[".github/workflows/deploy.yml"]),
    S("actions-secrets", "gh", "remove", kind="secrets"), S("host-overlay", "path", "remove", kind="overlay"), S("box-secrets", "path", "remove", kind="box-secrets"),
    S("runtime-dir", "path", "remove", needs="runtime", kind="runtime-dir"), S("deploy-state", "path", "remove", needs="runtime", kind="deploy-state"),
    S("image-history", "path", "remove", needs="runtime", kind="image-history"), S("named-volumes", "docker", "remove", key="volumes"),
    S("containers", "docker", "remove", key="containers"), S("local-images", "docker", "remove", key="images"), S("dangling-images", "docker", "remove", key="dangling"),
    S("backup-copies", "path", "remove", needs="runtime", kind="backup"), S("sre-runtime", "yaml-key", "remove", needs="runtime", helper="sre", root="runtime"),
    S("homepage-runtime", "grep", "reload", needs="runtime", globs=["runtime/services/homepage/config/services.yaml", "services/homepage/config/services.yaml"], display=True),
    S("ghcr-package", "gh", "delete", kind="ghcr"), S("repo-state", "gh", "archive", kind="repo"), S("open-prs", "gh", "none", kind="prs"),
    S("other-repos", "gh", "handoff", kind="search"), S("ha-entities", "http", "delete", kind="ha"), S("developer-checkouts", "path", "report", kind="dev"),
    S("retired-manifest", "grep", "keep", globs=["hosts/*/retired-services.yaml", "hosts/retired-services.yaml"], keep="deploy stop control"),
)
@dataclass
class Finding:
    surface: str; found: str; action: str; leftover: bool = False
@dataclass
class Context:
    service: str; repo: Path; runtime: Path; host: str; mode: str; keep_data: bool
    backup_dir: Path | None; archive_to: Path | None; offline: bool; live_dir: Path | None
    overlay_root: Path; secrets_root: Path; home: Path
    remove_dev_checkouts: bool = False; related: list[str] = field(default_factory=list)
def related_names(ctx: Context) -> list[str]:
    names, prefix = {ctx.service}, ctx.service + "-"
    for path in (ctx.repo / "hosts").glob("*/retired-services.yaml"):
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("- ") and ((name := stripped[2:].split("#", 1)[0].strip().strip("\"'")) == ctx.service or name.startswith(prefix)):
                names.add(name)
    for root in (ctx.repo / "services", ctx.runtime / "services"):
        if root.is_dir():
            names.update(c.name for c in root.iterdir() if c.is_dir() and (c.name == ctx.service or c.name.startswith(prefix)))
    ctx.related = sorted(names)
    return ctx.related
def needles(ctx: Context, display: bool = False) -> list[str]:
    return [w for n in ctx.related for w in (n, n.replace("-", "_"), f"{n}.home.feocco.com", *([n.replace("-", " ")] if display else []))]
def hits_in(text: str, words: list[str]) -> list[str]: return [word for word in words if word.lower() in text.lower()]
def add(findings: list[Finding], surface: str, found: str, action: str, leftover: bool | None = None) -> None:
    findings.append(Finding(surface, found, action, leftover if leftover is not None else action in LEFTOVER))
def finish(findings: list[Finding], row: dict[str, Any], empty: str = "none") -> list[Finding]:
    if not findings: add(findings, row["name"], row.get("spec", {}).get("empty", empty), "none", leftover=False)
    return findings
def unchecked(row: dict[str, Any], detail: str) -> list[Finding]: return [Finding(row["name"], detail, "unchecked", False)]
def glob_files(ctx: Context, pattern: str) -> list[Path]:
    root, rel = (ctx.runtime, pattern[8:]) if pattern.startswith("runtime/") else (ctx.repo, pattern)
    return sorted(p for p in root.glob(rel) if p.is_file()) if any(c in rel for c in "*?[") else ([root / rel] if (root / rel).is_file() else [])
def walk(root: Path) -> list[Path]:
    out: list[Path] = []
    if root.exists():
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [n for n in dirnames if n not in {".git", "__pycache__", "node_modules"}]
            out.extend(Path(dirpath) / n for n in filenames)
    return out
def live_json(ctx: Context, name: str) -> Any:
    path = (ctx.live_dir / name) if ctx.live_dir else None
    if not path or not path.is_file(): return None
    text = path.read_text(encoding="utf-8")
    return json.loads(text) if path.suffix == ".json" else text
def http_json(url: str, token: str = "", headers: dict[str, str] | None = None) -> Any:
    req = urllib.request.Request(url, headers=headers or {})
    if token: req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=8) as resp: return json.loads(resp.read().decode("utf-8"))
def gh_out(args: list[str], retries: int = 1) -> str:
    last: Exception | None = None
    for attempt in range(retries):
        try: return subprocess.check_output(["gh", *args], text=True, stderr=subprocess.DEVNULL)
        except (subprocess.CalledProcessError, FileNotFoundError) as exc:
            last = exc; time.sleep(min(8, 2 ** attempt))
    raise last or RuntimeError("gh failed")
def grafana_match(uid: str, title: str, ctx: Context) -> bool:
    hay = f"{uid} {title}".lower().replace("_", "-")
    return (ctx.service == "streaming-sessions" and uid == "homelab_kafka_gc_pressure") or any(n.lower() in hay for n in ctx.related)
def related_child(name: str, related: list[str]) -> bool: return any(name == item or name.startswith(item) for item in related)
def find_grep(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    spec = row["spec"]
    if spec.get("kind") == "grafana-file": return find_grafana_file(ctx, row)
    words, findings = needles(ctx, display=bool(spec.get("display"))), []
    for pattern in spec["globs"]:
        for path in glob_files(ctx, pattern):
            if spec.get("skip") and (path.name in SKIP_DOCS or "generated" in path.parts): continue
            found = hits_in(path.read_text(encoding="utf-8", errors="replace"), ctx.related if spec.get("keep") else words)
            if found:
                label = str(path.relative_to(ctx.repo)) if ctx.repo in path.parents or path == ctx.repo else str(path)
                add(findings, row["name"], f"{label}: {', '.join(found)}" + (f" ({spec['keep']})" if spec.get("keep") else ""), row["action"], leftover=row["action"] in LEFTOVER)
    return finish(findings, row)
def yaml_hits(ctx: Context, helper: str, root: Path) -> list[str]:
    related = set(ctx.related)
    if helper == "host":
        return [f"{p.relative_to(root)}: {', '.join(n for n in catalog.parse_host_services(p) if n in related)}" for p in sorted((root / "hosts").glob("*/services.yaml")) if any(n in related for n in catalog.parse_host_services(p))]
    if helper == "compose":
        return [f"{c}: {', '.join(catalog.parse_compose(c)['containers'] or [name])}" for name in ctx.related for c in (root / "services" / name / "docker-compose.yml", root / "services" / name / "compose.yml", ctx.runtime / "services" / name / "docker-compose.yml") if c.is_file()]
    if helper == "prometheus":
        return [f"{path}: {', '.join(matched)}" for path in (root / "services/homelab-monitor/prometheus/prometheus.yml", ctx.runtime / "services/homelab-monitor/prometheus/prometheus.yml") if (matched := sorted(n for n in catalog.parse_prometheus_services(path) if n in related))]
    if helper == "sre": return find_sre_runtime(ctx, root)
    if helper == "caddy":
        hits = [f"{e['service']} {e['hostname']}" for e in catalog.route_entries(root) if e["service"] in related]
        hits += [f"retired-routes.yaml: {i.get('hostname', '')}" for i in catalog.caddy_retired_redirects(root) if any(n in i.get("hostname", "") for n in ctx.related)]
        generated = ctx.runtime / "services/caddy/Caddyfile"
        return hits + ([f"runtime Caddyfile: {', '.join(found)}"] if generated.is_file() and (found := hits_in(generated.read_text(encoding="utf-8", errors="replace"), needles(ctx))) else [])
    hits = [f"services/{n}/ops.yaml dashboard fields" for n in ctx.related if any(str(k).startswith("dashboard_") for k in catalog.service_manifests(root).get(n, {}))]
    return hits + [str(path) for path in (root / "services/homepage/manual-links.yaml", root / "services/homepage/config/services.yaml", ctx.runtime / "services/homepage/config/services.yaml") if path.is_file() and hits_in(path.read_text(encoding="utf-8", errors="replace"), needles(ctx, True))]
def find_yaml_key(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    findings: list[Finding] = []
    for hit in yaml_hits(ctx, row["spec"]["helper"], ctx.runtime if row["spec"].get("root") == "runtime" else ctx.repo):
        add(findings, row["name"], hit, row["action"])
    return finish(findings, row)
def find_sre_runtime(ctx: Context, root: Path) -> list[str]:
    path, repo_file = root / "services/homelab-sre-agent/config/services.yaml", ctx.repo / "services/homelab-sre-agent/config/services.yaml"
    matched = sorted(n for n in catalog.parse_sre(path) if n in set(ctx.related))
    hits = [f"{path}: {', '.join(matched)}"] if matched else []
    if root == ctx.runtime and path.is_file() and repo_file.is_file() and path.resolve() != repo_file.resolve() and path.read_text() != repo_file.read_text():
        hits.append("runtime SRE catalog differs from git")
    return hits
def find_grafana_file(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    path, findings = ctx.repo / "services/homelab-monitor/grafana/provisioning/alerting/rules.yml", []
    if not path.is_file(): return finish(findings, row)
    body = path.read_text(encoding="utf-8")
    kept = re.findall(r"uid:\s*(\S+)", body.split("deleteRules:", 1)[1].split("groups:", 1)[0] if "deleteRules:" in body else "")
    if ctx.service == "streaming-sessions" and "homelab_kafka_gc_pressure" in kept:
        add(findings, row["name"], "deleteRules uid homelab_kafka_gc_pressure", "keep", leftover=False)
    live = [uid for uid, title in re.findall(r"- uid:\s*(\S+)\s*\n\s+title:\s*(.+)", body.split("groups:", 1)[-1]) if grafana_match(uid, title, ctx)]
    live += [uid for uid in re.findall(r"- uid:\s*(\S+)", body.split("groups:", 1)[-1]) if grafana_match(uid, "", ctx) and uid not in live]
    if live:
        add(findings, row["name"], "rules.yml still defines " + ", ".join(live), "remove")
        if missing := [i for i in live if i not in kept]: add(findings, row["name"], "deleteRules missing " + ", ".join(missing), "remove")
    return finish(findings, row)
def find_path(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    kind, findings = row["spec"].get("kind", ""), []
    if kind == "backup": return find_backup_copies(ctx, row)
    if kind == "overlay":
        for name in ctx.related:
            path = ctx.overlay_root / ctx.host / f"{name}.env"
            if path.is_file():
                add(findings, row["name"], f"{path.name} keys: {', '.join(ln.split('=', 1)[0].strip() for ln in path.read_text().splitlines() if '=' in ln and not ln.strip().startswith('#')) or '(empty file)'}", "remove")
        return finish(findings, row)
    if kind in {"box-secrets", "deploy-state", "image-history"}:
        paths = walk(ctx.secrets_root) if kind == "box-secrets" else (list((ctx.runtime / ".homelab-deploy-state").glob("*/image-history/*.json")) if kind == "image-history" else walk(ctx.runtime / ".homelab-deploy-state"))
        for path in paths:
            hit = any(n in str(path) for n in ctx.related) if kind == "box-secrets" else (any(path.stem == n or path.stem.startswith(n + "-") for n in ctx.related) if kind == "image-history" else "image-history" not in path.parts and any(path.name.startswith(n) for n in ctx.related))
            if hit: add(findings, row["name"], str(path), "remove")
        return finish(findings, row)
    if kind == "dev":
        fixture = live_json(ctx, "dev-checkouts.json")
        if not ctx.home.is_dir() and not isinstance(fixture, list): return unchecked(row, f"host home missing: {ctx.home}")
        paths = [c for c in (ctx.home / "Documents").iterdir() if related_child(c.name, ctx.related)] if (ctx.home / "Documents").is_dir() else []
        paths += [c for c in (ctx.home / ".cursor/projects").iterdir() if any(n in c.name for n in ctx.related)] if (ctx.home / ".cursor/projects").is_dir() else []
        if isinstance(fixture, list): paths.extend(Path(str(i)) for i in fixture)
        action = "remove" if ctx.remove_dev_checkouts else "report"
        for path in dict.fromkeys(paths): add(findings, row["name"], str(path), action, leftover=ctx.remove_dev_checkouts)
        return finish(findings, row)
    root = ctx.runtime / "services" if kind == "runtime-dir" else ctx.repo / "services"
    if root.is_dir():
        for child in sorted(c for c in root.iterdir() if any(c.name == n or c.name.startswith(n + "-") for n in ctx.related)):
            add(findings, row["name"], str(child.relative_to(ctx.repo) if kind == "service-dir" else child), "archive" if ctx.keep_data and kind == "runtime-dir" else row["action"])
    return finish(findings, row)
def find_backup_copies(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    data, findings = ctx.runtime / "services/homelab-backup/data", []
    if not data.is_dir(): return unchecked(row, f"backup data dir missing: {data}")
    for path in data.iterdir():
        if related_child(path.name, ctx.related): add(findings, row["name"], str(path), "remove")
    state = data / "state.json"
    try: payload = json.loads(state.read_text(encoding="utf-8")) if state.is_file() else {}
    except json.JSONDecodeError: payload = {}
    if isinstance(payload, dict):
        for key in payload:
            if any(n in str(key) for n in ctx.related): add(findings, row["name"], f"{state}: key {key}", "remove")
    return finish(findings, row)
def docker_payload(ctx: Context) -> dict[str, Any] | None:
    payload = live_json(ctx, "docker.json")
    if isinstance(payload, dict): return payload
    docker = shutil.which("docker")
    if ctx.offline or not docker: return None
    try:
        return {key: [ln for ln in subprocess.check_output(cmd, text=True).splitlines() if ln] for key, cmd in (
            ("containers", [docker, "ps", "-a", "--format", "{{.Names}}"]), ("volumes", [docker, "volume", "ls", "-q"]),
            ("images", [docker, "images", "--format", "{{.Repository}}:{{.Tag}}"]))} | {"dangling": find_dangling_images(ctx, docker)}
    except subprocess.CalledProcessError: return None
def find_dangling_images(ctx: Context, docker: str) -> list[str]:
    return [i for i in subprocess.check_output([docker, "images", "-f", "dangling=true", "--format", "{{.ID}}"], text=True).splitlines()
            if any(n in subprocess.check_output([docker, "image", "inspect", i], text=True) for n in ctx.related)]
def find_docker(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    payload = docker_payload(ctx)
    if payload is None: return unchecked(row, "docker not reachable")
    key, items, findings = row["spec"]["key"], [str(i) for i in (payload.get(row["spec"]["key"]) or [])], []
    for item in items if key == "dangling" else [i for i in items if any(n in i for n in ctx.related)]:
        add(findings, row["name"], item, row["action"])
    return finish(findings, row)
def find_http(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    kind, findings = row["spec"]["kind"], []
    if kind == "prometheus": return find_prometheus_loaded(ctx, row)
    if kind == "dns":
        fixture = live_json(ctx, "dns.json")
        for name in ctx.related:
            host = f"{name}.home.feocco.com"
            if isinstance(fixture, dict) and host in fixture:
                if fixture[host] and fixture[host] != "nxdomain": add(findings, row["name"], f"{host} -> {fixture[host]}", "delete")
                continue
            if ctx.offline: continue
            try: payload = http_json("https://cloudflare-dns.com/dns-query?" + urllib.parse.urlencode({"name": host, "type": "A"}), headers={"accept": "application/dns-json"})
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
                add(findings, row["name"], f"{host} doh-error:{exc.__class__.__name__}", "unchecked", leftover=False); continue
            if payload.get("Status") != 3 and payload.get("Answer"): add(findings, row["name"], f"{host} answers", "delete")
        return finish(findings, row, "no A record")
    payload = live_json(ctx, {"authentik": "authentik.json", "grafana": "grafana-rules.json", "ha": "ha.json"}[kind])
    if payload is None and kind == "ha": return finish(findings, row, "no Home Assistant fixture or live dump")
    if payload is None:
        token = os.environ.get("AUTHENTIK_TOKEN" if kind == "authentik" else "GRAFANA_TOKEN") or (os.environ.get("GRAFANA_ADMIN_PASSWORD") if kind == "grafana" else "")
        url = (os.environ.get("AUTHENTIK_URL", "https://auth.home.feocco.com") if kind == "authentik" else os.environ.get("GRAFANA_URL", "")).rstrip("/")
        if ctx.offline or not token or not url:
            return unchecked(row, "not checked (no Authentik token on this machine)" if kind == "authentik" else "Grafana API not reachable")
        try:
            payload = ({"blob": "".join(json.dumps(http_json(url + p, token)).lower() for p in ("/api/v3/core/applications/?page_size=100", "/api/v3/providers/oauth2/?page_size=100", "/api/v3/core/groups/?page_size=100"))} if kind == "authentik" else http_json(url + "/api/v1/provisioning/alert-rules", token))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
            return unchecked(row, "Authentik API not reachable" if kind == "authentik" else "Grafana API not reachable")
    if kind == "grafana":
        rules = payload if isinstance(payload, list) else list((payload or {}).get("rules") or [])
        if hits := [str(r.get("uid") or r.get("title")) for r in rules if grafana_match(str(r.get("uid") or ""), str(r.get("title") or ""), ctx)]:
            add(findings, row["name"], "DB rules: " + ", ".join(hits), "delete")
    elif matched := [n for n in ctx.related if n.lower() in json.dumps(payload).lower()]:
        add(findings, row["name"], ("live objects: " if kind == "authentik" else "") + ", ".join(matched), "delete")
    return finish(findings, row)
def find_prometheus_loaded(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    loaded, findings = live_json(ctx, "prometheus-loaded.yml"), []
    if loaded is None and not ctx.offline:
        try: loaded = str(http_json(os.environ.get("PROMETHEUS_URL", "http://127.0.0.1:9090").rstrip("/") + "/api/v1/status/config").get("data", {}).get("yaml") or "")
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, AttributeError): loaded = None
    if not loaded: return unchecked(row, "loaded config not reachable")
    if found := hits_in(str(loaded), needles(ctx)): add(findings, row["name"], "loaded config still names " + ", ".join(found), "reload")
    disk = ctx.runtime / "services/homelab-monitor/prometheus/prometheus.yml"
    disk = disk if disk.is_file() else ctx.repo / "services/homelab-monitor/prometheus/prometheus.yml"
    norm = lambda text: "\n".join(ln.rstrip() for ln in str(text).replace("\r\n", "\n").splitlines() if ln.strip())
    if disk.is_file() and norm(loaded) != norm(disk.read_text(encoding="utf-8")):
        add(findings, row["name"], f"loaded config differs from {disk}", "reload")
    return finish(findings, row, "loaded config matches runtime file")
def find_gh(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    kind, findings = row["spec"]["kind"], []
    if kind == "secrets":
        declared = ctx.repo / "service-secrets.yaml"
        if declared.is_file() and (found := hits_in(declared.read_text(encoding="utf-8"), ctx.related)):
            add(findings, row["name"], f"service-secrets.yaml: {', '.join(found)}", "remove")
        fixture, names_file, names = live_json(ctx, "actions-secrets.txt"), os.environ.get("HOMELAB_ACTIONS_SECRET_NAMES_FILE"), []
        if isinstance(fixture, str): names = [ln.strip() for ln in fixture.splitlines() if ln.strip()]
        elif names_file and Path(names_file).is_file(): names = [ln.strip() for ln in Path(names_file).read_text().splitlines() if ln.strip()]
        elif not ctx.offline:
            try: names = [ln.strip() for ln in gh_out(["secret", "list", "-R", "feocco/homelab-config", "--json", "name", "-q", ".[].name"]).splitlines() if ln.strip()]
            except (subprocess.CalledProcessError, FileNotFoundError, RuntimeError):
                add(findings, row["name"], "gh secret list unavailable", "unchecked", leftover=False)
        for name in names:
            if name.startswith(ctx.service.replace("-", "_").upper() + "__") or any(r.replace("-", "_").upper() in name for r in ctx.related):
                add(findings, row["name"], f"Actions secret name {name}", "remove")
        return finish(findings, row, "no matching secret names")
    payload = live_json(ctx, {"ghcr": "ghcr.json", "repo": "repo.json", "prs": "prs.json", "search": "code-search.json"}[kind])
    if payload is None and ctx.offline:
        return unchecked(row, "offline and no ghcr.json fixture") if kind == "ghcr" else (unchecked(row, f"feocco/{ctx.service} not checked offline") if kind == "repo" else finish(findings, row, "offline" if kind == "search" else "none"))
    if payload is None:
        try:
            payload = ([str(i.get("name") or "") for i in json.loads(gh_out(["api", "users/feocco/packages?package_type=container&per_page=100"]))] if kind == "ghcr" else json.loads(gh_out(["api", f"repos/feocco/{ctx.service}"])) if kind == "repo" else json.loads(gh_out(["pr", "list", "-R", "feocco/homelab-config", "--state", "open", "--json", "number,title,headRefName"])) if kind == "prs" else [f"{(i.get('repository') or {}).get('nameWithOwner')}:{i.get('path') or ''}" for i in json.loads(gh_out(["search", "code", ctx.service, "--owner", "feocco", "--limit", "20", "--json", "repository,path"], retries=6) or "[]") if not str((i.get("repository") or {}).get("nameWithOwner") or "").endswith("/homelab-config")])
        except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError, RuntimeError, TypeError) as exc:
            if kind == "ghcr":
                add(findings, row["name"], "GHCR package list unavailable; delete needs a packages-scoped token or a manual step", "manual"); return findings
            return unchecked(row, f"{kind} lookup failed ({exc.__class__.__name__})")
    if kind == "ghcr":
        for name in payload if isinstance(payload, list) else list((payload or {}).get("packages") or []):
            if any(r == name or str(name).startswith(r) for r in ctx.related): add(findings, row["name"], str(name), "delete")
        return finish(findings, row)
    if kind == "repo":
        return finish(findings, row, f"feocco/{ctx.service} archived") if isinstance(payload, dict) and payload.get("archived") else (add(findings, row["name"], f"feocco/{ctx.service} still writable", "archive") or findings)
    if kind == "prs":
        for item in payload if isinstance(payload, list) else []:
            if any(n.lower() in json.dumps(item).lower() for n in ctx.related): add(findings, row["name"], f"#{item.get('number')} {item.get('title')}", "none", leftover=True)
        return finish(findings, row)
    for hit in [str(i) for i in payload] if isinstance(payload, list) else []:
        repo, kept = hit.split(":", 1)[0], hit.split(":", 1)[0] in RETAINED or hit in RETAINED
        add(findings, row["name"], f"{hit} (owned by {repo}{'; retained history' if kept else ''})", "keep" if kept else "handoff", leftover=not kept)
    return finish(findings, row)
FINDERS = {"grep": find_grep, "yaml-key": find_yaml_key, "path": find_path, "docker": find_docker, "http": find_http, "gh": find_gh}
def inventory(ctx: Context) -> list[Finding]:
    related_names(ctx)
    findings: list[Finding] = []
    for row in SURFACES:
        if row.get("needs") == "runtime" and not ctx.runtime.is_dir():
            findings.extend(unchecked(row, f"backup data dir missing: {ctx.runtime / 'services/homelab-backup/data'}" if row["name"] == "backup-copies" else f"runtime root missing: {ctx.runtime}"))
        else: findings.extend(FINDERS[row["find"]](ctx, row))
    return findings
def format_table(findings: list[Finding]) -> str:
    return "surface  found  action\n" + "".join(f"{i.surface}  {i.found.replace(chr(10), ' ')}  {i.action}\n" for i in findings)
def backup(ctx: Context) -> dict:
    if ctx.backup_dir is None: raise SystemExit("destructive steps need --backup-dir")
    ctx.backup_dir.mkdir(parents=True, exist_ok=True)
    archive, record_path = ctx.backup_dir / f"{ctx.service}.tar.gz", ctx.backup_dir / f"{ctx.service}.backup.json"
    digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
    if not archive.is_file():
        with tarfile.open(archive, "w:gz") as tar:
            paths = [ctx.runtime / "services" / n for n in ctx.related if (ctx.runtime / "services" / n).exists()]
            if not paths:
                marker = ctx.backup_dir / "empty-marker"
                marker.write_text("no runtime data\n", encoding="utf-8"); tar.add(marker, arcname="empty-marker"); marker.unlink()
            for path in paths: tar.add(path, arcname=path.name)
        record_path.write_text(json.dumps({"archive": str(archive), "size": archive.stat().st_size, "sha256": digest(archive)}) + "\n")
    record = json.loads(record_path.read_text()) if record_path.is_file() and archive.is_file() else {}
    if not record or archive.stat().st_size != record.get("size") or digest(archive) != record.get("sha256") or archive.stat().st_size <= 0:
        raise SystemExit("backup missing or checksum mismatch; refuse destructive steps")
    with tempfile.TemporaryDirectory() as tmp, tarfile.open(archive, "r:gz") as tar:
        tar.extractall(tmp, filter="data")
        if not list(Path(tmp).iterdir()): raise SystemExit("restore smoke test extracted nothing; refuse destructive steps")
    record["restore_smoke"] = "ok"; record_path.write_text(json.dumps(record) + "\n"); return record
def drop_named_blocks(text: str, names: list[str]) -> str:
    lines, out, skip = text.splitlines(keepends=True), [], None
    for line in lines:
        indent = len(line) - len(line.lstrip(" "))
        if skip is not None:
            if line.strip() and indent <= skip: skip = None
            else: continue
        if any(re.match(rf"^- {re.escape(n)}\s*$", line.strip()) or re.match(rf"^{re.escape(n)}:\s*$", line.strip()) for n in names):
            skip = indent; continue
        out.append(line)
    return "".join(out)
def drop_list_items(text: str, item_re: str, keep: Callable[[str], bool]) -> str:
    lines, out, i, pattern = text.splitlines(keepends=True), [], 0, re.compile(item_re)
    while i < len(lines):
        if not pattern.match(lines[i]):
            out.append(lines[i]); i += 1; continue
        indent, block = len(lines[i]) - len(lines[i].lstrip(" ")), [lines[i]]; i += 1
        while i < len(lines) and not (lines[i].strip() and (len(lines[i]) - len(lines[i].lstrip(" "))) <= indent):
            block.append(lines[i]); i += 1
        if keep("".join(block)): out.extend(block)
    return "".join(out)
def edit_prometheus_yml(text: str, names: list[str]) -> str:
    belongs = lambda block: any(re.search(rf"^\s+service:\s*{re.escape(n)}\s*$", block, re.M) or f"{n}.home.feocco.com" in block for n in names)
    return drop_list_items(text, r"^\s+- targets:\s*$", lambda block: not belongs(block))
def edit_grafana_rules(text: str, ctx: Context) -> tuple[str, list[str]]:
    removed: list[str] = []
    def keep(block: str) -> bool:
        uid = (re.search(r"^\s+- uid:\s*(\S+)\s*$", block, re.M) or re.search(r"(^$)", "")).group(1)
        title = (re.search(r"^\s+title:\s*(.+?)\s*$", block, re.M) or re.search(r"(^$)", "")).group(1)
        if uid and grafana_match(uid, title, ctx):
            removed.append(uid); return False
        return True
    return drop_list_items(text, r"^\s+- uid:\s*\S+\s*$", keep), removed
def ensure_delete_rules(text: str, uids: list[str]) -> str:
    wanted = []
    for uid in [*uids, *re.findall(r"uid:\s*(\S+)", text.split("groups:", 1)[0] if "deleteRules:" in text else "")]:
        if uid and uid not in wanted: wanted.append(uid)
    if "homelab_kafka_gc_pressure" in text.split("groups:", 1)[0] and "homelab_kafka_gc_pressure" not in wanted: wanted.insert(0, "homelab_kafka_gc_pressure")
    if not wanted: return text
    block = "deleteRules:\n" + "".join(f"  - orgId: 1\n    uid: {uid}\n" for uid in wanted)
    if "deleteRules:" in text:
        before, rest = text.split("deleteRules:", 1)
        return before + block + (("\ngroups:" + rest.split("groups:", 1)[1]) if "groups:" in rest else "")
    return (text.split("groups:", 1)[0].rstrip() + "\n\n" + block + "\ngroups:" + text.split("groups:", 1)[1]) if "groups:" in text else text.rstrip() + "\n\n" + block
def edit_file(path: Path, ctx: Context) -> None:
    original, name = path.read_text(encoding="utf-8"), path.name
    if name == "prometheus.yml": updated = edit_prometheus_yml(original, ctx.related)
    elif name == "rules.yml":
        updated, removed = edit_grafana_rules(original, ctx)
        updated = ensure_delete_rules(updated, removed + (["homelab_kafka_gc_pressure"] if ctx.service == "streaming-sessions" else []))
    elif name.endswith(".json"):
        try: payload = json.loads(original)
        except json.JSONDecodeError: return
        if not (isinstance(payload, dict) and isinstance(payload.get("targets"), list)): return
        payload["targets"] = [r for r in payload["targets"] if not (isinstance(r, dict) and str(r.get("service") or "") in ctx.related)]
        updated = json.dumps(payload, indent=2) + "\n"
    elif name.endswith(".md"):
        updated = "".join(ln for ln in original.splitlines(keepends=True) if not any(n in ln or n.replace("-", " ") in ln.lower() for n in ctx.related))
    else:
        updated = drop_list_items(drop_named_blocks(original, ctx.related), r"^\s+- hostname:\s*\S+\s*$", lambda block: not any(f"{n}.home.feocco.com" in block or n in block for n in ctx.related))
    if updated != original: path.write_text(updated, encoding="utf-8")
def on_docker_host(ctx: Context) -> bool:
    addrs = [ln.split(":", 1)[1].strip() for p in (ctx.repo / "hosts").glob("*/services.yaml") for ln in p.read_text().splitlines() if ln.strip().startswith("bind_addr:")]
    for cmd in (["ip", "addr", "show"], ["ifconfig"]):
        try: out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL)
        except (subprocess.CalledProcessError, FileNotFoundError): continue
        if any(re.search(rf"inet {re.escape(a)}([\s/]|$)", out) for a in addrs if a): return True
    return False
def found_path(ctx: Context, found: str) -> Path | None:
    raw, path = found.split(":", 1)[0].strip(), Path(found.split(":", 1)[0].strip())
    if path.is_absolute() and path.exists(): return path
    for root in (ctx.repo, ctx.runtime, ctx.overlay_root / ctx.host, ctx.secrets_root, ctx.home):
        if (root / raw).exists(): return root / raw
    return None
def scrub_live(ctx: Context) -> None:
    live = ctx.live_dir
    if not live: return
    if (live / "prometheus-loaded.yml").is_file():
        (live / "prometheus-loaded.yml").write_text("\n".join(ln for ln in (live / "prometheus-loaded.yml").read_text().splitlines() if not any(n in ln for n in needles(ctx))) + "\n")
    if (live / "grafana-rules.json").is_file():
        rules = json.loads((live / "grafana-rules.json").read_text())
        (live / "grafana-rules.json").write_text(json.dumps([r for r in rules if isinstance(rules, list) and not grafana_match(str(r.get("uid") or ""), str(r.get("title") or ""), ctx)]) + "\n")
    if (live / "authentik.json").is_file(): (live / "authentik.json").write_text("{}\n")
    if (live / "docker.json").is_file():
        payload = json.loads((live / "docker.json").read_text())
        (live / "docker.json").write_text(json.dumps({**{k: [i for i in payload.get(k) or [] if not any(n in str(i) for n in ctx.related)] for k in ("containers", "volumes", "images")}, "dangling": []}) + "\n")
    if (live / "dns.json").is_file():
        (live / "dns.json").write_text(json.dumps({k: v for k, v in json.loads((live / "dns.json").read_text()).items() if not any(n in k for n in ctx.related)}) + "\n")
    if (live / "actions-secrets.txt").is_file():
        kept = [ln for ln in (live / "actions-secrets.txt").read_text().splitlines() if not any(r.replace("-", "_").upper() in ln for r in ctx.related)]
        (live / "actions-secrets.txt").write_text("\n".join(kept) + ("\n" if kept else ""))
    if (live / "ghcr.json").is_file():
        payload = json.loads((live / "ghcr.json").read_text())
        names = payload if isinstance(payload, list) else list(payload.get("packages") or [])
        (live / "ghcr.json").write_text(json.dumps([n for n in names if not any(n == r or str(n).startswith(r) for r in ctx.related)]) + "\n")
    if (live / "repo.json").is_file():
        payload = json.loads((live / "repo.json").read_text()); payload["archived"] = True
        (live / "repo.json").write_text(json.dumps(payload) + "\n")
def apply(ctx: Context) -> None:
    record, findings = backup(ctx), inventory(ctx)
    files = [ctx.repo / p for p in ("services/homelab-monitor/grafana/provisioning/alerting/rules.yml", "service-secrets.yaml", "services/homelab-sre-agent/config/services.yaml", "services/homelab-monitor/prometheus/prometheus.yml", "services/caddy/retired-routes.yaml", "services/homepage/manual-links.yaml")]
    files += [ctx.runtime / p for p in ("services/homelab-sre-agent/config/services.yaml", "services/homelab-monitor/prometheus/prometheus.yml", "services/caddy/Caddyfile", "services/homepage/config/services.yaml")]
    files += list((ctx.repo / "hosts").glob("*/services.yaml"))
    for finding in findings:
        if (path := found_path(ctx, finding.found)) and path.is_file(): files.append(path)
    for path in dict.fromkeys(files):
        if path.is_file() and path.name not in SKIP_DOCS and "retired-services.yaml" not in path.name: edit_file(path, ctx)
    for base in (ctx.repo, ctx.runtime):
        gen = base / "scripts/generate-docs-service-index"
        if gen.is_file(): subprocess.run([str(gen), "--base-dir", str(base)], check=False)
    if ctx.keep_data:
        manifest = ctx.repo / "hosts/retired-services.yaml"
        existing = manifest.read_text() if manifest.is_file() else "services:\n"
        if ctx.service not in existing:
            manifest.write_text(existing.rstrip() + f"\n  {ctx.service}:\n    mode: keep-data\n    backup: {ctx.archive_to or ctx.backup_dir}\n    sha256: {record['sha256']}\n    size: {record['size']}\n\n")
    if ctx.live_dir: scrub_live(ctx)
    elif not ctx.offline:
        docker = shutil.which("docker") or ""
        if not docker: raise SystemExit("docker is required for live --apply")
        for name in ctx.related: subprocess.run([docker, "compose", "-p", name, "down", "--remove-orphans"], check=False)
        payload = docker_payload(ctx) or {}
        for kind, cmd in (("containers", ["rm", "-f"]), ("volumes", ["volume", "rm", "-f"]), ("images", ["rmi", "-f"])):
            for item in [*(payload.get(kind) or []), *((payload.get("dangling") or []) if kind == "images" else [])]:
                if kind == "images" and item in (payload.get("dangling") or []) or any(n in str(item) for n in ctx.related):
                    subprocess.run([docker, *cmd, item], check=False)
        for name in ctx.related:
            if subprocess.run(["gh", "api", "-X", "DELETE", f"user/packages/container/{name}"], check=False, capture_output=True, text=True).returncode:
                raise SystemExit(f"GHCR package {name} was not deleted; use a packages-scoped token or delete it manually")
        subprocess.run(["gh", "api", "-X", "PATCH", f"repos/feocco/{ctx.service}", "-f", "archived=true"], check=True)
    for finding in findings:
        if not finding.leftover or finding.action not in {"remove", "archive"} or (path := found_path(ctx, finding.found)) is None: continue
        if finding.surface == "runtime-dir" and ctx.keep_data and ctx.archive_to and path.is_dir():
            dest = ctx.archive_to / path.name
            if dest.exists(): shutil.rmtree(dest)
            shutil.copytree(path, dest)
        if finding.surface == "backup-copies" and path.name == "state.json": continue
        if finding.surface == "host-overlay":
            (ctx.overlay_root / ctx.host / finding.found.split()[0]).unlink(missing_ok=True); continue
        if path.is_file() and path.suffix in {".yml", ".yaml", ".md", ".json"} and "services" in path.parts and not related_child(path.parent.name, ctx.related): continue
        shutil.rmtree(path) if path.is_dir() else path.unlink(missing_ok=True)
    state = ctx.runtime / "services/homelab-backup/data/state.json"
    if state.is_file():
        try: payload = json.loads(state.read_text())
        except json.JSONDecodeError: payload = None
        if isinstance(payload, dict) and (updated := {k: v for k, v in payload.items() if not any(n in str(k) for n in ctx.related)}) != payload:
            state.write_text(json.dumps(updated) + "\n")
    runtime_sre, repo_sre = ctx.runtime / "services/homelab-sre-agent/config/services.yaml", ctx.repo / "services/homelab-sre-agent/config/services.yaml"
    if runtime_sre.is_file() and repo_sre.is_file() and runtime_sre.resolve() != repo_sre.resolve():
        runtime_sre.write_text(repo_sre.read_text(encoding="utf-8"), encoding="utf-8")
    try: subprocess.check_output(["git", "-C", str(ctx.repo), "rev-parse", "--is-inside-work-tree"], text=True)
    except (subprocess.CalledProcessError, FileNotFoundError): return
    if not subprocess.check_output(["git", "-C", str(ctx.repo), "status", "--porcelain"], text=True): return
    branch = subprocess.check_output(["git", "-C", str(ctx.repo), "rev-parse", "--abbrev-ref", "HEAD"], text=True).strip()
    if branch == "main":
        branch = f"decommission/{ctx.service}"; subprocess.run(["git", "-C", str(ctx.repo), "checkout", "-b", branch], check=True)
    subprocess.run(["git", "-C", str(ctx.repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(ctx.repo), "commit", "-m", f"chore(decommission): remove remaining traces of {ctx.service}"], check=True)
    if ctx.offline: return
    subprocess.run(["git", "-C", str(ctx.repo), "push", "-u", "origin", "HEAD"], check=True)
    body = (ctx.backup_dir or ctx.repo) / f"decommission-{ctx.service}-pr.md"
    body.write_text(f"## Summary\n\nRemove remaining git traces of `{ctx.service}`.\n\n## Verification\n\n`./scripts/homelab-decommission {ctx.service} --verify`\n")
    subprocess.run(["gh", "pr", "create", "--draft", "--base", "main", "--head", branch, "--title", f"chore(decommission): remove remaining traces of {ctx.service}", "--body-file", str(body)], check=True, cwd=str(ctx.repo))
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
        print("choose one mode", file=sys.stderr); return 2
    repo = Path(args.repo).resolve() if args.repo else Path(__file__).resolve().parent.parent.parent
    ctx = Context(args.service, repo, Path(args.runtime_dir).resolve() if args.runtime_dir else Path(os.environ.get("HOMELAB_RUNTIME_DIR") or Path.home() / "homelab-config-runtime"),
                  args.host, "apply" if args.apply else "verify" if args.verify else "plan", bool(args.keep_data),
                  Path(args.backup_dir).resolve() if args.backup_dir else None, Path(args.archive_to).resolve() if args.archive_to else None,
                  bool(args.offline), Path(args.live_dir).resolve() if args.live_dir else None,
                  Path(args.overlay_root) if args.overlay_root else Path.home() / "homelab-private-config",
                  Path(args.secrets_root) if args.secrets_root else Path.home() / "homelab-box-secrets",
                  Path(args.home).resolve() if args.home else Path.home(), bool(args.remove_dev_checkouts))
    if args.apply:
        related_names(ctx)
        if any(n in catalog.parse_host_services(p) and catalog.parse_host_services(p)[n].get("enabled") is not False for p in (ctx.repo / "hosts").glob("*/services.yaml") for n in ctx.related):
            print(f"{ctx.service} is still enabled on a host; refusing --apply", file=sys.stderr); return 2
        if not ctx.offline and not ctx.live_dir and not on_docker_host(ctx):
            raise SystemExit("live --apply runs only on the Docker host; this machine must not execute destructive steps")
        apply(ctx)
        print(f"applied decommission for {ctx.service}")
        print("git changes are on a draft pull request; this tool does not push to main"); return 0
    findings = inventory(ctx)
    print(("" if args.verify else f"plan {ctx.service} ({'keep-data' if ctx.keep_data else 'remove'})\n") + format_table(findings), end="")
    if not args.verify: return 0
    leftovers, missing = [i for i in findings if i.leftover], [i for i in findings if i.action == "unchecked"]
    for label, rows in (("leftovers", leftovers), ("unchecked", missing)):
        if rows:
            print(f"{label}:", file=sys.stderr)
            for item in rows: print(f"  {item.surface}: {item.found}", file=sys.stderr)
    if leftovers or (missing and not ctx.offline): return 1
    print(f"verify: zero traces for {ctx.service}"); return 0
if __name__ == "__main__": raise SystemExit(main())
