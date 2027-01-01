"""Service onboarding for applications (scripts/authentik-sa app ...).

One manifest (services/authentik/oidc-apps.yaml) describes each OIDC client and,
optionally, the dedicated bot account the service needs. Bot-only entries skip
Authentik, the blueprint, and route_auth. This module renders the Authentik
blueprint from the OIDC entries, checks the service contract, and runs the
idempotent operator-side onboarding (box credentials, Actions secrets, bot
account).

Public repo rules: nothing here holds a value. Credentials only ever travel
through a 600 file in a 700 directory, stdin to gh, an HTTPS request body, or a
sealed blob in a host-job event.
"""
from __future__ import annotations

import base64
import contextlib
import datetime as dt
import hashlib
import hmac
import json
import os
import pathlib
import re
import secrets
import sqlite3
import sys
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Callable

SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
GROUP_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
# Groups an OIDC app in the manifest may be bound to. Widening it is a reviewed change to this
# constant (it needs Joe's yes: it decides who can sign in), not a manifest edit.
ALLOWED_GROUPS = frozenset({"homelab-owners"})
BLUEPRINT_NAME = "70-oidc-apps.yaml"
IDP_URL = "https://auth.home.feocco.com"
OWNERS_BLUEPRINT = "Homelab owner-only forward auth"
OPTIONAL_APP_KEYS = {"bot", "group", "name", "auth"}
REQUIRED_APP_KEYS = ("slug", "service", "launch_url", "redirect_uri", "client_id_env", "client_secret_env")
BOT_ONLY_REQUIRED_KEYS = ("slug", "service")
BOT_KEYS = ("kind", "base_url", "name", "email", "store")
AUTH_OIDC = "oidc"
AUTH_BOT_ONLY = "bot-only"
MEALIE_TOKEN_NAME = "service-onboarding"
MEALIE_LOOPBACK = "http://127.0.0.1:9925"


class Fail(Exception):
    pass


# ---------------------------------------------------------------- manifest

def _scalar(raw: str):
    raw = raw.strip()
    if raw in ("true", "false"):
        return raw == "true"
    if re.fullmatch(r"\d+", raw):
        return int(raw)
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
        return raw[1:-1]
    return raw


def parse_apps(text: str) -> dict:
    """Strict parser for the fixed oidc-apps.yaml shape (stdlib only)."""
    data: dict = {"defaults": {}, "apps": []}
    section = app = nested = None
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        body = line.strip()
        key, _, value = body.partition(":")
        if indent == 0:
            if key == "version":
                data["version"] = _scalar(value)
            elif key in ("defaults", "apps") and not value.strip():
                section, app, nested = key, None, None
            else:
                raise Fail(f"oidc-apps.yaml line {lineno}: unexpected top-level key {key!r}")
        elif section == "defaults" and indent == 2:
            data["defaults"][key.strip()] = _scalar(value)
        elif section == "apps" and indent == 2 and body.startswith("- "):
            key, _, value = body[2:].partition(":")
            app, nested = {key.strip(): _scalar(value)}, None
            data["apps"].append(app)
        elif section == "apps" and indent == 4 and app is not None and not body.startswith("- "):
            if value.strip():
                app[key.strip()], nested = _scalar(value), None
            else:
                nested = key.strip()
                app[nested] = {}
        elif section == "apps" and indent == 6 and nested:
            app[nested][key.strip()] = _scalar(value)
        else:
            raise Fail(f"oidc-apps.yaml line {lineno}: cannot parse {body!r}")
    if data.get("version") != 1:
        raise Fail("oidc-apps.yaml version must be 1")
    return data


def load_apps(path: pathlib.Path) -> list[dict]:
    data = parse_apps(path.read_text())
    apps = []
    for raw in data["apps"]:
        merged = {**data["defaults"], **raw}
        apps.append(merged)
    return apps


def find_app(apps: list[dict], slug: str) -> dict:
    for app in apps:
        if app.get("slug") == slug:
            return app
    raise Fail(f"unknown app {slug!r}; add it to services/authentik/oidc-apps.yaml first")


def app_auth(app: dict) -> str:
    return str(app.get("auth") or AUTH_OIDC)


def oidc_apps(apps: list[dict]) -> list[dict]:
    return [app for app in apps if app_auth(app) == AUTH_OIDC]


def authentik_env(app: dict, kind: str) -> str:
    """Name of the credential variable inside Authentik's env, e.g. HOMEBOX_OIDC_CLIENT_ID."""
    return f"{app['slug'].upper().replace('-', '_')}_OIDC_{kind}"


def secret_prefix(service: str) -> str:
    return re.sub(r"[^A-Z0-9]", "_", service.upper())


def actions_secret_names(app: dict) -> dict[str, str]:
    """GitHub Actions secret name -> credential kind (CLIENT_ID or CLIENT_SECRET)."""
    return {
        f"AUTHENTIK__{authentik_env(app, 'CLIENT_ID')}": "CLIENT_ID",
        f"AUTHENTIK__{authentik_env(app, 'CLIENT_SECRET')}": "CLIENT_SECRET",
        f"{secret_prefix(app['service'])}__{app['client_id_env']}": "CLIENT_ID",
        f"{secret_prefix(app['service'])}__{app['client_secret_env']}": "CLIENT_SECRET",
    }


def issuer_url(app: dict, idp: str = IDP_URL) -> str:
    return f"{idp}/application/o/{app['slug']}/"


# ---------------------------------------------------------------- blueprint

def render_blueprint(apps: list[dict]) -> str:
    out = [
        "# GENERATED by scripts/authentik-sa app render from services/authentik/oidc-apps.yaml.",
        "# Do not edit by hand; CI fails on drift.",
        "#",
        "# One OIDC provider, application and group policy binding per manifest entry,",
        "# each with its own logout flow. Client ids and secrets come from Authentik's",
        "# env (Actions secrets rendered at deploy), never from this file.",
        "version: 1",
        "metadata:",
        "  name: Homelab OIDC applications",
        "context:",
    ]
    apps = oidc_apps(apps)
    for app in apps:
        out.append(f"  {app['slug'].replace('-', '_')}_client_id: !Env {authentik_env(app, 'CLIENT_ID')}")
        out.append(f"  {app['slug'].replace('-', '_')}_client_secret: !Env {authentik_env(app, 'CLIENT_SECRET')}")
    out += [
        "entries:",
        "  - model: authentik_blueprints.metaapplyblueprint",
        "    attrs:",
        "      identifiers:",
        f"        name: {OWNERS_BLUEPRINT}",
        "      required: true",
        "  - id: groups-scope",
        "    model: authentik_providers_oauth2.scopemapping",
        "    identifiers:",
        "      name: Feocco Home OIDC groups",
        "    attrs:",
        "      scope_name: groups",
        "      description: Authentik group names",
        "      expression: |",
        '        return {"groups": [group.name for group in request.user.groups.all()]}',
    ]
    for app in apps:
        slug = app["slug"]
        ctx = slug.replace("-", "_")
        name = app.get("name") or slug
        out += [
            f"  - id: {slug}-invalidation-flow",
            "    model: authentik_flows.flow",
            "    identifiers:",
            f"      slug: {slug}-invalidation",
            "    attrs:",
            f"      name: {name} logout",
            f"      title: You've logged out of {name}.",
            "      designation: invalidation",
            "      authentication: none",
            "      denied_action: message_continue",
            "      layout: stacked",
            "  - model: authentik_flows.flowstagebinding",
            "    identifiers:",
            f"      target: !KeyOf {slug}-invalidation-flow",
            "      stage: !Find [authentik_stages_user_logout.userlogoutstage, [name, default-invalidation-logout]]",
            "      order: 0",
            f"  - id: {slug}-provider",
            "    model: authentik_providers_oauth2.oauth2provider",
            "    identifiers:",
            f"      name: {name}",
            "    attrs:",
            "      authorization_flow: !Find [authentik_flows.flow, [slug, default-provider-authorization-implicit-consent]]",
            f"      invalidation_flow: !KeyOf {slug}-invalidation-flow",
            "      client_type: confidential",
            f"      client_id: !Context {ctx}_client_id",
            f"      client_secret: !Context {ctx}_client_secret",
            "      grant_types: [authorization_code]",
            "      include_claims_in_id_token: true",
            "      sub_mode: user_uuid",
            "      issuer_mode: per_provider",
            "      redirect_uris:",
            "        - matching_mode: strict",
            f"          url: {app['redirect_uri']}",
            "          redirect_uri_type: authorization",
            "      property_mappings:",
            "        - !Find [authentik_providers_oauth2.scopemapping, [managed, goauthentik.io/providers/oauth2/scope-openid]]",
            "        - !Find [authentik_providers_oauth2.scopemapping, [managed, goauthentik.io/providers/oauth2/scope-profile]]",
            "        - !Find [authentik_providers_oauth2.scopemapping, [managed, goauthentik.io/providers/oauth2/scope-email]]",
            "        - !KeyOf groups-scope",
            "      signing_key: !Find [authentik_crypto.certificatekeypair, [name, authentik Self-signed Certificate]]",
            f"  - id: {slug}-application",
            "    model: authentik_core.application",
            "    identifiers:",
            f"      slug: {slug}",
            "    attrs:",
            f"      name: {name}",
            f"      provider: !KeyOf {slug}-provider",
            f"      meta_launch_url: {app['launch_url']}",
            "      policy_engine_mode: any",
            "  - model: authentik_policies.policybinding",
            "    identifiers:",
            f"      target: !KeyOf {slug}-application",
            f"      group: !Find [authentik_core.group, [name, {app['group']}]]",
            "      order: 0",
        ]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- repo checks

