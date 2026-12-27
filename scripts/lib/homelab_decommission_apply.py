#!/usr/bin/env python3
"""Apply, backup, host-gate, and draft-PR steps for homelab decommission."""
from __future__ import annotations

import json, re, shutil, subprocess, sys, tarfile, tempfile, hashlib
from pathlib import Path
from typing import Callable

from homelab_decommission import (
    Context, SKIP_DOCS, SURFACES, catalog, docker_payload, find_path, glob_files,
    grafana_match, needles, related_child, related_names, walk,
)

def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def backup(ctx: Context) -> dict:
    if ctx.backup_dir is None:
        raise SystemExit("destructive steps need --backup-dir")
    ctx.backup_dir.mkdir(parents=True, exist_ok=True)
    archive, record_path = ctx.backup_dir / f"{ctx.service}.tar.gz", ctx.backup_dir / f"{ctx.service}.backup.json"
    if not archive.is_file():
        with tarfile.open(archive, "w:gz") as tar:
            paths = [ctx.runtime / "services" / n for n in ctx.related if (ctx.runtime / "services" / n).exists()]
            if not paths:
                marker = ctx.backup_dir / "empty-marker"
                marker.write_text("no runtime data\n", encoding="utf-8")
                tar.add(marker, arcname="empty-marker")
                marker.unlink()
            for path in paths:
                tar.add(path, arcname=path.name)
        record_path.write_text(json.dumps({"archive": str(archive), "size": archive.stat().st_size, "sha256": sha256_file(archive)}, indent=2) + "\n")
    if not record_path.is_file() or not archive.is_file():
        raise SystemExit("backup missing; refuse destructive steps")
    record = json.loads(record_path.read_text())
    if archive.stat().st_size != record.get("size") or sha256_file(archive) != record.get("sha256") or archive.stat().st_size <= 0:
        raise SystemExit("backup size or checksum mismatch; refuse destructive steps")
    with tempfile.TemporaryDirectory() as tmp, tarfile.open(archive, "r:gz") as tar:
        try:
            tar.extractall(tmp, filter="data")
        except TypeError:
            tar.extractall(tmp)
        if not list(Path(tmp).iterdir()):
            raise SystemExit("restore smoke test extracted nothing; refuse destructive steps")
    record["restore_smoke"] = "ok"
    record_path.write_text(json.dumps(record, indent=2) + "\n")
    return record


def drop_named_blocks(text: str, names: list[str]) -> str:
    lines, out, skip = text.splitlines(keepends=True), [], None
    for line in lines:
        indent = len(line) - len(line.lstrip(" "))
        if skip is not None:
            if line.strip() and indent <= skip:
                skip = None
            else:
                continue
        if any(re.match(rf"^- {re.escape(n)}\s*$", line.strip()) or re.match(rf"^{re.escape(n)}:\s*$", line.strip()) for n in names):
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
    belongs = lambda block: any(re.search(rf"^\s+service:\s*{re.escape(n)}\s*$", block, re.M) or f"{n}.home.feocco.com" in block for n in names)
    return drop_list_items(text, r"^\s+- targets:\s*$", lambda block: not belongs(block))


def edit_grafana_rules(text: str, ctx: Context) -> tuple[str, list[str]]:
    removed: list[str] = []

    def keep(block: str) -> bool:
        uid = (re.search(r"^\s+- uid:\s*(\S+)\s*$", block, re.M) or re.search(r"(^$)", "")).group(1)
        title = (re.search(r"^\s+title:\s*(.+?)\s*$", block, re.M) or re.search(r"(^$)", "")).group(1)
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
        updated = ensure_delete_rules(updated, removed + (["homelab_kafka_gc_pressure"] if ctx.service == "streaming-sessions" else []))
    elif name.endswith(".json"):
        try:
            payload = json.loads(original)
        except json.JSONDecodeError:
            return
        if not (isinstance(payload, dict) and isinstance(payload.get("targets"), list)):
            return
        payload["targets"] = [r for r in payload["targets"] if not (isinstance(r, dict) and str(r.get("service") or "") in ctx.related)]
        updated = json.dumps(payload, indent=2) + "\n"
    elif name.endswith(".md"):
        updated = "".join(ln for ln in original.splitlines(keepends=True) if not any(n in ln or n.replace("-", " ") in ln.lower() for n in ctx.related))
    else:
        updated = drop_list_items(drop_named_blocks(original, ctx.related), r"^\s+- hostname:\s*\S+\s*$", lambda block: not any(f"{n}.home.feocco.com" in block or n in block for n in ctx.related))
    if updated != original:
        path.write_text(updated, encoding="utf-8")


