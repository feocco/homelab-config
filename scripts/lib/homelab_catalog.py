#!/usr/bin/env python3
"""Build generated homelab service catalog and Homepage config."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys
import tempfile
import urllib.parse
from typing import Any


def clean_scalar(value: str) -> Any:
    value = value.strip()
    if " #" in value:
        value = value.split(" #", 1)[0].strip()
    value = value.strip('"').strip("'")
    if value.lower() == "true":
        return True
    if value.lower() == "false":
        return False
    if re.fullmatch(r"-?[0-9]+", value):
        return int(value)
    return value


def parse_simple_yaml(path: pathlib.Path) -> dict[str, Any]:
    """Parse flat ops/manifest YAML. Nested keys are illegal and raise."""
    data: dict[str, Any] = {}
    current_list: str | None = None
    if not path.exists():
        return data
    for raw in path.read_text().splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.startswith("  - "):
            if current_list is None:
                raise ValueError(f"List item without list key in {path}: {line}")
            data[current_list].append(clean_scalar(line[4:]))
            continue
        if line.startswith(" "):
            raise ValueError(f"Unsupported nested manifest line in {path}: {line}")
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*):(?:\s*(.*))?$", line)
        if not match:
            raise ValueError(f"Unsupported manifest line in {path}: {line}")
        key, value = match.groups()
        if value == "":
            data[key] = []
            current_list = key
        else:
            data[key] = clean_scalar(value or "")
            current_list = None
    return data


def parse_manual_links(path: pathlib.Path) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    if not path.exists():
        return links
    for raw in path.read_text().splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#") or line == "links:":
            continue
        match = re.match(r"^  - ([A-Za-z_][A-Za-z0-9_]*):\s*(.+)\s*$", line)
        if match:
            current = {match.group(1): str(clean_scalar(match.group(2)))}
            links.append(current)
            continue
        match = re.match(r"^    ([A-Za-z_][A-Za-z0-9_]*):\s*(.+)\s*$", line)
        if match and current is not None:
            current[match.group(1)] = str(clean_scalar(match.group(2)))
    return links


def as_list(mapping: dict[str, Any], single_key: str, list_key: str) -> list[str]:
    values: list[str] = []
    list_value = mapping.get(list_key)
    if isinstance(list_value, list):
        values.extend(str(value) for value in list_value)
    single_value = mapping.get(single_key)
    if single_value not in (None, ""):
        values.append(str(single_value))
    return values


def host_scoped_enabled(mapping: dict[str, Any], key: str, host: str) -> bool:
    if mapping.get(key) is True:
        return True
    if mapping.get(key) is False:
        return False
    values = mapping.get(f"{key}_hosts")
    return isinstance(values, list) and host in [str(value) for value in values]


def host_scoped_value(mapping: dict[str, Any], key: str, host: str) -> str:
    value = mapping.get(f"{key}_{host}")
    if value not in (None, ""):
        return str(value)
    value = mapping.get(key)
    return "" if value in (None, "") else str(value)


def manifest_value(mapping: dict[str, Any], key: str) -> str:
    value = mapping.get(key)
    return "" if value in (None, "") else str(value)


def dashboard_visible(mapping: dict[str, Any]) -> bool:
    value = mapping.get("dashboard_visible")
    if value is True:
        return True
    if value is False:
        return False
    return bool(mapping.get("dashboard_group"))


def parse_host_services(path: pathlib.Path) -> dict[str, dict[str, Any]]:
    services: dict[str, dict[str, Any]] = {}
    in_services = False
    current: str | None = None
    for raw in path.read_text().splitlines():
        line = raw.rstrip()
        if line == "services:":
            in_services = True
            continue
        if not in_services:
            continue
        if line and not line.startswith(" "):
            break
        match = re.match(r"^  ([^:\s][^:]*):\s*$", line)
        if match:
            current = match.group(1)
            services[current] = {"path": "", "enabled": True}
            continue
        if current is None:
            continue
        match = re.match(r"^    path:\s*(.+)\s*$", line)
        if match:
            services[current]["path"] = str(clean_scalar(match.group(1)))
            continue
        match = re.match(r"^    enabled:\s*(.+)\s*$", line)
        if match:
            services[current]["enabled"] = clean_scalar(match.group(1)) is not False
            continue
    return services


def parse_compose(path: pathlib.Path) -> dict[str, list[str]]:
    containers: list[str] = []
    images: list[str] = []
    if not path.exists():
        return {"containers": containers, "images": images}
    current = ""
    in_services = False
    for raw in path.read_text().splitlines():
        line = raw.rstrip()
        if line == "services:":
            in_services = True
            continue
        if not in_services:
            continue
        match = re.match(r"^  ([^:\s][^:]*):\s*$", line)
        if match:
            current = match.group(1)
            containers.append(current)
            continue
        if not current:
            continue
        match = re.match(r"^    image:\s*(.+)\s*$", line)
        if match:
            images.append(str(clean_scalar(match.group(1))))
            continue
        match = re.match(r"^    container_name:\s*(.+)\s*$", line)
        if match:
            containers[-1] = str(clean_scalar(match.group(1)))
    return {
        "containers": sorted(dict.fromkeys(containers)),
        "images": sorted(dict.fromkeys(images)),
    }


def parse_prometheus_services(path: pathlib.Path) -> set[str]:
    services: set[str] = set()
    if not path.exists():
        return services
    for raw in path.read_text().splitlines():
        match = re.match(r"^\s+service:\s*(.+)\s*$", raw.rstrip())
        if match:
            services.add(str(clean_scalar(match.group(1))))
    return services


SRE_POLICY = "services/homelab-sre-agent/config/sre-policy.yaml"
SRE_CATALOG = "services/homelab-sre-agent/config/services.yaml"
COMPOSE_IMAGE_DEFAULT = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*:-(.+)\}$")
PINNED_SRE_IMAGES = frozenset({"postgres:16-alpine", "postgres:17-alpine"})


def _yaml_scalar(value: str) -> Any:
    text = value.strip()
    if not text:
        return ""
    if text[0] in {'"', "'"} and text[-1] == text[0] and len(text) >= 2:
        inner = text[1:-1]
        if text[0] == '"':
            return json.loads(text)
        return inner
    if " #" in text:
        text = text.split(" #", 1)[0].rstrip()
    lowered = text.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if lowered in {"null", "~"}:
        return None
    if re.fullmatch(r"-?[0-9]+", text):
        return int(text)
    return text


def parse_sre_yaml(text: str) -> Any:
    """Parse the nested subset used by sre-policy.yaml.

    Supports mappings, nested mappings, and lists of scalars. That is all
    parse_sre() and sre_services_payload() read from policy.
    """
    lines: list[tuple[int, str]] = []
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if "\t" in raw[:indent]:
            raise ValueError("tabs are not supported in SRE YAML")
        lines.append((indent, raw.strip()))

    def parse_block(index: int, indent: int) -> tuple[Any, int]:
        if index >= len(lines):
            return {}, index
        current_indent, content = lines[index]
        if current_indent < indent:
            return {}, index
        if content.startswith("- "):
            items: list[Any] = []
            while index < len(lines):
                item_indent, item_content = lines[index]
                if item_indent < indent:
                    break
                if item_indent != indent or not item_content.startswith("- "):
                    raise ValueError(f"Unsupported SRE YAML list line: {item_content}")
                items.append(_yaml_scalar(item_content[2:]))
                index += 1
            return items, index

        mapping: dict[str, Any] = {}
        while index < len(lines):
            item_indent, item_content = lines[index]
            if item_indent < indent:
                break
            if item_indent != indent:
                raise ValueError(f"Unsupported SRE YAML indent: {item_content}")
            if item_content.startswith("- "):
                raise ValueError(f"Unexpected SRE YAML list item: {item_content}")
            match = re.match(r"^([^:]+):(.*)$", item_content)
            if not match:
                raise ValueError(f"Unsupported SRE YAML line: {item_content}")
            key = match.group(1).strip()
            rest = match.group(2).strip()
            index += 1
            if rest:
                mapping[key] = _yaml_scalar(rest)
                continue
            if index < len(lines) and lines[index][0] > indent:
                mapping[key], index = parse_block(index, lines[index][0])
            else:
                mapping[key] = {}
        return mapping, index

    if not lines:
        return {}
    payload, index = parse_block(0, lines[0][0])
    if index != len(lines):
        raise ValueError("Unsupported trailing SRE YAML content")
    return payload


def load_yaml(path: pathlib.Path) -> Any:
    if not path.exists():
        return {}
    return parse_sre_yaml(path.read_text())


def parse_sre(path: pathlib.Path) -> dict[str, dict[str, Any]]:
    services: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return services
    payload = load_yaml(path) or {}
    raw_services = payload.get("services") or {}
    if not isinstance(raw_services, dict):
        return services
    for name, raw in raw_services.items():
        raw = raw if isinstance(raw, dict) else {}
        source = raw.get("source") if isinstance(raw.get("source"), dict) else {}
        sre = raw.get("sre") if isinstance(raw.get("sre"), dict) else {}
        services[str(name)] = {
            "source_repo": str(source.get("repo") or ""),
            "sre_enabled": sre.get("enabled") is True,
        }
    return services


def service_manifests(base_dir: pathlib.Path) -> dict[str, dict[str, Any]]:
    manifests: dict[str, dict[str, Any]] = {}
    for path in sorted((base_dir / "services").glob("*/ops.yaml")):
        manifest = parse_simple_yaml(path)
        service = str(manifest.get("service") or path.parent.name)
        manifests[service] = manifest
    return manifests


def host_names(base_dir: pathlib.Path) -> list[str]:
    return sorted(path.name for path in (base_dir / "hosts").iterdir() if path.is_dir())


def display_name(service: str) -> str:
    """Fallback only. Preferred display names live in ops.yaml dashboard_name."""
    return service.replace("-", " ").title()


def build_catalog(base_dir: pathlib.Path) -> dict[str, Any]:
    manifests = service_manifests(base_dir)
    monitored = parse_prometheus_services(base_dir / "services/homelab-monitor/prometheus/prometheus.yml")
    sre = parse_sre(base_dir / SRE_POLICY)
    rows: list[dict[str, Any]] = []

    for host in host_names(base_dir):
        services_file = base_dir / "hosts" / host / "services.yaml"
        if not services_file.exists():
            continue
        for service, entry in parse_host_services(services_file).items():
            path = str(entry.get("path") or f"services/{service}")
            manifest = manifests.get(service, {})
            compose = parse_compose(base_dir / path / "docker-compose.yml")
            images = as_list(manifest, "image", "images") or compose["images"]
            containers = as_list(manifest, "container", "containers") or compose["containers"]
            source_repo = str(manifest.get("source_repo") or sre.get(service, {}).get("source_repo") or "")
            http_port = manifest.get("http_port")
            homepage_url = homepage_url_for(service, host, manifest)
            monitoring = host_scoped_enabled(manifest, "monitoring", host) or service in monitored
            sre_enabled = host_scoped_enabled(manifest, "sre", host) or bool(sre.get(service, {}).get("sre_enabled"))
            dashboard_url = manifest_value(manifest, "dashboard_url")
            docs_path = manifest_value(manifest, "docs_path")
            rows.append(
                {
                    "service": service,
                    "name": manifest_value(manifest, "dashboard_name") or display_name(service),
                    "dashboard_name": manifest_value(manifest, "dashboard_name") or display_name(service),
                    "dashboard_group": manifest_value(manifest, "dashboard_group"),
                    "dashboard_description": manifest_value(manifest, "dashboard_description"),
                    "dashboard_icon": manifest_value(manifest, "dashboard_icon"),
                    "dashboard_url": dashboard_url,
                    "docs_path": docs_path,
                    "docs_url": service_docs_url(service, host, manifest),
                    "openapi_path": manifest_value(manifest, "openapi_path"),
                    "api_framework": manifest_value(manifest, "api_framework"),
                    "dashboard_visible": dashboard_visible(manifest),
                    "host": host,
                    "enabled": bool(entry.get("enabled", True)),
                    "path": path,
                    "kind": str(manifest.get("kind") or ""),
                    "source_repo": source_repo,
                    "images": images,
                    "containers": containers,
                    "http_port": http_port,
                    "health_path": str(manifest.get("health_path") or ""),
                    "homepage_url": homepage_url,
                    "route_hostname": manifest_value(manifest, "route_hostname"),
                    "route_auth": manifest_value(manifest, "route_auth"),
                    "route_https": manifest.get("route_https") is True,
                    "route_dns": manifest_value(manifest, "route_dns"),
                    "route_target_port": manifest.get("route_target_port"),
                    "route_tailscale_service": manifest_value(manifest, "route_tailscale_service"),
                    "monitoring": monitoring,
                    "monitored": monitoring,
                    "sre_metadata": service in sre,
                    "sre_enabled": sre_enabled,
                    "tailnet": host_scoped_enabled(manifest, "tailnet", host),
                    "live_base_url": host_scoped_value(manifest, "live_base_url", host),
                }
            )

    rows.sort(key=lambda row: (row["host"], row["service"]))
    return {
        "schema": "homelab-catalog.v1",
        "generated_by": "scripts/generate-service-catalog",
        "services": rows,
    }


def homepage_url_for(service: str, host: str, manifest: dict[str, Any]) -> str:
    # URLs derive only from declared intent (route_* / live_base_url), never
    # from the generated Caddyfile: generated output must not feed the catalog.
    route_hostname = manifest_value(manifest, "route_hostname")
    route_hosts = manifest.get("route_hosts")
    route_applies = not isinstance(route_hosts, list) or host in [str(value) for value in route_hosts]
    if route_hostname and route_applies:
        scheme = "https" if manifest.get("route_https") is True else "http"
        return f"{scheme}://{route_hostname.rstrip('/')}/"
    if service == "homepage":
        return "http://home.arpa/"
    live = host_scoped_value(manifest, "live_base_url", host)
    if live:
        return live.rstrip("/") + "/"
    return ""


def append_url_path(base_url: str, path: str) -> str:
    normalized_path = path if path.startswith("/") else f"/{path}"
    return base_url.rstrip("/") + normalized_path


_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def peer_health_base(url: str) -> str:
    """Base a checker on another host can open.

    Smoke Signal runs on nasfeo. A loopback live_base_url is the Mac's own
    address, so from nasfeo it is the NAS. Drop it.
    """
    if not url:
        return ""
    host = urllib.parse.urlparse(url).hostname
    if host in _LOOPBACK_HOSTS:
        return ""
    return url


def health_url_for(row: dict[str, Any]) -> str:
    health_path = str(row.get("health_path") or "")
    if not health_path:
        return ""
    base_url = peer_health_base(str(row.get("homepage_url") or row.get("live_base_url") or ""))
    if not base_url:
        # A tailnet hostname:port is reachable only when ops.yaml says so.
        # Inventing one for tailnet: false points at a loopback bind.
        port = row.get("http_port")
        if row.get("host") == "macmini" and row.get("tailnet") is True and isinstance(port, int):
            base_url = f"http://maclabs-mac-mini.taildf3445.ts.net:{port}"
    if not base_url:
        return ""
    return append_url_path(base_url, health_path)


def ops_monitored_rows(base_dir: pathlib.Path) -> list[dict[str, Any]]:
    """Enabled rows whose ops.yaml monitoring field is on for that host.

    The catalog row flag `monitoring` is also true when Prometheus already
    lists the service. Probe and restart proof lists follow the ops.yaml
    field only, so they do not copy the Prometheus file back onto itself.
    """
    manifests = service_manifests(base_dir)
    selected: list[dict[str, Any]] = []
    for row in build_catalog(base_dir)["services"]:
        if row.get("enabled") is not True:
            continue
        manifest = manifests.get(str(row["service"]), {})
        if host_scoped_enabled(manifest, "monitoring", str(row["host"])):
            selected.append(row)
    return selected


def blackbox_target_url(row: dict[str, Any]) -> str:
    """Mac mini blackbox URL from http_port and health_path.

    Prometheus reaches Mac services through host.docker.internal. Other
    hosts are not derived here: their probes use bind addresses and paths
    that ops.yaml monitoring and health fields do not carry.
    """
    health = str(row.get("health_path") or "")
    port = row.get("http_port")
    if not health or not isinstance(port, int) or row.get("host") != "macmini":
        return ""
    if not health.startswith("/"):
        health = f"/{health}"
    return f"http://host.docker.internal:{port}{health}"


def declared_blackbox_targets(base_dir: pathlib.Path) -> list[tuple[str, str, str]]:
    targets: list[tuple[str, str, str]] = []
    for row in ops_monitored_rows(base_dir):
        url = blackbox_target_url(row)
        if not url:
            continue
        targets.append((str(row["service"]), str(row["host"]), url))
    return targets


def monitor_proof_queries(base_dir: pathlib.Path) -> list[str]:
    """PromQL for the Mac mini monitor-health check, from ops.yaml."""
    queries: list[str] = []
    seen: set[str] = set()
    for row in ops_monitored_rows(base_dir):
        if row.get("host") != "macmini":
            continue
        if blackbox_target_url(row):
            query = f'probe_success{{job="blackbox-http",service="{row["service"]}"}}'
            if query not in seen:
                queries.append(query)
                seen.add(query)
        for container in row.get("containers") or []:
            query = f'homelab_docker_container_start_time_seconds{{name="{container}"}}'
            if query not in seen:
                queries.append(query)
                seen.add(query)
    return queries


def restart_alert_containers(base_dir: pathlib.Path) -> list[str]:
    """Containers in the Grafana restart alert.

    Ops-monitored Mac mini containers, plus homelab-monitor's own containers.
    The monitor's ops.yaml monitoring field is false; the alert still names
    the stack that emits the metric.
    """
    names: list[str] = []
    seen: set[str] = set()

    def add(container: str) -> None:
        if container not in seen:
            seen.add(container)
            names.append(container)

    for row in ops_monitored_rows(base_dir):
        if row.get("host") != "macmini":
            continue
        for container in row.get("containers") or []:
            add(str(container))
    for row in build_catalog(base_dir)["services"]:
        if (
            row.get("service") == "homelab-monitor"
            and row.get("host") == "macmini"
            and row.get("enabled") is True
        ):
            for container in row.get("containers") or []:
                add(str(container))
    return names


def service_docs_url(service: str, host: str, manifest: dict[str, Any]) -> str:
    docs_path = manifest_value(manifest, "docs_path")
    if not docs_path:
        return ""
    homepage_url = homepage_url_for(service, host, manifest)
    if homepage_url:
        return append_url_path(homepage_url, docs_path)
    live = host_scoped_value(manifest, "live_base_url", host)
    if live:
        return append_url_path(live, docs_path)
    return ""


def route_entries(base_dir: pathlib.Path, host: str | None = None) -> list[dict[str, Any]]:
    manifests = service_manifests(base_dir)
    entries: list[dict[str, Any]] = []
    for current_host in host_names(base_dir):
        if host and current_host != host:
            continue
        services_file = base_dir / "hosts" / current_host / "services.yaml"
        if not services_file.exists():
            continue
        for service, entry in parse_host_services(services_file).items():
            if entry.get("enabled") is False:
                continue
            manifest = manifests.get(service, {})
            hostname = manifest_value(manifest, "route_hostname")
            if not hostname:
                continue
            route_hosts = manifest.get("route_hosts")
            if isinstance(route_hosts, list) and current_host not in [str(value) for value in route_hosts]:
                continue
            target_port = manifest.get("route_target_port") or manifest.get("http_port")
            extra_hostnames = manifest.get("route_extra_hostnames")
            extra = [str(value) for value in extra_hostnames if str(value)] if isinstance(extra_hostnames, list) else []
            for route_name in [hostname, *extra]:
                entries.append(
                    {
                        "service": service,
                        "host": current_host,
                        "hostname": route_name,
                        "target_port": target_port,
                        "https": manifest.get("route_https") is True,
                        "dns": manifest_value(manifest, "route_dns"),
                        "aliases": (
                            [str(value) for value in manifest.get("route_aliases", []) if str(value)]
                            if route_name == hostname
                            else []
                        ),
                        "redirect_to": manifest_value(manifest, "route_redirect_to"),
                        "tailscale_service": manifest_value(manifest, "route_tailscale_service"),
                        "auth": manifest_value(manifest, "route_auth"),
                        "auth_bypass_paths": [
                            str(value) for value in manifest.get("route_auth_bypass_paths", []) or [] if str(value)
                        ]
                        if isinstance(manifest.get("route_auth_bypass_paths"), list)
                        else [],
                        "proxy_secret_env": manifest_value(manifest, "route_proxy_secret_env"),
                    }
                )
    return sorted(entries, key=lambda row: (str(row["hostname"]), str(row["service"])))


def caddy_retired_redirects(base_dir: pathlib.Path) -> list[dict[str, str]]:
    path = base_dir / "services" / "caddy" / "retired-routes.yaml"
    if not path.exists():
        return []
    redirects: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for raw in path.read_text().splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item_match = re.match(r"^  - hostname:\s*(.+)\s*$", line)
        if item_match:
            current = {"hostname": str(clean_scalar(item_match.group(1)))}
            redirects.append(current)
            continue
        if current is None:
            continue
        field_match = re.match(r"^    ([A-Za-z_][A-Za-z0-9_]*):\s*(.+)\s*$", line)
        if field_match:
            key, value = field_match.groups()
            current[key] = str(clean_scalar(value))
    return [item for item in redirects if item.get("hostname") and item.get("to")]


AUTHENTIK_OUTPOST = "host.docker.internal:9000"
AUTHENTIK_IDENTITY_HEADERS = (
    "X-Authentik-Username",
    "X-Authentik-Groups",
    "X-Authentik-Email",
    "X-Authentik-Name",
    "X-Authentik-Uid",
)
# Proof for the app that a request came through Caddy's authenticated handle,
# not straight to its port (HL-SEC-011). Caddy sets it from its environment.
PROXY_AUTH_HEADER = "X-Homelab-Proxy-Auth"


# Sent on every route that carries Authentik credentials (forward auth and the
# IdP itself), so a browser or bot never falls back to plain HTTP. No
# includeSubDomains or preload: those would pin every *.home name at once.
HSTS_HEADER = 'header Strict-Transport-Security "max-age=31536000"'


def authentik_forward_auth_block(target_port: Any, bypass_paths: list[str], proxy_secret_env: str = "") -> str:
    """Caddy directives for the Authentik embedded outpost (forward auth).

    Client-supplied identity headers are always stripped first, so the app only
    ever sees X-Authentik-* values that Authentik itself returned. Bypass paths
    (bearer-token APIs and health checks) skip forward auth but still lose the
    identity headers. After forward auth succeeds, the caller's Authorization
    header (a service account's app password) is dropped so the app never
    receives it; bypass paths keep it because their apps check bearer tokens.

    Client copies of the proxy-auth header are stripped too. With
    proxy_secret_env set, only the authenticated handle adds it, from Caddy's
    environment, after forward_auth succeeds (request_header runs after
    forward_auth in Caddy's directive order).
    """
    upstream = f"reverse_proxy host.docker.internal:{target_port}"
    lines = [f"\t{HSTS_HEADER}"]
    lines += [f"\trequest_header -{header}" for header in (*AUTHENTIK_IDENTITY_HEADERS, PROXY_AUTH_HEADER)]
    if bypass_paths:
        lines += [
            f"\t@idp_bypass path {' '.join(bypass_paths)}",
            "\thandle @idp_bypass {",
            f"\t\t{upstream}",
            "\t}",
        ]
    lines += [
        "\thandle /outpost.goauthentik.io/* {",
        f"\t\treverse_proxy {AUTHENTIK_OUTPOST}",
        "\t}",
        "\thandle {",
        f"\t\tforward_auth {AUTHENTIK_OUTPOST} {{",
        "\t\t\turi /outpost.goauthentik.io/auth/caddy",
        f"\t\t\tcopy_headers {' '.join(AUTHENTIK_IDENTITY_HEADERS)}",
        "\t\t\ttrusted_proxies private_ranges",
        # Pin the auth host to the real request Host. Under OrbStack the peer
        # is a private address, so without this Caddy would keep a client
        # X-Forwarded-Host and Authentik would pick that app (NV-1 / HL-SEC-014
        # sibling). Mealie and other non-forward_auth routes are untouched.
        "\t\t\theader_up X-Forwarded-Host {host}",
        "\t\t}",
        "\t\trequest_header -Authorization",
        *([f"\t\trequest_header {PROXY_AUTH_HEADER} {{env.{proxy_secret_env}}}"] if proxy_secret_env else []),
        f"\t\t{upstream}",
        "\t}",
    ]
    return "\n".join(lines)


# Capability links carry a secret in the path. Caddy's default logger includes
# request>uri on error entries, and Authentik's forward-auth redirect carries
# the original URL percent-encoded in rd= on /outpost.goauthentik.io/* paths.
# So match the link segment anywhere in the URI, raw or encoded, and drop the
# Referer header, which can carry the same URL.
CADDY_REDACTED_LINK_SEGMENTS = ("listen",)
CADDY_LOG_REDACTION = [
    "\tlog default {",
    "\t\tformat filter {",
    "\t\t\twrap json",
    *(
        f'\t\t\trequest>uri regexp "(?i){segment}(/|%2F|%252F)[A-Za-z0-9_-]+" "{segment}${{1}}REDACTED"'
        for segment in CADDY_REDACTED_LINK_SEGMENTS
    ),
    "\t\t\trequest>headers>Referer delete",
    f"\t\t\trequest>headers>{PROXY_AUTH_HEADER} delete",
    "\t\t}",
    "\t}",
]


def caddy_config(base_dir: pathlib.Path, host: str | None = None) -> str:
    entries = route_entries(base_dir, host)
    entry_hostnames = {str(entry["hostname"]) for entry in entries}
    lines = [
        "{",
        "\temail {$CADDY_ACME_EMAIL}",
        *CADDY_LOG_REDACTION,
        "}",
        "",
        "*.{$CADDY_HOME_DOMAIN} {",
        "\ttls {",
        "\t\tdns cloudflare {env.CLOUDFLARE_API_TOKEN}",
        "\t}",
        "\trespond \"No homelab route configured for {host}\" 404",
        "}",
        "",
    ]
    for entry in entries:
        hostname = str(entry["hostname"])
        target_port = entry["target_port"]
        redirect_to = str(entry.get("redirect_to") or "")
        if redirect_to:
            route_action = f"\tredir {redirect_to.rstrip('/')}{{uri}} 308"
        elif entry.get("auth") == "authentik_forward_auth":
            route_action = authentik_forward_auth_block(
                target_port,
                entry.get("auth_bypass_paths") or [],
                str(entry.get("proxy_secret_env") or ""),
            )
        elif entry.get("auth") == "idp":
            route_action = f"\t{HSTS_HEADER}\n\treverse_proxy host.docker.internal:{target_port}"
        else:
            route_action = f"\treverse_proxy host.docker.internal:{target_port}"
        lines.extend(
            [
                f"{hostname} {{",
                "\ttls {",
                "\t\tdns cloudflare {env.CLOUDFLARE_API_TOKEN}",
                "\t}",
                route_action,
                "}",
                "",
            ]
        )
        for alias in entry["aliases"]:
            lines.extend(
                [
                    f"http://{alias} {{",
                    f"\tredir {redirect_to.rstrip('/') if redirect_to else f'https://{hostname}'}{{uri}} 308",
                    "}",
                    "",
                ]
            )
    for redirect in caddy_retired_redirects(base_dir):
        hostname = redirect["hostname"]
        if hostname in entry_hostnames:
            continue
        target = redirect["to"].rstrip("/")
        lines.extend(
            [
                f"{hostname} {{",
                "\ttls {",
                "\t\tdns cloudflare {env.CLOUDFLARE_API_TOKEN}",
                "\t}",
                f"\tredir {target}{{uri}} 308",
                "}",
                "",
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


def yaml_scalar(value: Any) -> str:
    text = str(value)
    if text == "":
        return "''"
    if re.fullmatch(r"[A-Za-z0-9_./:@-]+", text):
        return text
    return json.dumps(text)


def homepage_site_monitor(row: dict[str, Any]) -> str:
    port = row.get("http_port")
    health_path = str(row.get("health_path") or "")
    if row.get("host") != "macmini" or row.get("enabled") is not True:
        return ""
    if not isinstance(port, int) or not health_path:
        return ""
    path = health_path if health_path.startswith("/") else f"/{health_path}"
    return f"http://host.docker.internal:{port}{path}"


def homepage_icon(icon: str) -> str:
    """Map a catalog icon name to a same-origin Homepage path.

    Homepage v1.13.2 loads bare names such as github.png from
    cdn.jsdelivr.net/gh/homarr-labs/dashboard-icons. That repo is over 1 GB,
    past jsDelivr's 50 MB package limit, so the CDN often returns 403 and the
    tile shows a broken image. Icons are vendored under
    services/homepage/icons/ and served from /icons/.
    """
    value = (icon or "").strip()
    if not value:
        return ""
    if value.startswith(("http://", "https://", "/")):
        return value
    if value.startswith(("mdi-", "si-")) and "." not in value:
        return f"/icons/{value}.svg"
    return f"/icons/{value}"


def homepage_item(name: str, href: str, description: str, icon: str, site_monitor: str = "") -> list[str]:
    lines = [f"    - {yaml_scalar(name)}:"]
    lines.append(f"        href: {yaml_scalar(href)}")
    if description:
        lines.append(f"        description: {yaml_scalar(description)}")
    local_icon = homepage_icon(icon)
    if local_icon:
        lines.append(f"        icon: {yaml_scalar(local_icon)}")
    if site_monitor:
        lines.append(f"        siteMonitor: {yaml_scalar(site_monitor)}")
    return lines


GROUP_ORDER = [
    "Daily Ops",
    "Infrastructure",
    "Sources of Truth",
    "Remote Access",
    "Runtime Services",
    "Monitoring & Cost",
    "Cloud & External",
    "Disabled / Legacy",
]


def homepage_services(catalog: dict[str, Any], manual_links: list[dict[str, str]]) -> str:
    rows = catalog["services"]
    grouped: dict[str, list[list[str]]] = {group: [] for group in GROUP_ORDER}
    lines: list[str] = []

    def group(title: str, items: list[list[str]]) -> None:
        if not items:
            return
        lines.append(f"- {title}:")
        for item in items:
            lines.extend(item)
        lines.append("")

    for link in manual_links:
        target_group = link.get("group") or "Cloud & External"
        grouped.setdefault(target_group, [])
        grouped[target_group].append(
            homepage_item(
                link.get("name", ""),
                link.get("href", ""),
                link.get("description", ""),
                link.get("icon", ""),
            )
        )

    seen_services: set[str] = set()
    for row in rows:
        if not row["dashboard_visible"] or row["service"] in seen_services:
            continue
        if not row["enabled"] and row["dashboard_group"] != "Disabled / Legacy":
            continue
        seen_services.add(row["service"])
        href = (
            row["dashboard_url"]
            or row["docs_url"]
            or row["homepage_url"]
            or row["live_base_url"]
            or (f"https://github.com/{row['source_repo']}" if row["source_repo"] else "")
        )
        if not href:
            continue
        target_group = row["dashboard_group"] or "Runtime Services"
        grouped.setdefault(target_group, [])
        grouped[target_group].append(
            homepage_item(
                row["dashboard_name"],
                href,
                row["dashboard_description"],
                row["dashboard_icon"],
                homepage_site_monitor(row),
            )
        )

    for title in GROUP_ORDER:
        group(title, grouped.get(title, []))

    return "\n".join(lines).rstrip() + "\n"


def homepage_settings() -> str:
    # Remote Access is a real service group; keep it in the layout so it gets
    # the same row styling and a category icon as the other sections.
    groups = [
        ("Daily Ops", 4, "mdi-home"),
        ("Infrastructure", 5, "mdi-server"),
        ("Sources of Truth", 4, "mdi-bookshelf"),
        ("Remote Access", 4, "mdi-remote-desktop"),
        ("Runtime Services", 4, "mdi-application-cog"),
        ("Monitoring & Cost", 3, "mdi-chart-line"),
        ("Cloud & External", 5, "mdi-cloud-outline"),
        ("Disabled / Legacy", 3, "mdi-archive"),
        ("Repositories", None, "github.png"),
    ]
    lines = [
        "---",
        "title: Homelab",
        "description: Generated from homelab-config",
        "statusStyle: dot",
        "quicklaunch:",
        "  searchDescriptions: true",
        "  hideInternetSearch: true",
        "layout:",
    ]
    for name, columns, icon in groups:
        lines.append(f"  {name}:")
        if columns is not None:
            lines.append("    style: row")
            lines.append(f"    columns: {columns}")
        lines.append(f"    icon: {homepage_icon(icon)}")
    return "\n".join(lines) + "\n"


def homepage_bookmarks() -> str:
    return f"""---
- Repositories:
    - homelab-config:
        - abbr: HC
          href: https://github.com/feocco/homelab-config
          icon: {homepage_icon("github.png")}
    - Actions:
        - abbr: GA
          href: https://github.com/feocco/homelab-config/actions
          icon: {homepage_icon("si-githubactions")}
"""


def homepage_widgets() -> str:
    return "---\n"


def copy_homepage_custom_assets(base_dir: pathlib.Path, output_dir: pathlib.Path) -> None:
    source_dir = base_dir / "services/homepage"
    for name in ("custom.js", "custom.css"):
        source = source_dir / name
        if not source.is_file():
            raise FileNotFoundError(f"Missing Homepage custom asset: {source}")
        (output_dir / name).write_text(source.read_text())


def write_homepage_config(base_dir: pathlib.Path, output_dir: pathlib.Path) -> None:
    catalog = build_catalog(base_dir)
    manual_links = parse_manual_links(base_dir / "services/homepage/manual-links.yaml")
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "service-catalog.json").write_text(json.dumps(catalog, indent=2, sort_keys=True) + "\n")
    (output_dir / "settings.yaml").write_text(homepage_settings())
    (output_dir / "services.yaml").write_text(homepage_services(catalog, manual_links))
    (output_dir / "bookmarks.yaml").write_text(homepage_bookmarks())
    (output_dir / "widgets.yaml").write_text(homepage_widgets())
    copy_homepage_custom_assets(base_dir, output_dir)


def smoke_signal_target(name: str, url: str, service: str) -> dict[str, str]:
    return {
        "name": name,
        "url": url,
        "service": service,
    }


def smoke_signal_config(catalog: dict[str, Any]) -> dict[str, Any]:
    rows = [
        row
        for row in catalog["services"]
        if row["host"] == "macmini" and row["enabled"] is True
    ]
    by_service = {str(row["service"]): row for row in rows}
    critical_services = [
        ("Grafana", "homelab-monitor"),
        ("Homepage", "homepage"),
        ("homelab-functions", "homelab-functions"),
    ]
    critical_canaries: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for name, service in critical_services:
        row = by_service.get(service)
        if not row:
            continue
        url = health_url_for(row)
        if url and url not in seen_urls:
            critical_canaries.append(smoke_signal_target(name, url, service))
            seen_urls.add(url)

    runtime_services: list[dict[str, str]] = []
    for row in sorted(rows, key=lambda item: str(item["service"])):
        if row["service"] in {"caddy", "homelab-monitor", "homepage"}:
            continue
        if row["kind"] not in {"app", "multi-container"}:
            continue
        if row["monitored"] is not True:
            continue
        url = health_url_for(row)
        if not url or url in seen_urls:
            continue
        runtime_services.append(smoke_signal_target(str(row["dashboard_name"] or row["service"]), url, str(row["service"])))
        seen_urls.add(url)

    return {
        "schema": "homelab-smoke-signal-targets.v1",
        "critical_canary_failures": 3,
        "runtime_failure_ratio": 0.5,
        "critical_canaries": critical_canaries,
        "runtime_services": runtime_services,
    }


def write_smoke_signal_config(base_dir: pathlib.Path, output_dir: pathlib.Path) -> None:
    config = smoke_signal_config(build_catalog(base_dir))
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "smoke-signal-targets.json").write_text(json.dumps(config, indent=2, sort_keys=True) + "\n")


def table_text(rows: list[dict[str, Any]]) -> str:
    columns = [
        "service",
        "host",
        "enabled",
        "path",
        "containers",
        "images",
        "monitored",
        "sre_metadata",
        "sre_enabled",
        "source_repo",
    ]

    def text(value: Any) -> str:
        if isinstance(value, bool):
            return "yes" if value else "no"
        if isinstance(value, list):
            return ",".join(str(item) for item in value)
        return str(value)

    widths = {
        column: max(len(column), *(len(text(row[column])) for row in rows))
        for column in columns
    }
    lines = [
        "  ".join(column.ljust(widths[column]) for column in columns),
        "  ".join("-" * widths[column] for column in columns),
    ]
    for row in rows:
        lines.append("  ".join(text(row[column]).ljust(widths[column]) for column in columns))
    return "\n".join(lines) + "\n"


def list_rows(catalog: dict[str, Any], host: str) -> list[dict[str, Any]]:
    rows = catalog["services"]
    if host != "all":
        rows = [row for row in rows if row["host"] == host]
    return [
        {
            "service": row["service"],
            "host": row["host"],
            "enabled": row["enabled"],
            "path": row["path"],
            "containers": row["containers"],
            "images": row["images"],
            "monitored": row["monitored"],
            "sre_metadata": row["sre_metadata"],
            "sre_enabled": row["sre_enabled"],
            "source_repo": row["source_repo"],
        }
        for row in rows
    ]


def main_list(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-dir", default=str(pathlib.Path(__file__).resolve().parents[2]))
    parser.add_argument("--host", choices=["all", "macmini", "nasfeo"], default="all")
    parser.add_argument("--format", choices=["table", "json"], default="table")
    args = parser.parse_args(argv)

    rows = list_rows(build_catalog(pathlib.Path(args.base_dir)), args.host)
    if args.format == "json":
        print(json.dumps(rows, indent=2, sort_keys=True))
    else:
        print(table_text(rows), end="")
    return 0


def main_catalog(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-dir", default=str(pathlib.Path(__file__).resolve().parents[2]))
    parser.add_argument("--format", choices=["json"], default="json")
    parser.add_argument("--output")
    args = parser.parse_args(argv)

    base_dir = pathlib.Path(args.base_dir)
    catalog = build_catalog(base_dir)
    payload = json.dumps(catalog, indent=2, sort_keys=True) + "\n"
    if args.output:
        path = pathlib.Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(payload)
    else:
        print(payload, end="")
    return 0


def main_homepage(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-dir", default=str(pathlib.Path(__file__).resolve().parents[2]))
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    write_homepage_config(pathlib.Path(args.base_dir), pathlib.Path(args.output))
    return 0


def main_smoke_signal(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-dir", default=str(pathlib.Path(__file__).resolve().parents[2]))
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    write_smoke_signal_config(pathlib.Path(args.base_dir), pathlib.Path(args.output))
    return 0


def main_caddy(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-dir", default=str(pathlib.Path(__file__).resolve().parents[2]))
    parser.add_argument("--host", default=None)
    parser.add_argument("--output", default="-")
    args = parser.parse_args(argv)

    payload = caddy_config(pathlib.Path(args.base_dir), args.host)
    if args.output == "-":
        print(payload, end="")
    else:
        output = pathlib.Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(payload)
    return 0


def resolve_compose_image(raw: str) -> str:
    match = COMPOSE_IMAGE_DEFAULT.fullmatch(raw.strip().strip("'\""))
    image = match.group(1).strip() if match else raw.strip().strip("'\"")
    return image.split("@", 1)[0]


def sre_image_pattern(raw: str) -> str:
    image = resolve_compose_image(raw)
    if image in PINNED_SRE_IMAGES or re.fullmatch(r".+:[0-9a-f]{40}", image):
        return image
    name = image.rsplit("/", 1)[-1]
    if ":" not in name:
        return f"{image}*"
    return f"{image.rsplit(':', 1)[0]}:*"


def compose_sre_runtime(path: pathlib.Path) -> tuple[list[str], list[str]]:
    """Read Compose container and image order without a YAML library.

    parse_compose() sorts names; the SRE catalog keeps Compose file order.
    """
    containers: list[str] = []
    images: list[str] = []
    if not path.exists():
        return containers, images
    current = ""
    pending_image = ""
    in_services = False

    def flush() -> None:
        nonlocal pending_image
        if current:
            containers.append(current)
            if pending_image:
                pattern = sre_image_pattern(pending_image)
                if pattern not in images:
                    images.append(pattern)
        pending_image = ""

    for raw in path.read_text().splitlines():
        line = raw.rstrip()
        if line == "services:":
            in_services = True
            continue
        if not in_services:
            continue
        if line and not line.startswith(" ") and not line.startswith("#"):
            break
        match = re.match(r"^  ([^:\s][^:]*):\s*$", line)
        if match:
            flush()
            current = match.group(1)
            continue
        if not current:
            continue
        match = re.match(r"^    image:\s*(.+)\s*$", line)
        if match:
            pending_image = str(clean_scalar(match.group(1)))
            continue
        match = re.match(r"^    container_name:\s*(.+)\s*$", line)
        if match:
            current = str(clean_scalar(match.group(1)))
    flush()
    return containers, images


def sre_services_payload(base_dir: pathlib.Path) -> dict[str, Any]:
    policy = load_yaml(base_dir / SRE_POLICY) or {}
    defaults = policy.get("defaults") if isinstance(policy.get("defaults"), dict) else {}
    manifests = service_manifests(base_dir)
    services: dict[str, Any] = {}
    for name, raw in (policy.get("services") or {}).items():
        raw = raw if isinstance(raw, dict) else {}
        manifest = manifests.get(str(name), {})
        path = str(manifest.get("path") or f"services/{name}")
        containers, images = compose_sre_runtime(base_dir / path / "docker-compose.yml")
        source = raw.get("source") if isinstance(raw.get("source"), dict) else {}
        sre_policy = raw.get("sre") if isinstance(raw.get("sre"), dict) else {}
        source_repo = str(source.get("repo") or manifest.get("source_repo") or defaults.get("issue_repo") or "feocco/homelab-config")
        entry: dict[str, Any] = {
            "containers": list(raw.get("containers") or containers),
            "images": list(raw.get("images") or images),
            "source": {"repo": source_repo},
            "deploy": {"path": path},
            "runbook_url": f"https://github.com/feocco/homelab-config/tree/main/{path}",
            "labels": list(raw.get("labels") or ["homelab-sre", str(name)]),
            "sre": {
                "enabled": manifest.get("sre") is True,
                "autofix": sre_policy.get("autofix") is True,
            },
        }
        if raw.get("issue_repo"):
            entry["issue_repo"] = str(raw["issue_repo"])
        if "repo_daily_limit" in sre_policy:
            entry["sre"]["repo_daily_limit"] = sre_policy["repo_daily_limit"]
        services[str(name)] = entry
    return {
        "defaults": {
            "issue_repo": str(defaults.get("issue_repo") or "feocco/homelab-config"),
            "deploy_repo": str(defaults.get("deploy_repo") or "feocco/homelab-config"),
        },
        "services": services,
    }


def dump_sre_yaml(value: Any, indent: int = 0) -> list[str]:
    prefix = " " * indent
    if isinstance(value, dict):
        lines: list[str] = []
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                lines.append(f"{prefix}{key}:")
                lines.extend(dump_sre_yaml(item, indent + 2))
            elif isinstance(item, bool):
                lines.append(f"{prefix}{key}: {'true' if item else 'false'}")
            elif isinstance(item, int):
                lines.append(f"{prefix}{key}: {item}")
            elif item is None:
                lines.append(f"{prefix}{key}:")
            else:
                lines.append(f"{prefix}{key}: {yaml_scalar(item)}")
        return lines
    if isinstance(value, list):
        lines = []
        for item in value:
            if isinstance(item, (dict, list)):
                nested = dump_sre_yaml(item, indent + 2)
                if nested:
                    first = nested[0].lstrip()
                    lines.append(f"{prefix}- {first}")
                    lines.extend(nested[1:])
                else:
                    lines.append(f"{prefix}-")
            elif isinstance(item, bool):
                lines.append(f"{prefix}- {'true' if item else 'false'}")
            elif isinstance(item, int):
                lines.append(f"{prefix}- {item}")
            else:
                lines.append(f"{prefix}- {yaml_scalar(item)}")
        return lines
    if isinstance(value, bool):
        return [f"{prefix}{'true' if value else 'false'}"]
    if isinstance(value, int):
        return [f"{prefix}{value}"]
    return [f"{prefix}{yaml_scalar(value)}"]


def write_sre_services(base_dir: pathlib.Path, output: pathlib.Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    payload = "\n".join(dump_sre_yaml(sre_services_payload(base_dir))) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{output.name}.", suffix=".tmp", dir=str(output.parent))
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, output)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def ensure_sre_services(base_dir: pathlib.Path) -> pathlib.Path:
    output = base_dir / SRE_CATALOG
    if not output.exists():
        write_sre_services(base_dir, output)
    return output


def main_sre_services(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-dir", default=str(pathlib.Path(__file__).resolve().parents[2]))
    parser.add_argument("--output")
    parser.add_argument("--if-missing", action="store_true")
    args = parser.parse_args(argv)
    base_dir = pathlib.Path(args.base_dir)
    output = pathlib.Path(args.output) if args.output else base_dir / SRE_CATALOG
    if args.if_missing and output.exists():
        return 0
    write_sre_services(base_dir, output)
    return 0