def declared_secrets(text: str) -> dict[str, list[str]]:
    """service -> env keys from service-secrets.yaml (required env only)."""
    result: dict[str, list[str]] = {}
    service = block = None
    for line in text.splitlines():
        if m := re.match(r"^  ([a-z0-9][a-z0-9-]*):\s*$", line):
            service, block = m.group(1), None
            result.setdefault(service, [])
        elif m := re.match(r"^    ([a-z_]+):\s*$", line):
            block = m.group(1)
        elif service and block == "env" and (m := re.match(r"^      - ([A-Z0-9_]+)\s*$", line)):
            result[service].append(m.group(1))
    return result


def ops_list(text: str, key: str) -> list[str]:
    items, active = [], False
    for line in text.splitlines():
        if re.match(rf"^{key}:\s*$", line):
            active = True
        elif active and (m := re.match(r"^  - (\S+)\s*$", line)):
            items.append(m.group(1))
        elif active and line.strip() and not line.startswith(("#", "  ")):
            active = False
    return items


def ops_value(text: str, key: str) -> str:
    m = re.search(rf"^{key}:\s*(\S+)\s*$", text, re.M)
    return m.group(1) if m else ""


def check_apps(apps: list[dict], repo: pathlib.Path) -> list[str]:
    errors: list[str] = []
    blueprint_dir = repo / "services/authentik/blueprints"
    texts = "\n".join(p.read_text() for p in sorted(blueprint_dir.glob("*.yaml")) if p.name != BLUEPRINT_NAME)
    secrets_manifest = declared_secrets((repo / "service-secrets.yaml").read_text())
    seen: set[str] = set()
    for app in apps:
        slug = str(app.get("slug", ""))
        where = slug or "<missing slug>"
        auth = app_auth(app)
        if auth not in (AUTH_OIDC, AUTH_BOT_ONLY):
            errors.append(f"{where}: auth must be {AUTH_OIDC} or {AUTH_BOT_ONLY}")
        required = BOT_ONLY_REQUIRED_KEYS if auth == AUTH_BOT_ONLY else REQUIRED_APP_KEYS
        for key in required:
            if not app.get(key):
                errors.append(f"{where}: {key} is required")
        if not SLUG_RE.match(slug):
            errors.append(f"{where}: slug must be lowercase letters, digits and dashes")
        if slug in seen:
            errors.append(f"{where}: duplicate slug")
        seen.add(slug)
        allowed = set(required) | OPTIONAL_APP_KEYS
        if auth == AUTH_BOT_ONLY:
            allowed |= {"launch_url"}
        unknown = set(app) - allowed
        if unknown:
            errors.append(f"{where}: unknown keys {sorted(unknown)}")
        service = str(app.get("service", ""))
        ops = repo / "services" / service / "ops.yaml"
        if auth == AUTH_OIDC:
            for key in ("launch_url", "redirect_uri"):
                url = str(app.get(key, ""))
                if not url.startswith("https://") or "*" in url or not urllib.parse.urlparse(url).netloc:
                    errors.append(f"{where}: {key} must be an exact https URL without wildcards")
            launch_host = urllib.parse.urlparse(str(app.get("launch_url", ""))).netloc.lower()
            redirect_host = urllib.parse.urlparse(str(app.get("redirect_uri", ""))).netloc.lower()
            if launch_host and redirect_host and launch_host != redirect_host:
                errors.append(f"{where}: redirect_uri host {redirect_host!r} must equal the launch_url host {launch_host!r}")
            for key in ("client_id_env", "client_secret_env"):
                if not ENV_RE.match(str(app.get(key, ""))):
                    errors.append(f"{where}: {key} must be an UPPER_SNAKE env name")
            group = str(app.get("group", ""))
            if not GROUP_RE.match(group):
                errors.append(f"{where}: group is required (an app without a group binding admits every user)")
            else:
                if group not in ALLOWED_GROUPS:
                    errors.append(f"{where}: group {group!r} is not in the allow-list {sorted(ALLOWED_GROUPS)}")
                if not re.search(rf"model: authentik_core.group\n\s+identifiers:\n\s+name: {re.escape(group)}\b", texts):
                    errors.append(f"{where}: group {group!r} is not defined in a blueprint")
            if not ops.exists():
                errors.append(f"{where}: services/{service}/ops.yaml does not exist")
            else:
                ops_text = ops.read_text()
                if ops_value(ops_text, "route_auth") != "authentik_oidc":
                    errors.append(f"{where}: services/{service}/ops.yaml route_auth must be authentik_oidc")
                have = set(ops_list(ops_text, "secrets"))
                for key in ("client_id_env", "client_secret_env"):
                    if app.get(key) and app[key] not in have:
                        errors.append(f"{where}: services/{service}/ops.yaml secrets must list {app[key]}")
            for key in ("client_id_env", "client_secret_env"):
                if app.get(key) and app[key] not in secrets_manifest.get(service, []):
                    errors.append(f"{where}: service-secrets.yaml {service} must declare {app[key]}")
            for kind in ("CLIENT_ID", "CLIENT_SECRET"):
                if authentik_env(app, kind) not in secrets_manifest.get("authentik", []):
                    errors.append(f"{where}: service-secrets.yaml authentik must declare {authentik_env(app, kind)}")
        elif not ops.exists():
            errors.append(f"{where}: services/{service}/ops.yaml does not exist")
        env_config = repo / "services" / service / ".env.config"
        group = str(app.get("group", ""))
        if service == "homebox":
            # Defense in depth behind the Authentik group binding: Homebox's own group
            # allow-list must name the same group, and registration must stay closed.
            values = {}
            if env_config.exists():
                for line in env_config.read_text().splitlines():
                    key, sep, value = line.strip().partition("=")
                    if sep and not key.startswith("#"):
                        values[key.strip()] = value.strip()
            if group and values.get("HBOX_OIDC_ALLOWED_GROUPS") != group:
                errors.append(f"{where}: services/homebox/.env.config HBOX_OIDC_ALLOWED_GROUPS must be {group}")
            if values.get("HBOX_OPTIONS_ALLOW_REGISTRATION") != "false":
                errors.append(f"{where}: services/homebox/.env.config HBOX_OPTIONS_ALLOW_REGISTRATION must be false")
        bot = app.get("bot")
        if bot is not None:
            if not isinstance(bot, dict):
                errors.append(f"{where}: bot must be a mapping")
                continue
            for key in BOT_KEYS:
                if not bot.get(key):
                    errors.append(f"{where}: bot.{key} is required")
            if bot.get("kind") not in ADAPTERS:
                errors.append(f"{where}: bot.kind {bot.get('kind')!r} has no adapter ({sorted(ADAPTERS)})")
            base = str(bot.get("base_url", ""))
            loopback = urllib.parse.urlparse(base)
            loopback_http = loopback.scheme == "http" and loopback.hostname in ("127.0.0.1", "localhost", "::1")
            if auth == AUTH_BOT_ONLY:
                if not (base.startswith("https://") or loopback_http):
                    errors.append(f"{where}: bot.base_url must be https:// or http loopback")
            elif not base.startswith("https://"):
                errors.append(f"{where}: bot.base_url must be https://")
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", str(bot.get("store", ""))):
                errors.append(f"{where}: bot.store must be a plain directory name")
            if bot.get("kind") == "mealie":
                if auth != AUTH_BOT_ONLY:
                    errors.append(f"{where}: mealie bots require auth: {AUTH_BOT_ONLY}")
                for key in ("username", "group", "household", "token_file"):
                    if not bot.get(key):
                        errors.append(f"{where}: bot.{key} is required for mealie")
                if bot.get("token_file") and not re.fullmatch(r"[a-z0-9][a-z0-9-]*", str(bot.get("token_file"))):
                    errors.append(f"{where}: bot.token_file must be a plain file name")
            elif int(bot.get("api_key_days", 365)) < 30:
                errors.append(f"{where}: bot.api_key_days must be at least 30")
        elif auth == AUTH_BOT_ONLY:
            errors.append(f"{where}: auth {AUTH_BOT_ONLY} requires a bot mapping")
    return errors


