#!/usr/bin/env python3
"""Plan, apply, and verify retirement of one homelab service."""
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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import homelab_catalog as catalog

LEFTOVER = {"remove", "archive", "reload", "delete", "handoff", "manual"}
SKIP_DOCS = {"decommission.md", "verification-gaps.md"}
RETAINED = {"feocco/homelab-changelog", "feocco/deploy-gate", "feocco/homelab-incident-worker:test/health-auth-config.test.ts"}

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
    return [path for path in root.rglob("*") if path.is_file()]

def live_json(ctx: Context, name: str) -> Any:
    path = ctx.live_dir / name if ctx.live_dir else None
    if not path or not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    return json.loads(text) if path.suffix == ".json" else text

def gh_json(args: list[str]) -> Any:
    return json.loads(subprocess.check_output(["gh", *args], text=True, stderr=subprocess.DEVNULL) or "[]")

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
        return hits + [f"retired-routes.yaml: {item.get('hostname', '')}" for item in catalog.caddy_retired_redirects(root) if any(name in item.get("hostname", "") for name in ctx.related)]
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
    live = [uid for uid in re.findall(r"- uid:\s*(\S+)", body.split("groups:", 1)[-1]) if grafana_match(uid, "", ctx)]
    if live:
        add(findings, row["name"], "rules.yml still defines " + ", ".join(live), "remove")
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
                add(findings, row["name"], path.name, "remove")
        return finish(findings, row)
    if kind in {"box-secrets", "deploy-state", "image-history"}:
        paths = walk(ctx.secrets_root) if kind == "box-secrets" else list((ctx.runtime / ".homelab-deploy-state").glob("*/image-history/*.json")) if kind == "image-history" else walk(ctx.runtime / ".homelab-deploy-state")
        for path in paths:
            hit = any(name in str(path) for name in ctx.related) if kind == "box-secrets" else any(path.stem == name or path.stem.startswith(name + "-") for name in ctx.related) if kind == "image-history" else "image-history" not in path.parts and any(path.name.startswith(name) for name in ctx.related)
            if hit:
                add(findings, row["name"], str(path), "remove")
        return finish(findings, row)
    if kind == "dev":
        fixture = live_json(ctx, "dev-checkouts.json")
        if not ctx.home.is_dir() and not isinstance(fixture, list):
            return unchecked(row, f"host home missing: {ctx.home}")
        paths = [child for child in (ctx.home / "Documents").iterdir() if related_child(child.name, ctx.related)] if (ctx.home / "Documents").is_dir() else []
        if isinstance(fixture, list):
            paths += [Path(str(item)) for item in fixture]
        action = "remove" if ctx.remove_dev_checkouts else "report"
        for path in dict.fromkeys(paths):
            add(findings, row["name"], str(path), action, leftover=ctx.remove_dev_checkouts)
        return finish(findings, row)
    root = ctx.runtime / "services" if kind == "runtime-dir" else ctx.repo / "services"
    if root.is_dir():
        for child in sorted(child for child in root.iterdir() if any(child.name == name or child.name.startswith(name + "-") for name in ctx.related)):
            add(findings, row["name"], str(child.relative_to(ctx.repo) if kind == "service-dir" else child), "archive" if ctx.keep_data and kind == "runtime-dir" else row["action"])
    return finish(findings, row)