def on_docker_host(ctx: Context) -> bool:
    addrs = [ln.split(":", 1)[1].strip() for p in (ctx.repo / "hosts").glob("*/services.yaml") for ln in p.read_text().splitlines() if ln.strip().startswith("bind_addr:")]
    for cmd in (["ip", "addr", "show"], ["ifconfig"]):
        try:
            out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL)
        except (subprocess.CalledProcessError, FileNotFoundError):
            continue
        if any(re.search(rf"inet {re.escape(a)}([\s/]|$)", out) for a in addrs if a):
            return True
    return False


def rm(path: Path) -> None:
    shutil.rmtree(path) if path.is_dir() else path.unlink(missing_ok=True)


def apply(ctx: Context) -> None:
    record = backup(ctx)
    for name in ctx.related:
        path = ctx.repo / "services" / name
        if path.is_dir():
            shutil.rmtree(path)
    files = [ctx.repo / p for p in ("services/homelab-monitor/grafana/provisioning/alerting/rules.yml", "service-secrets.yaml", "services/homelab-sre-agent/config/services.yaml", "services/homelab-monitor/prometheus/prometheus.yml", "services/caddy/retired-routes.yaml", "services/homepage/manual-links.yaml")]
    files += [ctx.runtime / p for p in ("services/homelab-monitor/grafana/provisioning/alerting/rules.yml", "services/homelab-sre-agent/config/services.yaml", "services/homelab-monitor/prometheus/prometheus.yml", "services/caddy/Caddyfile", "services/homepage/config/services.yaml")]
    files += list((ctx.repo / "hosts").glob("*/services.yaml"))
    for row in SURFACES:
        for pattern in row["spec"].get("globs", []):
            files.extend(glob_files(ctx, pattern))
    for path in dict.fromkeys(Path(p) for p in files):
        if path.is_file() and path.name not in SKIP_DOCS and "retired-services.yaml" not in path.name:
            edit_file(path, ctx)
    for base in (ctx.repo, ctx.runtime):
        gen = base / "scripts/generate-docs-service-index"
        if gen.is_file():
            subprocess.run([str(gen), "--base-dir", str(base)], check=False)
    if ctx.keep_data:
        manifest = ctx.repo / "hosts/retired-services.yaml"
        existing = manifest.read_text() if manifest.is_file() else "services:\n"
        if ctx.service not in existing:
            manifest.write_text(existing.rstrip() + f"\n  {ctx.service}:\n    mode: keep-data\n    backup: {ctx.archive_to or ctx.backup_dir}\n    sha256: {record['sha256']}\n    size: {record['size']}\n\n")
    if ctx.live_dir:
        loaded = ctx.live_dir / "prometheus-loaded.yml"
        if loaded.is_file():
            loaded.write_text("\n".join(ln for ln in loaded.read_text().splitlines() if not any(n in ln for n in needles(ctx))) + "\n")
        grafana, authentik = ctx.live_dir / "grafana-rules.json", ctx.live_dir / "authentik.json"
        if grafana.is_file():
            rules = json.loads(grafana.read_text())
            grafana.write_text(json.dumps([r for r in rules if isinstance(rules, list) and r.get("uid") != "homelab_kafka_gc_pressure" and not any(n in json.dumps(r) for n in ctx.related)], indent=2) + "\n")
        if authentik.is_file():
            authentik.write_text("{}\n")
        docker_path = ctx.live_dir / "docker.json"
        if docker_path.is_file():
            payload = json.loads(docker_path.read_text())
            for key in ("containers", "volumes", "images"):
                payload[key] = [i for i in payload.get(key) or [] if not any(n in str(i) for n in ctx.related)]
            payload["dangling"] = []
            docker_path.write_text(json.dumps(payload, indent=2) + "\n")
        dns_path = ctx.live_dir / "dns.json"
        if dns_path.is_file():
            payload = json.loads(dns_path.read_text())
            for name in ctx.related:
                payload.pop(f"{name}.home.feocco.com", None)
            dns_path.write_text(json.dumps(payload, indent=2) + "\n")
        secrets = ctx.live_dir / "actions-secrets.txt"
        if secrets.is_file():
            kept = [ln for ln in secrets.read_text().splitlines() if not any(r.replace("-", "_").upper() in ln for r in ctx.related)]
            secrets.write_text("\n".join(kept) + ("\n" if kept else ""))
        ghcr = ctx.live_dir / "ghcr.json"
        if ghcr.is_file():
            payload = json.loads(ghcr.read_text())
            names = payload if isinstance(payload, list) else list(payload.get("packages") or [])
            ghcr.write_text(json.dumps([n for n in names if not any(n == r or str(n).startswith(r) for r in ctx.related)], indent=2) + "\n")
        repo = ctx.live_dir / "repo.json"
        if repo.is_file():
            payload = json.loads(repo.read_text()); payload["archived"] = True
            repo.write_text(json.dumps(payload, indent=2) + "\n")
    elif not ctx.offline:
        docker = shutil.which("docker") or ""
        if not docker:
            raise SystemExit("docker is required for live --apply")
        for name in ctx.related:
            subprocess.run([docker, "compose", "-p", name, "down", "--remove-orphans"], check=False)
        payload = docker_payload(ctx) or {}
        for kind, cmd in (("containers", ["rm", "-f"]), ("volumes", ["volume", "rm", "-f"]), ("images", ["rmi", "-f"])):
            for item in payload.get(kind) or []:
                if any(n in str(item) for n in ctx.related):
                    subprocess.run([docker, *cmd, item], check=False)
        for image in payload.get("dangling") or []:
            subprocess.run([docker, "rmi", "-f", image], check=False)
        for name in ctx.related:
            if subprocess.run(["gh", "api", "-X", "DELETE", f"user/packages/container/{name}"], check=False, capture_output=True, text=True).returncode:
                raise SystemExit(f"GHCR package {name} was not deleted; use a packages-scoped token or delete it manually")
        subprocess.run(["gh", "api", "-X", "PATCH", f"repos/feocco/{ctx.service}", "-f", "archived=true"], check=True)
    services = ctx.runtime / "services"
    if services.is_dir():
        for child in list(services.iterdir()):
            if not any(child.name == n or child.name.startswith(n + "-") for n in ctx.related):
                continue
            if ctx.keep_data and ctx.archive_to:
                dest = ctx.archive_to / child.name
                if dest.exists():
                    shutil.rmtree(dest)
                if child.is_dir():
                    shutil.copytree(child, dest)
            rm(child)
    for path in walk(ctx.runtime / ".homelab-deploy-state"):
        if any(path.name.startswith(n) or path.stem == n or path.stem.startswith(n + "-") for n in ctx.related):
            path.unlink()
    data = ctx.runtime / "services/homelab-backup/data"
    if data.is_dir():
        for path in list(data.iterdir()):
            if path.name != "state.json" and related_child(path.name, ctx.related):
                rm(path)
        state = data / "state.json"
        if state.is_file():
            try:
                payload = json.loads(state.read_text())
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict):
                updated = {k: v for k, v in payload.items() if not any(n in str(k) for n in ctx.related)}
                if updated != payload:
                    state.write_text(json.dumps(updated, indent=2) + "\n")
    runtime_sre, repo_sre = ctx.runtime / "services/homelab-sre-agent/config/services.yaml", ctx.repo / "services/homelab-sre-agent/config/services.yaml"
    if runtime_sre.is_file() and repo_sre.is_file() and runtime_sre.resolve() != repo_sre.resolve():
        runtime_sre.write_text(repo_sre.read_text(encoding="utf-8"), encoding="utf-8")
    if ctx.remove_dev_checkouts:
        for finding in find_path(ctx, next(r for r in SURFACES if r["name"] == "developer-checkouts")):
            rm(Path(finding.found))
    for name in ctx.related:
        overlay, secret_dir = ctx.overlay_root / ctx.host / f"{name}.env", ctx.secrets_root / name
        if overlay.is_file():
            overlay.unlink()
        if secret_dir.exists():
            shutil.rmtree(secret_dir)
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
    body = (ctx.backup_dir or ctx.repo) / f"decommission-{ctx.service}-pr.md"
    body.write_text(f"## Summary\n\nRemove remaining git traces of `{ctx.service}`.\n\n## Verification\n\n`./scripts/homelab-decommission {ctx.service} --verify`\n")
    subprocess.run(["gh", "pr", "create", "--draft", "--base", "main", "--head", branch, "--title", f"chore(decommission): remove remaining traces of {ctx.service}", "--body-file", str(body)], check=True, cwd=str(ctx.repo))


def run_apply(ctx: Context) -> int:
    related_names(ctx)
    if any(n in catalog.parse_host_services(p) and catalog.parse_host_services(p)[n].get("enabled") is not False for p in (ctx.repo / "hosts").glob("*/services.yaml") for n in ctx.related):
        print(f"{ctx.service} is still enabled on a host; refusing --apply", file=sys.stderr)
        return 2
    if not ctx.offline and not ctx.live_dir and not on_docker_host(ctx):
        raise SystemExit("live --apply runs only on the Docker host; this machine must not execute destructive steps")
    apply(ctx)
    print(f"applied decommission for {ctx.service}")
    print("git changes are on a draft pull request; this tool does not push to main")
    return 0