# ---------------------------------------------------------------- box files

def ensure_private_dir(path: pathlib.Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)


def read_env_file(path: pathlib.Path, root: pathlib.Path) -> dict[str, str] | None:
    if not path.exists():
        return None
    for directory in (root, path.parent):
        if directory.stat().st_mode & 0o077:
            raise Fail(f"{directory} is not 700; refusing")
    if path.stat().st_mode & 0o077:
        raise Fail(f"{path} is readable by others; refusing")
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)


def write_env_file(path: pathlib.Path, root: pathlib.Path, values: dict[str, str]) -> None:
    ensure_private_dir(root)
    ensure_private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write("".join(f"{k}={v}\n" for k, v in values.items()))
    os.replace(tmp, path)


def read_secret_file(path: pathlib.Path, root: pathlib.Path) -> str | None:
    if not path.exists():
        return None
    for directory in (root, path.parent):
        if directory.stat().st_mode & 0o077:
            raise Fail(f"{directory} is not 700; refusing")
    if path.stat().st_mode & 0o077:
        raise Fail(f"{path} is readable by others; refusing")
    return path.read_text().strip()


def write_secret_file(path: pathlib.Path, root: pathlib.Path, value: str) -> None:
    ensure_private_dir(root)
    if path.parent != root:
        ensure_private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(value.rstrip("\n") + "\n")
    os.replace(tmp, path)


# ---------------------------------------------------------------- sealed handoff
# Host jobs cannot receive a bot password through workflow inputs (those are
# logged). The box sends an X25519 public key; the host returns the token sealed
# to that key. Only the box can open it.