def find_backup_copies(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    data = ctx.runtime / "services/homelab-backup/data"
    findings: list[Finding] = []
    if not data.is_dir():
        return unchecked(row, f"backup data dir missing: {data}")
    for path in data.iterdir():
        if related_child(path.name, ctx.related):
            add(findings, row["name"], str(path), "remove")
    state = data / "state.json"
    try:
        payload = json.loads(state.read_text(encoding="utf-8")) if state.is_file() else {}
    except json.JSONDecodeError:
        payload = {}
    if isinstance(payload, dict):
        for key in payload:
            if any(name in str(key) for name in ctx.related):
                add(findings, row["name"], f"{state}: key {key}", "remove")
    return finish(findings, row)

def docker_payload(ctx: Context) -> dict[str, Any] | None:
    payload = live_json(ctx, "docker.json")
    return payload if isinstance(payload, dict) else None

def find_dangling_images(ctx: Context, docker: str) -> list[str]:
    found: list[str] = []
    for image_id in subprocess.check_output([docker, "images", "-f", "dangling=true", "--format", "{{.ID}}"], text=True).splitlines():
        if any(name in subprocess.check_output([docker, "image", "inspect", image_id], text=True) for name in ctx.related):
            found.append(image_id)
    return found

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
    if kind == "dns":
        fixture = live_json(ctx, "dns.json")
        if fixture is None and not ctx.offline:
            return unchecked(row, "dns lookup not available")
        for name in ctx.related:
            host = f"{name}.home.feocco.com"
            if isinstance(fixture, dict) and fixture.get(host) and fixture.get(host) != "nxdomain":
                add(findings, row["name"], f"{host} -> {fixture[host]}", "delete")
        return finish(findings, row, "no A record")
    payload = live_json(ctx, {"authentik": "authentik.json", "grafana": "grafana-rules.json", "ha": "ha.json"}[kind])
    if payload is None:
        return unchecked(row, f"{kind} live dump missing")
    if kind == "grafana":
        rules = payload if isinstance(payload, list) else list((payload or {}).get("rules") or [])
        hits = [str(rule.get("uid") or rule.get("title")) for rule in rules if grafana_match(str(rule.get("uid") or ""), str(rule.get("title") or ""), ctx)]
        if hits:
            add(findings, row["name"], "DB rules: " + ", ".join(hits), "delete")
    else:
        matched = [name for name in ctx.related if name.lower() in json.dumps(payload).lower()]
        if matched:
            add(findings, row["name"], ("live objects: " if kind == "authentik" else "") + ", ".join(matched), "delete")
    return finish(findings, row)

def find_prometheus_loaded(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    loaded = live_json(ctx, "prometheus-loaded.yml")
    findings: list[Finding] = []
    if not loaded:
        return unchecked(row, "loaded config not reachable")
    found = hits_in(str(loaded), needles(ctx))
    if found:
        add(findings, row["name"], "loaded config still names " + ", ".join(found), "reload")
    return finish(findings, row, "loaded config matches runtime file")

def find_gh(ctx: Context, row: dict[str, Any]) -> list[Finding]:
    kind = row["spec"]["kind"]
    findings: list[Finding] = []
    if kind == "secrets":
        declared = ctx.repo / "service-secrets.yaml"
        found = hits_in(declared.read_text(encoding="utf-8"), ctx.related) if declared.is_file() else []
        if found:
            add(findings, row["name"], f"service-secrets.yaml: {', '.join(found)}", "remove")
        fixture = live_json(ctx, "actions-secrets.txt")
        names = [line.strip() for line in fixture.splitlines() if line.strip()] if isinstance(fixture, str) else []
        for name in names:
            if name.startswith(ctx.service.replace("-", "_").upper() + "__") or any(related.replace("-", "_").upper() in name for related in ctx.related):
                add(findings, row["name"], f"Actions secret name {name}", "remove")
        return finish(findings, row, "no matching secret names")
    payload = live_json(ctx, {"ghcr": "ghcr.json", "repo": "repo.json", "search": "code-search.json"}[kind])
    if payload is None and kind == "ghcr" and not ctx.offline:
        try:
            payload = [str(item.get("name") or "") for item in gh_json(["api", "users/feocco/packages?package_type=container&per_page=100"])]
        except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError, TypeError):
            add(findings, row["name"], "GHCR package list unavailable; delete needs a packages-scoped token or a manual step", "manual")
            return findings
    if payload is None:
        if kind in {"ghcr", "repo"}:
            return unchecked(row, "offline and no ghcr.json fixture" if kind == "ghcr" else f"feocco/{ctx.service} not checked offline")
        return finish(findings, row, "offline" if kind == "search" else "none")
    if kind == "ghcr":
        for name in payload if isinstance(payload, list) else list((payload or {}).get("packages") or []):
            if any(related == name or str(name).startswith(related) for related in ctx.related):
                add(findings, row["name"], str(name), "delete")
        return finish(findings, row)
    if kind == "repo":
        if isinstance(payload, dict) and payload.get("archived"):
            return finish(findings, row, f"feocco/{ctx.service} archived")
        add(findings, row["name"], f"feocco/{ctx.service} still writable", "archive")
        return findings
    for hit in [str(item) for item in payload] if isinstance(payload, list) else []:
        repo = hit.split(":", 1)[0]
        kept = repo in RETAINED or hit in RETAINED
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
    else:
        updated = drop_list_items(drop_named_blocks(original, ctx.related), r"^\s+- hostname:\s*\S+\s*$", lambda block: not any(f"{rel}.home.feocco.com" in block or rel in block for rel in ctx.related))
    if updated != original:
        path.write_text(updated, encoding="utf-8")

def on_docker_host(ctx: Context) -> bool:
    addrs = [line.split(":", 1)[1].strip() for path in (ctx.repo / "hosts").glob("*/services.yaml") for line in path.read_text().splitlines() if line.strip().startswith("bind_addr:")]
    try:
        out = subprocess.check_output(["ip", "addr", "show"], text=True, stderr=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False
    return any(re.search(rf"inet {re.escape(addr)}([\s/]|$)", out) for addr in addrs if addr)

def found_path(ctx: Context, found: str) -> Path | None:
    raw = found.split(":", 1)[0].strip()
    path = Path(raw)
    if path.is_absolute() and path.exists():
        return path
    for root in (ctx.repo, ctx.runtime, ctx.overlay_root / ctx.host, ctx.secrets_root, ctx.home):
        if (root / raw).exists():
            return root / raw
    return None

def apply(ctx: Context) -> None:
    record = backup(ctx)
    findings = inventory(ctx)
    files = [ctx.repo / path for path in ("services/homelab-monitor/grafana/provisioning/alerting/rules.yml", "service-secrets.yaml", "services/homelab-sre-agent/config/services.yaml", "services/homelab-monitor/prometheus/prometheus.yml", "services/caddy/retired-routes.yaml", "services/homepage/manual-links.yaml")]
    files += [ctx.runtime / path for path in ("services/homelab-sre-agent/config/services.yaml", "services/homelab-monitor/prometheus/prometheus.yml", "services/caddy/Caddyfile", "services/homepage/config/services.yaml")]
    files += list((ctx.repo / "hosts").glob("*/services.yaml"))
    files += [path for finding in findings if (path := found_path(ctx, finding.found)) and path.is_file()]
    for path in dict.fromkeys(files):
        if path.is_file() and path.name not in SKIP_DOCS and "retired-services.yaml" not in path.name:
            edit_file(path, ctx)
    if ctx.keep_data:
        manifest = ctx.repo / "hosts/retired-services.yaml"
        existing = manifest.read_text() if manifest.is_file() else "services:\n"
        if ctx.service not in existing:
            manifest.write_text(existing.rstrip() + f"\n  {ctx.service}:\n    mode: keep-data\n    backup: {ctx.archive_to or ctx.backup_dir}\n    sha256: {record['sha256']}\n    size: {record['size']}\n\n")
    for finding in findings:
        path = found_path(ctx, finding.found) if finding.leftover and finding.action in {"remove", "archive"} else None
        if path is None or (finding.surface == "backup-copies" and path.name == "state.json"):
            continue
        if finding.surface == "runtime-dir" and ctx.keep_data and ctx.archive_to and path.is_dir():
            dest = ctx.archive_to / path.name
            shutil.copytree(path, dest)
        if finding.surface == "host-overlay":
            (ctx.overlay_root / ctx.host / finding.found.split()[0]).unlink(missing_ok=True)
            continue
        if path.is_file() and path.suffix in {".yml", ".yaml", ".md", ".json"} and "services" in path.parts and not related_child(path.parent.name, ctx.related):
            continue
        shutil.rmtree(path) if path.is_dir() else path.unlink(missing_ok=True)
    state = ctx.runtime / "services/homelab-backup/data/state.json"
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

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="homelab-decommission")
    parser.add_argument("service")
    for flag in ("--plan", "--apply", "--verify", "--remove", "--keep-data", "--offline", "--remove-dev-checkouts"):
        parser.add_argument(flag, action="store_true")
    for opt in ("--backup-dir", "--archive-to", "--repo", "--runtime-dir", "--live-dir", "--overlay-root", "--secrets-root", "--home"):
        parser.add_argument(opt, default="")
    parser.add_argument("--host", default="macmini")
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve() if args.repo else Path(__file__).resolve().parent.parent.parent
    runtime = Path(args.runtime_dir).resolve() if args.runtime_dir else Path(os.environ.get("HOMELAB_RUNTIME_DIR") or Path.home() / "homelab-config-runtime")
    ctx = Context(args.service, repo, runtime, args.host, "apply" if args.apply else "verify" if args.verify else "plan", bool(args.keep_data), Path(args.backup_dir).resolve() if args.backup_dir else None, Path(args.archive_to).resolve() if args.archive_to else None, bool(args.offline), Path(args.live_dir).resolve() if args.live_dir else None, Path(args.overlay_root) if args.overlay_root else Path.home() / "homelab-private-config", Path(args.secrets_root) if args.secrets_root else Path.home() / "homelab-box-secrets", Path(args.home).resolve() if args.home else Path.home(), bool(args.remove_dev_checkouts))
    if args.apply:
        related_names(ctx)
        if any(name in catalog.parse_host_services(path) and catalog.parse_host_services(path)[name].get("enabled") is not False for path in (ctx.repo / "hosts").glob("*/services.yaml") for name in ctx.related):
            print(f"{ctx.service} is still enabled on a host; refusing --apply", file=sys.stderr)
            return 2
        if not ctx.offline and not ctx.live_dir and not on_docker_host(ctx):
            raise SystemExit("live --apply runs only on the Docker host; this machine must not execute destructive steps")
        apply(ctx)
        print(f"applied decommission for {ctx.service}")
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
    if leftovers or (missing and not ctx.offline):
        return 1
    print(f"verify: zero traces for {ctx.service}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