def _x25519(scalar: bytes, point: bytes) -> bytes:
    """RFC 7748 X25519. scalar and point are 32-byte little-endian values."""
    p = 2**255 - 19
    a24 = 121665
    k = bytearray(scalar)
    k[0] &= 248
    k[31] &= 127
    k[31] |= 64
    u = int.from_bytes(point, "little") % p
    x1, x2, z2, x3, z3, swap = u, 1, 0, u, 1, 0
    for t in range(254, -1, -1):
        kt = (k[t // 8] >> (t % 8)) & 1
        swap ^= kt
        if swap:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swap = kt
        a = (x2 + z2) % p
        aa = (a * a) % p
        b = (x2 - z2) % p
        bb = (b * b) % p
        e = (aa - bb) % p
        c = (x3 + z3) % p
        d = (x3 - z3) % p
        da = (d * a) % p
        cb = (c * b) % p
        x3 = ((da + cb) ** 2) % p
        z3 = (x1 * ((da - cb) ** 2)) % p
        x2 = (aa * bb) % p
        z2 = (e * (aa + a24 * e)) % p
    if swap:
        x2, x3, z2, z3 = x3, x2, z3, z2
    return ((x2 * pow(z2, p - 2, p)) % p).to_bytes(32, "little")


def x25519_keypair() -> tuple[bytes, bytes]:
    secret = secrets.token_bytes(32)
    return secret, _x25519(secret, (9).to_bytes(32, "little"))


def _hkdf(ikm: bytes, info: bytes, length: int = 64) -> bytes:
    prk = hmac_sha256(b"mealie-onboard", ikm)
    out, block, counter = b"", b"", 1
    while len(out) < length:
        block = hmac_sha256(prk, block + info + bytes([counter]))
        out += block
        counter += 1
    return out[:length]


def hmac_sha256(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out, counter = b"", 0
    while len(out) < length:
        out += hmac_sha256(key, nonce + counter.to_bytes(8, "little"))
        counter += 1
    return out[:length]


def seal_to(public_key: bytes, plaintext: bytes) -> str:
    if len(public_key) != 32:
        raise Fail("handoff public key must be 32 bytes")
    eph_secret, eph_public = x25519_keypair()
    shared = _x25519(eph_secret, public_key)
    okm = _hkdf(shared, b"mealie-bot-token")
    enc_key, mac_key = okm[:32], okm[32:]
    nonce = secrets.token_bytes(16)
    cipher = bytes(a ^ b for a, b in zip(plaintext, _keystream(enc_key, nonce, len(plaintext))))
    tag = hmac_sha256(mac_key, eph_public + nonce + cipher)
    return base64.b64encode(eph_public + nonce + cipher + tag).decode()


def open_sealed(secret_key: bytes, blob: str) -> bytes:
    raw = base64.b64decode(blob)
    if len(raw) < 32 + 16 + 32:
        raise Fail("sealed handoff is truncated")
    eph_public, nonce, rest = raw[:32], raw[32:48], raw[48:]
    cipher, tag = rest[:-32], rest[-32:]
    shared = _x25519(secret_key, eph_public)
    okm = _hkdf(shared, b"mealie-bot-token")
    enc_key, mac_key = okm[:32], okm[32:]
    expect = hmac_sha256(mac_key, eph_public + nonce + cipher)
    if not hmac.compare_digest(tag, expect):
        raise Fail("sealed handoff failed authentication")
    return bytes(a ^ b for a, b in zip(cipher, _keystream(enc_key, nonce, len(cipher))))


PUBKEY_RE = re.compile(r"^(rotate:)?([0-9a-f]{64})$")


# ---------------------------------------------------------------- http

def _check_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    loopback = parsed.hostname in ("127.0.0.1", "localhost", "::1")
    if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
        raise Fail(f"refusing non-HTTPS URL {parsed.scheme}://{parsed.netloc}")


def http_json(method: str, url: str, *, token: str = "", body: dict | None = None,
              timeout: int = 20) -> tuple[int, dict | list | None]:
    _check_url(url)
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = token if token.startswith("Bearer ") else f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except urllib.error.URLError as exc:
        raise Fail(f"{method} {urllib.parse.urlparse(url).netloc}{urllib.parse.urlparse(url).path}: {exc.reason}") from exc
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, None


def http_form(url: str, fields: dict[str, str], timeout: int = 20) -> tuple[int, dict | list | None]:
    _check_url(url)
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Accept": "application/json",
                                          "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except urllib.error.URLError as exc:
        raise Fail(f"POST {urllib.parse.urlparse(url).netloc}{urllib.parse.urlparse(url).path}: {exc.reason}") from exc
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, None


# ---------------------------------------------------------------- onboarding

@dataclass
class Ctx:
    repo: pathlib.Path
    secrets_root: pathlib.Path
    audit_log: pathlib.Path
    gh_repo: str
    dry_run: bool
    rotate: bool = False
    idp_url: str = IDP_URL
    service_url: str = ""
    gh_bin: str = "gh"
    until: str = ""
    check_identity: bool = False
    poll: float = 2.0
    env: dict = field(default_factory=lambda: dict(os.environ))
    steps: list[tuple[str, str, str]] = field(default_factory=list)

    def step(self, name: str, state: str, detail: str = "") -> None:
        self.steps.append((name, state, detail))

    def audit(self, **entry) -> None:
        self.audit_log.parent.mkdir(parents=True, exist_ok=True)
        entry = {"time": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                 "actor": self.env.get("AUTHENTIK_SA_ACTOR", "engineer-bot"), **entry}
        with self.audit_log.open("a") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")


def oidc_file(ctx: Ctx, app: dict) -> pathlib.Path:
    return ctx.secrets_root / "service-onboarding" / app["slug"] / "oidc.env"


def bot_file(ctx: Ctx, app: dict) -> pathlib.Path:
    token_file = app["bot"].get("token_file")
    if token_file:
        return ctx.secrets_root / str(token_file)
    return ctx.secrets_root / "service-onboarding" / app["bot"]["store"] / "bot.env"


def gh_secret_names(ctx: Ctx) -> set[str]:
    proc = subprocess.run([ctx.gh_bin, "secret", "list", "--repo", ctx.gh_repo, "--json", "name", "-q", ".[].name"],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise Fail("gh secret list failed; check the box's GitHub login")
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def gh_secret_set(ctx: Ctx, name: str, value: str) -> None:
    proc = subprocess.run([ctx.gh_bin, "secret", "set", name, "--repo", ctx.gh_repo],
                          input=value, text=True, capture_output=True)
    if proc.returncode != 0:
        raise Fail(f"gh secret set {name} failed")


def step_blueprint(ctx: Ctx, apps: list[dict]) -> None:
    path = ctx.repo / "services/authentik/blueprints" / BLUEPRINT_NAME
    if path.exists() and path.read_text() == render_blueprint(apps):
        ctx.step("blueprint", "ok", f"{BLUEPRINT_NAME} matches oidc-apps.yaml")
    else:
        ctx.step("blueprint", "blocked", "stale; run scripts/authentik-sa app render and commit")


def step_credentials(ctx: Ctx, app: dict) -> None:
    """Client id/secret: box file is the source of truth, Actions secrets mirror it."""
    path = oidc_file(ctx, app)
    names = actions_secret_names(app)
    present = gh_secret_names(ctx)
    have = read_env_file(path, ctx.secrets_root)
    if have is not None and not {"OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET"} <= set(have):
        raise Fail(f"{path} is missing OIDC_CLIENT_ID or OIDC_CLIENT_SECRET")
    missing = sorted(set(names) - present)
    if have is None and not ctx.rotate and not missing:
        ctx.step("client-credentials", "blocked",
                 "Actions secrets exist but the box copy is missing; rerun with --rotate-client-secret")
        return
    if have is not None and not ctx.rotate and not missing:
        ctx.step("client-credentials", "ok", f"box copy and {len(names)} Actions secrets present")
        return
    action = "generate and store" if have is None or ctx.rotate else "publish"
    if ctx.dry_run:
        ctx.step("client-credentials", "would-create", f"{action}; Actions secrets to set: {', '.join(missing) or 'all (rotate)'}")
        return
    if have is None or ctx.rotate:
        have = {"OIDC_CLIENT_ID": f"{app['slug']}-{secrets.token_hex(8)}",
                "OIDC_CLIENT_SECRET": secrets.token_urlsafe(48)}
        write_env_file(path, ctx.secrets_root, have)
        todo = sorted(names)
    else:
        todo = missing
    for name in todo:
        gh_secret_set(ctx, name, have["OIDC_" + names[name]])
    ctx.audit(action="app-onboard-credentials", app=app["slug"], secrets=todo, rotated=ctx.rotate)
    ctx.step("client-credentials", "created", f"box copy {path}; set {len(todo)} Actions secrets")


def step_idp(ctx: Ctx, app: dict) -> None:
    url = issuer_url(app, ctx.idp_url) + ".well-known/openid-configuration"
    status, body = http_json("GET", url)
    if status == 200 and isinstance(body, dict) and body.get("issuer") == issuer_url(app, ctx.idp_url):
        ctx.step("authentik-provider", "ok", f"discovery issuer {body['issuer']}")
    elif status == 200:
        ctx.step("authentik-provider", "blocked", "discovery issuer differs from the expected issuer URL")
    else:
        ctx.step("authentik-provider", "pending",
                 f"discovery returned {status}; appears after the Authentik deploy applies {BLUEPRINT_NAME}")


def step_service_oidc(ctx: Ctx, app: dict) -> None:
    base = ctx.service_url or app["launch_url"]
    status, body = http_json("GET", base.rstrip("/") + "/api/v1/status")
    oidc = body.get("oidc", {}) if isinstance(body, dict) else {}
    if status == 200 and oidc.get("enabled"):
        ctx.step("service-oidc", "ok", "status reports OIDC enabled")
    else:
        ctx.step("service-oidc", "pending", f"status {status}, OIDC not enabled yet; deploy {app['service']}")


# --- host side (runs on the Mac mini runner through .github/workflows/service-onboarding.yml)

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._+-]+@[A-Za-z0-9.-]+$")
WORKFLOW_FILE = "service-onboarding.yml"
MARKER = "authentik-sa "
AUTHENTIK_CONTAINER = os.environ.get("AUTHENTIK_SERVER_CONTAINER", "authentik-server")
INVITE_MINUTES = 10

AK_EMAILS_CODE = """
import os
from authentik.core.models import Group
group = Group.objects.filter(name=os.environ["OWNER_GROUP"]).first()
emails = sorted({u.email.lower() for u in group.users.all() if u.email}) if group else []
print("AK_EMAILS=" + ",".join(emails))
"""


def emit(**kw) -> None:
    print(MARKER + json.dumps(kw, sort_keys=True, default=str), flush=True)


def runtime_base(repo: pathlib.Path, env: dict) -> pathlib.Path:
    if env.get("HOMELAB_RUNTIME_BASE"):
        return pathlib.Path(env["HOMELAB_RUNTIME_BASE"])
    text = (repo / "hosts/macmini/services.yaml").read_text()
    m = re.search(r"^  deploy_base_dir:\s*(\S+)", text, re.M)
    if not m:
        raise Fail("hosts/macmini/services.yaml has no deploy_base_dir")
    return pathlib.Path(os.path.expandvars(m.group(1)))


class Ambiguous(Fail):
    pass


class HomeboxHost:
    """Host-side Homebox steps against the SQLite file on the service volume.

    Uses Homebox v0.27.1's own schema (backend/internal/data/ent/migrate/schema.go)
    and its token hash (hasher.HashToken: SHA-256 of the plaintext token string).
    The invitation is accepted through the official POST /api/v1/users/register.
    """

    DB = "data/homebox.db"
    BACKUPS = ".local/db-backups"  # ignored by .gitignore (.local/), so the runtime checkout stays clean
    COLUMNS = {
        "users": {"id", "name", "email", "default_group_id"},
        "groups": {"id", "name"},
        "user_groups": {"role", "user_id", "group_id"},
        "group_invitation_tokens": {"id", "created_at", "updated_at", "token", "expires_at", "uses",
                                    "group_invitation_tokens"},
    }

    def __init__(self, service_dir: pathlib.Path, app: dict, env: dict):
        self.dir, self.app, self.env = service_dir, app, env
        self.db = service_dir / self.DB

    def connect(self, readonly: bool = False) -> sqlite3.Connection:
        if not self.db.exists():
            raise Fail(f"{self.DB} does not exist in the runtime checkout")
        if readonly:
            con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=10)
        else:
            con = sqlite3.connect(str(self.db), timeout=10)
        con.execute("PRAGMA busy_timeout=10000")
        self.check_schema(con)
        return con

    def check_schema(self, con: sqlite3.Connection) -> None:
        for table, wanted in self.COLUMNS.items():
            have = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
            if not wanted <= have:
                raise Fail(f"schema mismatch in {table}: missing {sorted(wanted - have)}; this tool targets Homebox v0.27")

    def owner(self, con: sqlite3.Connection) -> dict:
        """The sole owner user and the single group they own; refuse anything else."""
        users = [r[0] for r in con.execute("SELECT DISTINCT user_id FROM user_groups WHERE role='owner'")]
        if len(users) != 1:
            raise Ambiguous(f"{len(users)} owner users; need exactly 1")
        groups = [r[0] for r in con.execute("SELECT group_id FROM user_groups WHERE role='owner' AND user_id=?", (users[0],))]
        if len(groups) != 1:
            raise Ambiguous(f"the owner owns {len(groups)} groups; need exactly 1")
        email = con.execute("SELECT email FROM users WHERE id=?", (users[0],)).fetchone()
        return {"user": users[0], "group": groups[0], "email": (email[0] if email else "") or ""}

    def bot_state(self, con: sqlite3.Connection, email: str, group: str) -> str:
        row = con.execute("SELECT id, default_group_id FROM users WHERE lower(email)=lower(?)", (email,)).fetchone()
        if not row:
            return "absent"
        member = con.execute("SELECT 1 FROM user_groups WHERE user_id=? AND group_id=?", (row[0], group)).fetchone()
        return "present" if row[1] == group and member else "wrong-group"

    def backup(self) -> str:
        """Online SQLite backup (the engine behind sqlite3 .backup), kept beside the volume."""
        out_dir = self.dir / self.BACKUPS
        ensure_private_dir(out_dir.parent)
        ensure_private_dir(out_dir)
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = out_dir / f"homebox-{stamp}.db"
        src = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=10)
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
            if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise Fail("backup failed its integrity check")
            counts = [(src.execute(f"SELECT count(*) FROM {t}").fetchone()[0], dst.execute(f"SELECT count(*) FROM {t}").fetchone()[0])
                      for t in ("users", "groups", "user_groups")]
            if any(a != b for a, b in counts):
                raise Fail("backup row counts differ from the live database")
        finally:
            src.close()
            dst.close()
        os.chmod(target, 0o600)
        return f"{self.BACKUPS}/{target.name}"

    @staticmethod
    def stamp(moment: dt.datetime) -> str:
        return moment.strftime("%Y-%m-%d %H:%M:%S.%f") + "+00:00"

    def owner_check(self) -> int:
        con = self.connect(readonly=True)
        try:
            owner = self.owner(con)
        except Ambiguous as exc:
            emit(event="owner-identity", result="ambiguous", detail=str(exc))
            return 1
        cmd = ["docker", "exec", "-i", "-e", "OWNER_GROUP", AUTHENTIK_CONTAINER, "ak", "shell", "-c", AK_EMAILS_CODE]
        proc = subprocess.run(cmd, capture_output=True, text=True, env={**os.environ, **self.env, "OWNER_GROUP": self.app["group"]})
        line = next((l for l in proc.stdout.splitlines() if l.startswith("AK_EMAILS=")), None)
        if proc.returncode != 0 or line is None:
            emit(event="owner-identity", result="error", detail="could not read Authentik group members")
            return 1
        emails = {e for e in line.removeprefix("AK_EMAILS=").split(",") if e}
        match = owner["email"].strip().lower() in emails
        emit(event="owner-identity", result="match" if match else "mismatch", authentik_group=self.app["group"],
             authentik_members=len(emails))
        return 0 if match else 1

    @contextlib.contextmanager
    def quiesced(self):
        """Stop the service container for the duration of a write, then start it again.

        Docker on macOS runs containers in a VM, so the host and the container do not share
        SQLite's WAL shared memory. A clean stop checkpoints the WAL; writing while it runs
        is not safe. Plain docker stop/start, never compose.
        """
        name = self.app["service"]
        probe = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", name], capture_output=True, text=True,
                               env={**os.environ, **self.env})
        if probe.returncode != 0:
            raise Fail(f"container {name} not found")
        running = probe.stdout.strip() == "true"
        if running and subprocess.run(["docker", "stop", "-t", "30", name], capture_output=True, text=True,
                                      env={**os.environ, **self.env}).returncode != 0:
            raise Fail(f"could not stop {name}")
        try:
            yield
        finally:
            if running and subprocess.run(["docker", "start", name], capture_output=True, text=True,
                                          env={**os.environ, **self.env}).returncode != 0:
                emit(event="container", result="start-failed", container=name)
                raise Fail(f"could not start {name} again; start it by hand")

    def bot_invite(self, token_hash: str, bot_email: str) -> int:
        con = self.connect(readonly=True)
        try:
            owner = self.owner(con)
        except Ambiguous as exc:
            emit(event="bot-invite", result="ambiguous", detail=str(exc))
            return 1
        state = self.bot_state(con, bot_email, owner["group"])
        if state != "absent":
            emit(event="bot-invite", result="bot-" + state)
            return 0 if state == "present" else 1
        token = bytes.fromhex(token_hash)
        if con.execute("SELECT 1 FROM group_invitation_tokens WHERE token=?", (token,)).fetchone():
            emit(event="bot-invite", result="invite-present")
            return 0
        con.close()
        with self.quiesced():
            backup = self.backup()
            now = dt.datetime.now(dt.timezone.utc)
            expires = now + dt.timedelta(minutes=INVITE_MINUTES)
            con = self.connect()
            with con:
                con.execute(
                    "INSERT INTO group_invitation_tokens (id, created_at, updated_at, token, expires_at, uses, group_invitation_tokens) "
                    "VALUES (?, ?, ?, ?, ?, 1, ?)",
                    (str(uuid.uuid4()), self.stamp(now), self.stamp(now), token, self.stamp(expires), owner["group"]))
            con.close()
        emit(event="bot-invite", result="created", backup=backup, uses=1, expires_minutes=INVITE_MINUTES, container_restarted=True)
        return 0

    def bot_finish(self, token_hash: str, bot_email: str) -> int:
        token = bytes.fromhex(token_hash)
        con = self.connect(readonly=True)
        pending = con.execute("SELECT 1 FROM group_invitation_tokens WHERE token=?", (token,)).fetchone() is not None
        con.close()
        removed = 0
        if pending:
            with self.quiesced():
                con = self.connect()
                with con:
                    removed = con.execute("DELETE FROM group_invitation_tokens WHERE token=?", (token,)).rowcount
                con.close()
        con = self.connect(readonly=True)
        try:
            owner = self.owner(con)
        except Ambiguous as exc:
            emit(event="bot-finish", result="ambiguous", detail=str(exc), invites_removed=removed)
            return 1
        state = self.bot_state(con, bot_email, owner["group"])
        emit(event="bot-finish", result=state, invites_removed=removed)
        return 0 if state == "present" else 1


MEALIE_CONTAINER_SCRIPT = r'''
import json, os, sys
from sqlalchemy import select
from mealie.core.security import hash_password
from mealie.db.db_setup import session_context
from mealie.db.models.group import Group
from mealie.db.models.household import Household
from mealie.db.models.users import LongLiveToken, User
from mealie.repos.all_repositories import get_repositories

req = json.loads(sys.stdin.read() or "{}")
action = req.get("action")
email = (req.get("email") or "").lower()
username = req.get("username") or ""
group_name = req.get("group") or ""
household_name = req.get("household") or ""
token_name = req.get("token_name") or "service-onboarding"

def flags(user):
    return {
        "admin": bool(user.admin),
        "canInvite": bool(user.can_invite),
        "canManage": bool(user.can_manage),
        "canManageHousehold": bool(user.can_manage_household),
        "canOrganize": bool(user.can_organize),
        "group": user.group.name if user.group else "",
        "household": user.household.name if user.household else "",
    }

with session_context() as session:
    groups = sorted({g.name for g in session.execute(select(Group)).scalars()})
    households = sorted({
        h.name for h in session.execute(select(Household)).scalars()
        if h.group and h.group.name == group_name
    })
    user = session.execute(select(User).where(User.email == email)).scalars().one_or_none()
    if user is None and username:
        user = session.execute(select(User).where(User.username == username)).scalars().one_or_none()
    tokens = []
    if user is not None:
        tokens = [t.name for t in session.execute(
            select(LongLiveToken).where(LongLiveToken.user_id == user.id)).scalars()]
    out = {
        "groups": groups,
        "households": households,
        "group_ok": group_name in groups,
        "household_ok": household_name in households,
        "user": "present" if user is not None else "absent",
        "flags": flags(user) if user is not None else None,
        "token_named": token_name in tokens,
    }
    if action == "inspect":
        print(json.dumps(out))
        raise SystemExit(0)
    if not out["group_ok"] or not out["household_ok"]:
        print(json.dumps({**out, "result": "missing-home"}))
        raise SystemExit(1)
    repos = get_repositories(session, group_id=None, household_id=None)
    if action == "ensure-user":
        password = req.get("password") or ""
        if len(password) < 8:
            print(json.dumps({**out, "result": "bad-password"}))
            raise SystemExit(1)
        if user is None:
            repos.users.create({
                "username": username,
                "full_name": req.get("name") or username,
                "email": email,
                "password": hash_password(password),
                "admin": False,
                "group": group_name,
                "household": household_name,
                "can_invite": False,
                "can_manage": False,
                "can_manage_household": False,
                "can_organize": True,
            })
            print(json.dumps({**out, "result": "created", "user": "present"}))
            raise SystemExit(0)
        current = flags(user)
        if current["group"] != group_name or current["household"] != household_name:
            print(json.dumps({**out, "result": "wrong-home"}))
            raise SystemExit(1)
        user.admin = False
        user.can_invite = False
        user.can_manage = False
        user.can_manage_household = False
        user.can_organize = True
        if req.get("rotate"):
            repos.users.update_password(user.id, hash_password(password))
            for token in list(session.execute(
                    select(LongLiveToken).where(LongLiveToken.user_id == user.id,
                                                LongLiveToken.name == token_name)).scalars()):
                session.delete(token)
            session.commit()
            print(json.dumps({**out, "result": "rotated", "user": "present"}))
            raise SystemExit(0)
        session.commit()
        print(json.dumps({**out, "result": "present", "user": "present"}))
        raise SystemExit(0)
    print(json.dumps({**out, "result": "unknown-action"}))
    raise SystemExit(1)
'''


class MealieHost:
    """Host-side Mealie steps on the Mac mini loopback and the mealie container.

    User creation uses Mealie's own repository code inside the container, so the
    job never needs the owner's password. The bot then signs in on
    http://127.0.0.1:9925 and mints its own API token. The token leaves the host
    only as a blob sealed to the box public key.
    """

    def __init__(self, service_dir: pathlib.Path, app: dict, env: dict):
        self.dir, self.app, self.env = service_dir, app, env
        self.cfg = app["bot"]
        self.base = (env.get("MEALIE_HOST_URL") or MEALIE_LOOPBACK).rstrip("/")
        self.container = env.get("MEALIE_CONTAINER", app["service"])

    def mealie(self, payload: dict) -> dict:
        proc = subprocess.run(
            ["docker", "exec", "-i", self.container, "python", "-c", MEALIE_CONTAINER_SCRIPT],
            input=json.dumps(payload), capture_output=True, text=True,
            env={**os.environ, **self.env})
        line = next((row for row in proc.stdout.splitlines() if row.startswith("{")), "")
        if not line:
            emit(event="mealie-container", result="error", detail="container script returned no JSON")
            raise Fail("mealie container script returned no JSON")
        return json.loads(line)

    def inspect(self) -> dict:
        return self.mealie({
            "action": "inspect",
            "email": self.cfg["email"],
            "username": self.cfg["username"],
            "group": self.cfg["group"],
            "household": self.cfg["household"],
            "token_name": MEALIE_TOKEN_NAME,
        })

    def owner_check(self) -> int:
        state = self.inspect()
        if state.get("group_ok") and state.get("household_ok"):
            emit(event="owner-identity", result="match", group=self.cfg["group"],
                 household=self.cfg["household"])
            return 0
        emit(event="owner-identity", result="mismatch",
             group_ok=bool(state.get("group_ok")), household_ok=bool(state.get("household_ok")),
             groups=state.get("groups"), households=state.get("households"))
        return 1

    def login(self, password: str) -> str:
        status, body = http_form(self.base + "/api/auth/token",
                                 {"username": self.cfg["email"], "password": password})
        if status == 200 and isinstance(body, dict) and body.get("access_token"):
            return str(body["access_token"])
        return ""

    def mint(self, session: str) -> str:
        status, body = http_json("POST", self.base + "/api/users/api-tokens", token=session,
                                 body={"name": MEALIE_TOKEN_NAME})
        if status != 201 or not isinstance(body, dict) or not body.get("token"):
            raise Fail(f"API token creation returned {status}")
        return str(body["token"])

    def bot_invite(self, token_hash: str, bot_email: str) -> int:
        match = PUBKEY_RE.match(token_hash or "")
        if not match:
            emit(event="bot-invite", result="bad-handoff-key")
            return 1
        rotate = bool(match.group(1))
        public_key = bytes.fromhex(match.group(2))
        state = self.inspect()
        if not state.get("group_ok") or not state.get("household_ok"):
            emit(event="bot-invite", result="missing-home",
                 groups=state.get("groups"), households=state.get("households"))
            return 1
        if state.get("user") == "present" and not rotate:
            flags = state.get("flags") or {}
            if flags.get("group") != self.cfg["group"] or flags.get("household") != self.cfg["household"]:
                emit(event="bot-invite", result="bot-wrong-group")
                return 1
            emit(event="bot-invite", result="bot-present", token_named=bool(state.get("token_named")))
            return 0
        password = secrets.token_urlsafe(32)
        created = self.mealie({
            "action": "ensure-user",
            "email": bot_email,
            "username": self.cfg["username"],
            "name": self.cfg["name"],
            "group": self.cfg["group"],
            "household": self.cfg["household"],
            "password": password,
            "rotate": rotate,
            "token_name": MEALIE_TOKEN_NAME,
        })
        if created.get("result") not in ("created", "rotated"):
            emit(event="bot-invite", result=created.get("result") or "error")
            return 1
        session = self.login(password)
        if not session:
            emit(event="bot-invite", result="login-failed")
            return 1
        token = self.mint(session)
        emit(event="bot-invite", result="created" if created.get("result") == "created" else "rotated",
             sealed=seal_to(public_key, token.encode()))
        return 0

    def bot_finish(self, token_hash: str, bot_email: str) -> int:
        state = self.inspect()
        flags = state.get("flags") or {}
        wanted = {
            "admin": False, "canInvite": False, "canManage": False,
            "canManageHousehold": False, "canOrganize": True,
            "group": self.cfg["group"], "household": self.cfg["household"],
        }
        ok = state.get("user") == "present" and flags == wanted
        emit(event="bot-finish", result="present" if ok else "wrong-flags",
             flags=flags if state.get("user") == "present" else None)
        return 0 if ok else 1


HOST_ADAPTERS: dict[str, Callable] = {"homebox": HomeboxHost, "mealie": MealieHost}
HOST_ACTIONS = ("owner-check", "bot-invite", "bot-finish")


def host_apply(repo: pathlib.Path, action: str, slug: str, token_hash: str, bot_email: str, env: dict) -> int:
    if action not in HOST_ACTIONS:
        raise Fail(f"unknown host action {action!r}")
    if not SLUG_RE.match(slug):
        raise Fail("invalid app slug")
    apps = load_apps(repo / "services/authentik/oidc-apps.yaml")
    app = find_app(apps, slug)
    bot = app.get("bot")
    if not bot:
        raise Fail(f"{slug} has no bot section")
    if action != "owner-check":
        if bot["kind"] == "mealie":
            if not PUBKEY_RE.match(token_hash or ""):
                raise Fail("handoff key must be 64 lowercase hex characters")
        elif not HEX64_RE.match(token_hash or ""):
            raise Fail("token hash must be 64 lowercase hex characters")
        if not EMAIL_RE.match(bot_email or "") or bot_email.lower() != str(bot["email"]).lower():
            raise Fail("bot email must match the manifest")
    host = HOST_ADAPTERS[bot["kind"]](runtime_base(repo, env) / "services" / app["service"], app, env)
    if action == "owner-check":
        return host.owner_check()
    if action == "bot-invite":
        return host.bot_invite(token_hash, bot_email)
    return host.bot_finish(token_hash, bot_email)


# --- box side

def dispatch_host(ctx: Ctx, app: dict, action: str, **inputs: str) -> list[dict]:
    """Run one host action through the workflow on main; return the events it emitted."""
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(2)
    title = f"service-onboarding {action} {app['slug']} {stamp}"
    cmd = [ctx.gh_bin, "workflow", "run", WORKFLOW_FILE, "-R", ctx.gh_repo, "--ref", "main",
           "-f", f"action={action}", "-f", f"app={app['slug']}", "-f", f"stamp={stamp}"]
    for key, value in inputs.items():
        cmd += ["-f", f"{key}={value}"]
    if subprocess.run(cmd, capture_output=True, text=True).returncode != 0:
        raise Fail("could not dispatch the host job; the workflow must exist on main")
    run_id = ""
    for _ in range(60):
        proc = subprocess.run([ctx.gh_bin, "run", "list", "-R", ctx.gh_repo, "--workflow", WORKFLOW_FILE, "--event",
                               "workflow_dispatch", "--json", "databaseId,displayTitle", "-L", "20"],
                              capture_output=True, text=True)
        mine = [r for r in json.loads(proc.stdout or "[]") if r.get("displayTitle") == title]
        if mine:
            run_id = str(mine[0]["databaseId"])
            break
        time.sleep(ctx.poll)
    if not run_id:
        raise Fail("dispatched host job did not appear")
    url = f"https://github.com/{ctx.gh_repo}/actions/runs/{run_id}"
    subprocess.run([ctx.gh_bin, "run", "watch", run_id, "-R", ctx.gh_repo, "--exit-status"], capture_output=True, text=True)
    log = subprocess.run([ctx.gh_bin, "run", "view", run_id, "-R", ctx.gh_repo, "--log"], capture_output=True, text=True).stdout
    events = []
    for line in log.splitlines():
        idx = line.find(MARKER)
        if idx >= 0 and line[idx + len(MARKER):].lstrip().startswith("{"):
            try:
                events.append(json.loads(line[idx + len(MARKER):].strip()))
            except ValueError:
                pass
    if not events:
        raise Fail(f"host job {action} emitted no result: {url}")
    ctx.audit(action="app-onboard-host", app=app["slug"], host_action=action, run=url,
              results=[e.get("result") for e in events])
    for event in events:
        event["run"] = url
    return events


class HomeboxBot:
    """Dedicated local Homebox user in the owner's existing group, no owner credential.

    Registration stays disabled. The host job inserts one single-use, 10-minute
    group invitation for the sole owner's group (after an online DB backup) using
    Homebox's own token hash; this tool registers the bot through the official
    POST /users/register, signs in, mints a long-lived API key, then the host job
    deletes the invitation and confirms the bot is in the owner's group.
    """

    ENV_KEYS = ("HOMEBOX_URL", "HOMEBOX_BOT_EMAIL", "HOMEBOX_BOT_PASSWORD",
                "HOMEBOX_BOT_API_KEY", "HOMEBOX_BOT_API_KEY_ID", "HOMEBOX_BOT_API_KEY_EXPIRES")
    RENEW_DAYS = 30

    def __init__(self, ctx: Ctx, app: dict):
        self.ctx, self.app, self.cfg = ctx, app, app["bot"]
        self.base = (ctx.service_url or self.cfg["base_url"]).rstrip("/") + "/api/v1"
        self.path = bot_file(ctx, app)

    def login(self, email: str, password: str) -> str:
        status, body = http_json("POST", self.base + "/users/login", body={"username": email, "password": password})
        return body["token"] if status == 200 and isinstance(body, dict) and body.get("token") else ""

    def me(self, token: str) -> dict | None:
        status, body = http_json("GET", self.base + "/users/self", token=token)
        if status == 200 and isinstance(body, dict):
            return body.get("item", body)
        return None

    def key_state(self, saved: dict) -> str:
        key = saved.get("HOMEBOX_BOT_API_KEY", "")
        if not key or self.me(key) is None:
            return "missing"
        try:
            expires = dt.datetime.fromisoformat(saved.get("HOMEBOX_BOT_API_KEY_EXPIRES", "").replace("Z", "+00:00"))
        except ValueError:
            return "renew"
        return "renew" if expires - dt.datetime.now(dt.timezone.utc) < dt.timedelta(days=self.RENEW_DAYS) else "ok"

    def mint_key(self, session: str, saved: dict) -> None:
        days = int(self.cfg.get("api_key_days", 365))
        expires = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days)).replace(microsecond=0)
        status, body = http_json("POST", self.base + "/users/self/api-keys", token=session,
                                 body={"name": "service-onboarding", "expiresAt": expires.isoformat().replace("+00:00", "Z")})
        if status != 201 or not isinstance(body, dict) or not body.get("token"):
            raise Fail(f"API key creation returned {status}")
        old_id = saved.get("HOMEBOX_BOT_API_KEY_ID", "")
        saved.update(HOMEBOX_BOT_API_KEY=body["token"], HOMEBOX_BOT_API_KEY_ID=str(body.get("id", "")),
                     HOMEBOX_BOT_API_KEY_EXPIRES=expires.isoformat().replace("+00:00", "Z"))
        write_env_file(self.path, self.ctx.secrets_root, saved)
        if old_id:
            http_json("DELETE", f"{self.base}/users/self/api-keys/{old_id}", token=session)

    def identity(self) -> bool:
        """Read-only host check: the Homebox owner's email equals an Authentik owner-group member's email."""
        ctx = self.ctx
        if ctx.dry_run and not ctx.check_identity:
            ctx.step("owner-identity", "would-check", "read-only host job: Homebox owner email vs Authentik group members "
                                                       "(emails never printed); runs on apply, or with --check-owner-identity")
            return True
        event = dispatch_host(ctx, self.app, "owner-check")[-1]
        result = event.get("result")
        if result == "match":
            ctx.step("owner-identity", "ok", "Homebox owner email matches an Authentik owner; OIDC links the existing account")
            return True
        detail = {"mismatch": "Homebox owner email is not among the Authentik owner group's emails; OIDC login would create "
                              "an empty second group. Fix one of the emails first",
                  "ambiguous": f"cannot pick the owner group ({event.get('detail', '')}); refusing"}.get(result, f"host job reported {result}")
        ctx.step("owner-identity", "blocked", f"{detail} ({event['run']})")
        return False

    def wait_ready(self) -> None:
        for _ in range(90):
            try:
                if http_json("GET", self.base + "/status")[0] == 200:
                    return
            except Fail:
                pass
            time.sleep(self.ctx.poll)
        raise Fail("Homebox did not come back after the host job restarted it")

    def run(self) -> None:
        ctx, cfg = self.ctx, self.cfg
        saved = read_env_file(self.path, ctx.secrets_root) or {}
        session = self.login(cfg["email"], saved["HOMEBOX_BOT_PASSWORD"]) if saved.get("HOMEBOX_BOT_PASSWORD") else ""
        if session:
            state = self.key_state(saved)
            if state == "ok":
                return ctx.step("bot-account", "ok", f"{cfg['email']} signs in; API key valid")
            if ctx.dry_run:
                return ctx.step("bot-account", "would-update", f"mint API key ({state})")
            self.mint_key(session, saved)
            ctx.audit(action="app-onboard-bot-key", app=self.app["slug"], reason=state)
            return ctx.step("bot-account", "updated", f"new API key in {self.path}")
        if not self.identity():
            return
        if ctx.dry_run:
            return ctx.step("bot-account", "would-create",
                            f"host job backs up the DB, adds one single-use {INVITE_MINUTES}-minute invitation for the sole owner's group; "
                            f"register {cfg['email']} via POST /users/register, mint an API key, then the host job deletes the invitation")
        original = dict(saved)
        password = saved.get("HOMEBOX_BOT_PASSWORD") or secrets.token_urlsafe(32)
        plaintext = base64.b32encode(secrets.token_bytes(32)).decode().rstrip("=")
        token_hash = hashlib.sha256(plaintext.encode()).hexdigest()
        saved = {"HOMEBOX_URL": cfg["base_url"].rstrip("/"), "HOMEBOX_BOT_EMAIL": cfg["email"], "HOMEBOX_BOT_PASSWORD": password}
        write_env_file(self.path, ctx.secrets_root, saved)
        # From the invitation dispatch on, bot-finish always runs (finally below), whatever fails.
        invite: dict = {}
        failure: BaseException | None = None
        finish: dict = {}
        try:
            invite = dispatch_host(ctx, self.app, "bot-invite", token_hash=token_hash, bot_email=cfg["email"])[-1]
            result = invite.get("result")
            if result == "bot-present":
                raise Fail(f"{cfg['email']} already exists in the owner's group but the stored password does not work; "
                           f"delete that user in Homebox and rerun, or restore {self.path} ({invite['run']})")
            if result != "created":
                raise Fail(f"host job refused to create the invitation: {result} ({invite['run']})")
            self.wait_ready()
            status, _ = http_json("POST", self.base + "/users/register", body={
                "token": plaintext, "name": cfg["name"], "email": cfg["email"], "password": password})
            if status not in (200, 201, 204):
                raise Fail(f"bot registration returned {status}")
            session = self.login(cfg["email"], password)
            if not session:
                raise Fail("the new bot could not sign in")
            self.mint_key(session, saved)
        except BaseException as exc:
            failure = exc
            if invite.get("result") != "created":
                # The invitation was not created, so leave the credential file as it was.
                if original:
                    write_env_file(self.path, ctx.secrets_root, original)
                else:
                    self.path.unlink(missing_ok=True)
        finally:
            # The invitation must be deleted and the container restarted whatever went
            # wrong mid-flow, including exceptions other than Fail (OSError, TimeoutError).
            # A failed cleanup is reported but never replaces the original error.
            try:
                finish = dispatch_host(ctx, self.app, "bot-finish", token_hash=token_hash, bot_email=cfg["email"])[-1]
            except BaseException as cleanup_exc:
                if failure is None:
                    raise
                failure.add_note(f"bot-finish cleanup also failed: {type(cleanup_exc).__name__}: {cleanup_exc}")
                print(f"authentik-sa: bot-finish cleanup also failed: {type(cleanup_exc).__name__}: {cleanup_exc}",
                      file=sys.stderr)
        if failure is not None:
            raise failure
        if finish.get("result") != "present":
            raise Fail(f"bot is not in the owner's group ({finish.get('result')}); inspect in Homebox ({finish['run']})")
        ctx.audit(action="app-onboard-bot-create", app=self.app["slug"], bot=cfg["email"], backup=invite.get("backup"))
        ctx.step("bot-account", "created", f"{cfg['email']} in the owner's group; DB backup {invite.get('backup')} on the host; "
                                           f"invitation deleted; credential in {self.path}")


class MealieBot:
    """Dedicated non-admin Mealie user. The host job talks to loopback Mealie.

    The box never calls the Access-protected public hostname. A stored token is
    reused on rerun. Rotation happens only when --rotate-client-secret is set.
    """

    def __init__(self, ctx: Ctx, app: dict):
        self.ctx, self.app, self.cfg = ctx, app, app["bot"]
        self.path = bot_file(ctx, app)

    def identity(self) -> bool:
        ctx = self.ctx
        if ctx.dry_run and not ctx.check_identity:
            ctx.step("owner-identity", "would-check",
                     f"read-only host job: confirm group {self.cfg['group']} and household {self.cfg['household']}")
            return True
        event = dispatch_host(ctx, self.app, "owner-check")[-1]
        if event.get("result") == "match":
            ctx.step("owner-identity", "ok",
                     f"group {self.cfg['group']} and household {self.cfg['household']} exist")
            return True
        ctx.step("owner-identity", "blocked",
                 f"live group or household does not match the manifest ({event.get('run', '')})")
        return False

    def run(self) -> None:
        ctx, cfg = self.ctx, self.cfg
        saved = read_secret_file(self.path, ctx.secrets_root)
        if saved and not ctx.rotate:
            if not self.identity():
                return
            return ctx.step("bot-account", "ok", f"{cfg['email']} token file present")
        if not self.identity():
            return
        if ctx.dry_run:
            action = "rotate" if ctx.rotate and saved else "create"
            return ctx.step("bot-account", "would-create" if action == "create" else "would-update",
                            f"host job {action}s {cfg['email']} on the Mac mini loopback and seals the API token")
        secret, public = x25519_keypair()
        handoff = ("rotate:" if ctx.rotate else "") + public.hex()
        invite = dispatch_host(ctx, self.app, "bot-invite", token_hash=handoff, bot_email=cfg["email"])[-1]
        result = invite.get("result")
        if result == "bot-present":
            raise Fail(f"{cfg['email']} already exists but the stored token is missing; "
                       f"rerun with --rotate-client-secret or restore {self.path} ({invite['run']})")
        if result not in ("created", "rotated") or not invite.get("sealed"):
            raise Fail(f"host job refused to provision the bot: {result} ({invite['run']})")
        token = open_sealed(secret, invite["sealed"]).decode()
        write_secret_file(self.path, ctx.secrets_root, token)
        finish = dispatch_host(ctx, self.app, "bot-finish", token_hash=public.hex(), bot_email=cfg["email"])[-1]
        if finish.get("result") != "present":
            raise Fail(f"bot flags are not the non-admin set ({finish.get('result')}); inspect in Mealie ({finish['run']})")
        ctx.audit(action="app-onboard-bot-create", app=self.app["slug"], bot=cfg["email"], rotated=ctx.rotate)
        ctx.step("bot-account", "updated" if result == "rotated" else "created",
                 f"{cfg['email']} non-admin; token in {self.path}")


ADAPTERS: dict[str, Callable] = {"homebox": HomeboxBot, "mealie": MealieBot}
STEPS = ("blueprint", "client-credentials", "authentik-provider", "service-oidc", "owner-identity", "bot-account")


def print_handoff(ctx: Ctx, app: dict) -> None:
    print("handoff")
    if app_auth(app) == AUTH_OIDC:
        print(f"  oidc client   {oidc_file(ctx, app)}  (OIDC_CLIENT_ID, OIDC_CLIENT_SECRET; Actions secrets mirror it)")
    if app.get("bot") and ctx.until in ("", "owner-identity", "bot-account"):
        path = bot_file(ctx, app)
        if app["bot"]["kind"] == "homebox":
            print(f"  bot account   {path}  ({', '.join(HomeboxBot.ENV_KEYS[:4])})")
            print(f"  use           set -a; . {path}; set +a   # then send $HOMEBOX_BOT_API_KEY as a Bearer token")
        else:
            print(f"  bot token     {path}")
            print(f"  use           send the file contents as an Authorization Bearer token")
    print("  values are never printed")


def onboard(ctx: Ctx, app: dict, apps: list[dict]) -> int:
    def stop() -> bool:
        return ctx.until != "" and any(name == ctx.until for name, _, _ in ctx.steps)

    if app_auth(app) == AUTH_OIDC:
        for step in (lambda: step_blueprint(ctx, apps), lambda: step_credentials(ctx, app),
                     lambda: step_idp(ctx, app), lambda: step_service_oidc(ctx, app)):
            if stop():
                break
            step()
    if app.get("bot") and not stop() and ctx.until in ("", "owner-identity", "bot-account"):
        adapter = ADAPTERS[app["bot"]["kind"]](ctx, app)
        if ctx.until == "owner-identity":
            adapter.identity()
        else:
            adapter.run()
    width = max((len(name) for name, _, _ in ctx.steps), default=12)
    mode = "dry run, nothing changed" if ctx.dry_run else "applied"
    print(f"app onboard {app['slug']} ({mode})")
    for name, state, detail in ctx.steps:
        print(f"  {name:<{width}}  {state:<13}  {detail}")
    print_handoff(ctx, app)
    return 1 if any(state == "blocked" for _, state, _ in ctx.steps) else 0
