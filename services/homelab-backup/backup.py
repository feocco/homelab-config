"""Homelab backups: nightly to the NAS, weekly encrypted archive to S3.

Two roles share this file (BACKUP_ROLE):

mac (container homelab-backup on the Mac mini)
  Nightly at BACKUP_AT: dump every Postgres and SQLite store from stores.json
  (generated from `storage:` in ops.yaml) into data/<service>/<store>/ as
  zstd files with a manifest; on BACKUP_FILES_WEEKDAY also archive the
  `files:` stores, and every night archive the `files:` stores named in
  BACKUP_NIGHTLY_FILES (comma-separated `service/name`). Keeps BACKUP_KEEP_LOCAL copies. Serves them read-only to
  the NAS over HTTP with a bearer token (GET /v1/inventory, /v1/file/...).

nas (container homelab-backup-nas on nasfeo), the primary backup target
  Nightly at BACKUP_AT: pull new Mac mini backups (sha256 checked), archive
  the NAS's own `files:` stores (stores-nas.json), and prune with GFS retention (daily, weekly,
  monthly). On BACKUP_OFFSITE_WEEKDAY: build one tar of the latest copy of
  every offsite store, compress with zstd -19, encrypt with age, and upload it
  to S3 db-backups/{weekly|monthly}/ in BACKUP_S3_STORAGE_CLASS. Restore drill
  from the NAS on BACKUP_DRILL_DAY each month, and from S3 in
  BACKUP_S3_DRILL_MONTHS.

Commands: serve | backup [--store S] [--files] | pull | offsite |
          drill [--store S] [--source local|s3] | restore --store S --to PATH | list
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import hmac
import http.client
import http.server
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import struct
import sys
import tarfile
import tempfile
import threading
import time
import traceback
import urllib.parse
import urllib.request
import zoneinfo
from compression import zstd
from pathlib import Path

ROLE = os.environ.get("BACKUP_ROLE", "mac")
APP_DIR = Path(__file__).resolve().parent
STORES_FILE = Path(os.environ.get("BACKUP_STORES_FILE", APP_DIR / "stores.json"))
DATA_DIR = Path(os.environ.get("BACKUP_DATA_DIR", "/app/data"))
STATE_FILE = DATA_DIR / "state.json"
TARGET_MARKER = ".maclabdata-target"
KEEP_LOCAL = int(os.environ.get("BACKUP_KEEP_LOCAL", "3"))
GFS = tuple(int(x) for x in os.environ.get("BACKUP_GFS", "14,8,12").split(","))
NIGHTLY_LEVEL = int(os.environ.get("BACKUP_ZSTD_LEVEL", "3"))
OFFSITE_LEVEL = int(os.environ.get("BACKUP_OFFSITE_ZSTD_LEVEL", "19"))
S3_PREFIX = "db-backups"
DOCKER_SOCKET = os.environ.get("DOCKER_SOCKET", "/var/run/docker.sock")
COUNT_TOLERANCE = 0.01
FILE_RE = re.compile(r"^\d{8}T\d{6}Z\.[a-z0-9.]+$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

COUNT_SQL = (
    "select table_schema || '.' || table_name, "
    "(xpath('/row/c/text()', query_to_xml(format('select count(*) as c from %I.%I', "
    "table_schema, table_name), false, true, '')))[1]::text::bigint "
    "from information_schema.tables where table_type = 'BASE TABLE' "
    "and table_schema not in ('pg_catalog', 'information_schema') order by 1"
)


def log(message: str) -> None:
    print(f"{dt.datetime.now().isoformat(timespec='seconds')} {message}", flush=True)


def utc_stamp(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now(dt.timezone.utc)).strftime("%Y%m%dT%H%M%SZ")


def stamp_time(stamp: str) -> dt.datetime:
    return dt.datetime.strptime(stamp[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc)


def load_stores() -> list[dict]:
    return json.loads(STORES_FILE.read_text())["stores"] if STORES_FILE.exists() else []


def store_id(store: dict) -> str:
    return f"{store['service']}/{store['name']}"


def target_marker_present() -> bool:
    """Mac mini copies must sit on MaclabData. Docker creates a missing bind
    source as an empty directory, so the marker is the proof the volume is
    the one Joe prepared. The NAS role keeps its own data dir and skips this."""
    return ROLE != "mac" or (DATA_DIR / TARGET_MARKER).is_file()


def last_success_stamp(state: dict | None = None) -> str | None:
    state = load_state() if state is None else state
    stamp = state.get("last_success_utc")
    if isinstance(stamp, str) and stamp:
        return stamp
    stamps = []
    for info in (state.get("stores") or {}).values():
        last = info.get("last_backup") or {}
        if last.get("ok") and last.get("created_utc"):
            stamps.append(last["created_utc"])
    return max(stamps) if stamps else None


def record_target_failure() -> dict:
    failure = {
        "ok": False,
        "error": f"RuntimeError: missing {TARGET_MARKER} in {DATA_DIR}",
        "at_utc": utc_stamp(),
    }
    try:
        state = load_state()
        state["last_failure"] = failure
        save_state(state)
    except OSError as exc:
        log(f"could not record last_failure: {exc}")
    return failure


def health_payload() -> tuple[int, dict]:
    body: dict = {"ok": True, "role": ROLE, "stores": len(load_stores())}
    if not target_marker_present():
        body["ok"] = False
        body["error"] = f"missing {TARGET_MARKER}"
        return 503, body
    return 200, body


def metrics_text() -> str:
    marker = 1 if target_marker_present() else 0
    stamp = last_success_stamp()
    try:
        success = stamp_time(stamp).timestamp() if stamp else 0.0
    except ValueError:
        success = 0.0
    return (
        "# HELP homelab_backup_target_ok 1 when the MaclabData marker is present.\n"
        "# TYPE homelab_backup_target_ok gauge\n"
        f"homelab_backup_target_ok {marker}\n"
        "# HELP homelab_backup_last_success_timestamp_seconds Unix time of the last successful backup.\n"
        "# TYPE homelab_backup_last_success_timestamp_seconds gauge\n"
        f"homelab_backup_last_success_timestamp_seconds {success:.0f}\n"
    )


def load_state() -> dict:
    return json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {"stores": {}}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(STATE_FILE)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def compress_file(src: Path, dst: Path, level: int) -> None:
    with open(src, "rb") as raw, zstd.open(dst, "wb", level=level) as packed:
        shutil.copyfileobj(raw, packed, 1 << 20)


def decompress_to(artifact: Path, dst: Path) -> None:
    """Write the raw content of an artifact (.zst, legacy .gz, or raw)."""
    if artifact.name.endswith(".zst"):
        opener = zstd.open
    elif artifact.name.endswith(".gz"):
        opener = gzip.open
    else:
        opener = open
    with opener(artifact, "rb") as packed, open(dst, "wb") as raw:
        shutil.copyfileobj(packed, raw, 1 << 20)


# --- Docker Engine API over the unix socket -------------------------------


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float = 900):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._path)
        self.sock = sock


def docker(method: str, path: str, body=None, content_type="application/json"):
    conn = _UnixConnection(DOCKER_SOCKET)
    headers = {}
    if body is not None and not isinstance(body, bytes):
        body = json.dumps(body).encode()
    if body is not None:
        headers["Content-Type"] = content_type
    conn.request(method, path, body=body, headers=headers)
    response = conn.getresponse()
    data = response.read()
    conn.close()
    if response.status >= 400:
        raise RuntimeError(f"docker {method} {path}: {response.status} {data[:300]!r}")
    return json.loads(data) if data and response.getheader("Content-Type", "").startswith("application/json") else data


def docker_exec(container: str, cmd: list[str], stdout_path: Path | None = None, level: int | None = None) -> tuple[int, bytes, bytes]:
    """Run cmd in container. Stream stdout to stdout_path (zstd when level is set)."""
    created = docker("POST", f"/containers/{container}/exec", {"AttachStdout": True, "AttachStderr": True, "Cmd": cmd})
    conn = _UnixConnection(DOCKER_SOCKET)
    conn.request("POST", f"/exec/{created['Id']}/start", body=json.dumps({"Detach": False, "Tty": False}), headers={"Content-Type": "application/json"})
    response = conn.getresponse()
    out = io.BytesIO()
    err = io.BytesIO()
    if stdout_path is None:
        sink = out
    elif level is None:
        sink = open(stdout_path, "wb")
    else:
        sink = zstd.open(stdout_path, "wb", level=level)
    try:
        while True:
            header = response.read(8)
            if len(header) < 8:
                break
            stream, size = header[0], struct.unpack(">I", header[4:])[0]
            remaining = size
            while remaining:
                chunk = response.read(min(remaining, 1 << 20))
                if not chunk:
                    break
                remaining -= len(chunk)
                (sink if stream == 1 else err).write(chunk)
    finally:
        if stdout_path is not None:
            sink.close()
        conn.close()
    exit_code = docker("GET", f"/exec/{created['Id']}/json")["ExitCode"]
    return exit_code, out.getvalue(), err.getvalue()


def parse_counts(text: str) -> dict[str, int]:
    counts = {}
    for line in text.splitlines():
        if "|" in line:
            table, count = line.rsplit("|", 1)
            counts[table] = int(count)
    return counts


def postgres_counts(container: str, user: str, database: str) -> dict[str, int]:
    code, out, err = docker_exec(container, ["psql", "-U", user, "-d", database, "-At", "-v", "ON_ERROR_STOP=1", "-c", COUNT_SQL])
    if code:
        raise RuntimeError(f"row counts failed in {container}: {err.decode(errors='replace')[:300]}")
    return parse_counts(out.decode())


# --- S3 (SigV4, stdlib only) ----------------------------------------------


def s3_config() -> dict | None:
    bucket = os.environ.get("BACKUP_S3_BUCKET", "")
    key_id = os.environ.get("AWS_ACCESS_KEY_ID", "")
    secret = os.environ.get("AWS_SECRET_ACCESS_KEY", "")
    if not (bucket and key_id and secret):
        return None
    return {"bucket": bucket, "key_id": key_id, "secret": secret, "region": os.environ.get("AWS_REGION", "us-east-1"), "storage_class": os.environ.get("BACKUP_S3_STORAGE_CLASS", "GLACIER_IR")}


def sigv4_headers(method: str, host: str, uri: str, headers: dict, payload_hash: str, now: dt.datetime, region: str, key_id: str, secret: str) -> dict:
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date = now.strftime("%Y%m%d")
    all_headers = {k.lower(): str(v).strip() for k, v in headers.items()}
    all_headers.update({"host": host, "x-amz-content-sha256": payload_hash, "x-amz-date": amz_date})
    names = sorted(all_headers)
    signed = ";".join(names)
    canonical = "\n".join([method, uri, "", "".join(f"{n}:{all_headers[n]}\n" for n in names), signed, payload_hash])
    scope = f"{date}/{region}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = ("AWS4" + secret).encode()
    for part in (date, region, "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    all_headers["authorization"] = f"AWS4-HMAC-SHA256 Credential={key_id}/{scope}, SignedHeaders={signed}, Signature={signature}"
    return all_headers


def s3_request(cfg: dict, method: str, key: str, path: Path) -> dict:
    """PUT the file at `path` to `key`, or GET `key` into `path`. Streams both
    ways, so a multi-GB archive never sits in memory (the NAS has 2 GB)."""
    host = f"{cfg['bucket']}.s3.{cfg['region']}.amazonaws.com"
    uri = "/" + urllib.parse.quote(key, safe="/-_.~")
    if method == "PUT":
        # If-None-Match: never overwrite an existing key (S3 conditional write;
        # the writer's policy may deny PUTs without it).
        extra = {"x-amz-server-side-encryption": "AES256", "x-amz-storage-class": cfg["storage_class"], "content-length": str(path.stat().st_size), "if-none-match": "*"}
        payload_hash = sha256_file(path)
    else:
        extra, payload_hash = {}, hashlib.sha256(b"").hexdigest()
    headers = sigv4_headers(method, host, uri, extra, payload_hash, dt.datetime.now(dt.timezone.utc), cfg["region"], cfg["key_id"], cfg["secret"])
    headers.pop("host")
    if method == "PUT":
        with open(path, "rb") as body:
            request = urllib.request.Request(f"https://{host}{uri}", data=body, method="PUT", headers=headers)
            with urllib.request.urlopen(request, timeout=3600) as response:
                return {"status": response.status, "etag": response.headers.get("ETag", "").strip('"'), "storage_class": cfg["storage_class"]}
    request = urllib.request.Request(f"https://{host}{uri}", method="GET", headers=headers)
    with urllib.request.urlopen(request, timeout=3600) as response, open(path, "wb") as out:
        shutil.copyfileobj(response, out, 1 << 20)
        return {"status": response.status, "storage_class": response.headers.get("x-amz-storage-class", "STANDARD")}


# --- Taking backups (Mac mini and NAS-local) -------------------------------


def store_dir(service: str, name: str) -> Path:
    if not (NAME_RE.match(service) and NAME_RE.match(name)):
        raise ValueError(f"bad store name {service}/{name}")
    return DATA_DIR / service / name


def sqlite_counts(conn: sqlite3.Connection) -> dict[str, int]:
    tables = [r[0] for r in conn.execute("select name from sqlite_master where type = 'table' and name not like 'sqlite_%' order by name")]
    return {t: conn.execute(f'select count(*) from "{t}"').fetchone()[0] for t in tables}


def backup_sqlite(store: dict, stamp: str, out_dir: Path) -> tuple[Path, dict]:
    source = Path(store["path"])
    if not source.exists():
        raise FileNotFoundError(f"{source} not found")
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "copy.sqlite3"
        src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
        dst = sqlite3.connect(copy)
        try:
            src.backup(dst)
        finally:
            src.close()
        check = dst.execute("PRAGMA integrity_check").fetchone()[0]
        counts = sqlite_counts(dst)
        dst.close()
        if check != "ok":
            raise RuntimeError(f"integrity_check on the copy: {check}")
        artifact = out_dir / f"{stamp}.sqlite3.zst"
        compress_file(copy, artifact, NIGHTLY_LEVEL)
    return artifact, {"counts": counts}


def backup_postgres(store: dict, stamp: str, out_dir: Path) -> tuple[Path, dict]:
    counts = postgres_counts(store["container"], store["user"], store["database"])
    artifact = out_dir / f"{stamp}.dump.zst"
    # -Z0: leave compression to zstd, which is far smaller than pg_dump's zlib.
    code, _, err = docker_exec(store["container"], ["pg_dump", "-U", store["user"], "-d", store["database"], "-Fc", "-Z0"], stdout_path=artifact, level=NIGHTLY_LEVEL)
    if code or artifact.stat().st_size == 0:
        artifact.unlink(missing_ok=True)
        raise RuntimeError(f"pg_dump exit {code}: {err.decode(errors='replace')[:300]}")
    image = docker("GET", f"/containers/{store['container']}/json")["Config"]["Image"]
    return artifact, {"counts": counts, "image": image}


def backup_files(source: Path, stamp: str, out_dir: Path) -> tuple[Path, dict]:
    if not source.exists():
        raise FileNotFoundError(f"{source} not found")
    artifact = out_dir / f"{stamp}.tar.zst"
    files = 0
    raw_bytes = 0
    with zstd.open(artifact, "wb", level=NIGHTLY_LEVEL) as packed, tarfile.open(fileobj=packed, mode="w|") as tar:
        paths = [source] if source.is_file() else sorted(source.rglob("*"))
        for path in paths:
            if path.is_file() and not path.is_symlink():
                tar.add(path, arcname=str(path.relative_to(source.parent)), recursive=False)
                files += 1
                raw_bytes += path.stat().st_size
    return artifact, {"files": files, "raw_bytes": raw_bytes}


def write_manifest(service: str, name: str, kind: str, artifact: Path, stamp: str, offsite: bool, extra: dict) -> dict:
    manifest = {"store": f"{service}/{name}", "service": service, "name": name, "kind": kind, "created_utc": stamp, "file": artifact.name, "bytes": artifact.stat().st_size, "sha256": sha256_file(artifact), "offsite": offsite, **extra}
    (artifact.parent / f"{stamp}.manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True))
    return manifest


def prune_keep_last(directory: Path, keep: int) -> None:
    stamps = sorted({p.name[:16] for p in directory.glob("*.manifest.json")})
    for stamp in stamps[:-keep] if keep > 0 else []:
        for path in directory.glob(f"{stamp}.*"):
            path.unlink()


def gfs_keep(stamps: list[str], daily: int, weekly: int, monthly: int) -> set[str]:
    """Newest stamp per day for `daily` days, per ISO week for `weekly`
    weeks, per month for `monthly` months."""
    keep: set[str] = set()
    for count, bucket in ((daily, lambda t: t.date()), (weekly, lambda t: t.isocalendar()[:2]), (monthly, lambda t: (t.year, t.month))):
        seen = []
        for stamp in sorted(stamps, reverse=True):
            key = bucket(stamp_time(stamp))
            if key not in seen:
                seen.append(key)
                if len(seen) > count:
                    break
                keep.add(stamp)
    return keep


def prune_gfs(directory: Path) -> int:
    stamps = sorted({p.name[:16] for p in directory.glob("*.manifest.json")})
    keep = gfs_keep(stamps, *GFS)
    removed = 0
    for stamp in stamps:
        if stamp not in keep:
            for path in directory.glob(f"{stamp}.*"):
                path.unlink()
            removed += 1
    return removed


def take_backup(store: dict) -> dict:
    out_dir = store_dir(store["service"], store["name"])
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = utc_stamp()
    started = time.monotonic()
    if store["kind"] == "sqlite":
        artifact, extra = backup_sqlite(store, stamp, out_dir)
    elif store["kind"] == "postgres":
        artifact, extra = backup_postgres(store, stamp, out_dir)
    else:
        artifact, extra = backup_files(Path(store["path"]), stamp, out_dir)
    manifest = write_manifest(store["service"], store["name"], store["kind"], artifact, stamp, store.get("offsite", True), extra)
    if ROLE == "mac":
        prune_keep_last(out_dir, KEEP_LOCAL)
    return {"ok": True, "created_utc": stamp, "bytes": manifest["bytes"], "seconds": round(time.monotonic() - started, 1)}


def run_stores(stores: list[dict], label: str) -> dict:
    if not target_marker_present():
        failure = record_target_failure()
        log(f"{label} FAILED target: {failure['error']}")
        return {"target": failure}
    state = load_state()
    summary = {}
    for store in stores:
        sid = store_id(store)
        try:
            result = take_backup(store)
            log(f"{label} ok {sid} {result['bytes']} bytes")
        except Exception as exc:  # one store failing must not stop the rest
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "at_utc": utc_stamp()}
            log(f"{label} FAILED {sid}: {result['error']}")
            traceback.print_exc()
        state["stores"].setdefault(sid, {})["last_backup" if result["ok"] else "last_failure"] = result
        if not result["ok"]:
            state["last_failure"] = result
        summary[sid] = result
    state[f"last_{label}_utc"] = utc_stamp()
    if label == "backup" and summary and all(item.get("ok") for item in summary.values()):
        state["last_success_utc"] = state[f"last_{label}_utc"]
    save_state(state)
    return summary


def select(stores: list[dict], only: str | None) -> list[dict]:
    return [s for s in stores if not only or only in (store_id(s), s["name"], s["service"])]


# --- Mac mini: serve backups to the NAS -------------------------------------


def latest_manifests() -> list[dict]:
    found = []
    for manifest_path in sorted(DATA_DIR.glob("*/*/*.manifest.json")):
        manifest = json.loads(manifest_path.read_text())
        service, _, name = manifest["store"].partition("/")
        manifest.setdefault("service", service)  # manifests written before the NAS move
        manifest.setdefault("name", name)
        manifest.setdefault("offsite", True)
        found.append(manifest)
    latest: dict[str, dict] = {}
    for manifest in found:
        if manifest["store"] not in latest or manifest["created_utc"] > latest[manifest["store"]]["created_utc"]:
            latest[manifest["store"]] = manifest
    return sorted(latest.values(), key=lambda m: m["store"])


class PullHandler(http.server.BaseHTTPRequestHandler):
    server_version = "homelab-backup"

    def log_message(self, fmt, *args):  # quiet access log; errors still print
        pass

    def _authorized(self) -> bool:
        token = os.environ.get("BACKUP_PULL_TOKEN", "")
        given = self.headers.get("Authorization", "")
        return bool(token) and hmac.compare_digest(given.encode(), f"Bearer {token}".encode())

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        if path == "/health":
            status, payload = health_payload()
            return self._json(status, payload)
        if path == "/metrics":
            body = metrics_text().encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return None
        if not self._authorized():
            return self._json(401, {"error": "unauthorized"})
        if path == "/v1/inventory":
            return self._json(200, {"manifests": latest_manifests()})
        match = re.fullmatch(r"/v1/file/([a-z0-9-]+)/([a-z0-9-]+)/([^/]+)", path)
        if match and FILE_RE.match(match.group(3)):
            target = store_dir(match.group(1), match.group(2)) / match.group(3)
            if target.is_file():
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(target.stat().st_size))
                self.end_headers()
                with open(target, "rb") as fh:
                    shutil.copyfileobj(fh, self.wfile, 1 << 20)
                return None
        return self._json(404, {"error": "not found"})


def start_pull_server() -> None:
    port = int(os.environ.get("BACKUP_HTTP_PORT", "8108"))
    server = http.server.ThreadingHTTPServer(("0.0.0.0", port), PullHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"pull server on :{port} (token {'set' if os.environ.get('BACKUP_PULL_TOKEN') else 'missing: every pull is refused'})")


# --- NAS: pull, offsite archive ----------------------------------------------


def pull_request(path: str):
    url = os.environ.get("BACKUP_PULL_URL", "").rstrip("/") + path
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {os.environ.get('BACKUP_PULL_TOKEN', '')}"})
    return urllib.request.urlopen(request, timeout=600)


def pull() -> dict:
    with pull_request("/v1/inventory") as response:
        manifests = json.loads(response.read())["manifests"]
    summary = {}
    for manifest in manifests:
        sid = manifest["store"]
        out_dir = store_dir(manifest["service"], manifest["name"])
        target = out_dir / manifest["file"]
        try:
            if FILE_RE.match(manifest["file"]) is None:
                raise ValueError(f"bad file name {manifest['file']!r}")
            if target.exists() and sha256_file(target) == manifest["sha256"]:
                summary[sid] = {"ok": True, "skipped": "already pulled", "created_utc": manifest["created_utc"]}
                continue
            out_dir.mkdir(parents=True, exist_ok=True)
            partial = target.with_name(target.name + ".part")
            with pull_request(f"/v1/file/{manifest['service']}/{manifest['name']}/{manifest['file']}") as response, open(partial, "wb") as fh:
                shutil.copyfileobj(response, fh, 1 << 20)
            if sha256_file(partial) != manifest["sha256"]:
                partial.unlink()
                raise RuntimeError("sha256 mismatch after download")
            partial.replace(target)
            (out_dir / f"{manifest['created_utc']}.manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True))
            summary[sid] = {"ok": True, "created_utc": manifest["created_utc"], "bytes": manifest["bytes"]}
            log(f"pull ok {sid} {manifest['bytes']} bytes")
        except Exception as exc:
            summary[sid] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            log(f"pull FAILED {sid}: {summary[sid]['error']}")
    return summary


def local_latest() -> list[tuple[dict, Path]]:
    return [(m, store_dir(m["service"], m["name"]) / m["file"]) for m in latest_manifests()]


class FrameWriter(io.RawIOBase):
    """zstd writer that can change level between tar members by starting a new
    frame. Concatenated frames are one valid .zst stream (`zstd -d` reads it)."""

    def __init__(self, fh, level: int):
        self.fh = fh
        self.level = level
        self.compressor = zstd.ZstdCompressor(level=level)

    def set_level(self, level: int) -> None:
        if level != self.level:
            self.fh.write(self.compressor.flush(zstd.ZstdCompressor.FLUSH_FRAME))
            self.level = level
            self.compressor = zstd.ZstdCompressor(level=level)

    def writable(self) -> bool:
        return True

    def write(self, data) -> int:
        self.fh.write(self.compressor.compress(bytes(data)))
        return len(data)

    def close(self) -> None:
        if not self.closed:
            self.fh.write(self.compressor.flush(zstd.ZstdCompressor.FLUSH_FRAME))
        super().close()


def incompressible(manifest: dict) -> bool:
    """Media (mp3, jpeg) that zstd -3 could not shrink by 10%: -19 would burn
    CPU on the NAS for nothing."""
    return manifest["kind"] == "files" and manifest.get("raw_bytes", 0) > 0 and manifest["bytes"] >= 0.9 * manifest["raw_bytes"]


def build_offsite_archive(workdir: Path) -> tuple[Path, list[dict]]:
    """One tar of the raw latest copy of every offsite store: zstd -19 for
    databases and text, zstd -3 for already-compressed media."""
    archive = workdir / "offsite.tar.zst"
    included = []
    with open(archive, "wb") as fh, FrameWriter(fh, OFFSITE_LEVEL) as packed, tarfile.open(fileobj=packed, mode="w|") as tar:
        for manifest, artifact in local_latest():
            if not manifest.get("offsite", True):
                continue
            packed.set_level(NIGHTLY_LEVEL if incompressible(manifest) else OFFSITE_LEVEL)
            raw = workdir / "member"
            decompress_to(artifact, raw)
            raw_name = re.sub(r"\.(zst|gz)$", "", manifest["file"])
            tar.add(raw, arcname=f"{manifest['store']}/{raw_name}")
            info = tarfile.TarInfo(f"{manifest['store']}/{manifest['created_utc']}.manifest.json")
            body = json.dumps(manifest, sort_keys=True).encode()
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
            raw.unlink()
            included.append(manifest)
    return archive, included


def offsite(force_monthly: bool | None = None) -> dict:
    cfg = s3_config()
    recipient = os.environ.get("BACKUP_AGE_RECIPIENT", "")
    if not cfg or not recipient:
        log("offsite skipped: S3 settings or BACKUP_AGE_RECIPIENT missing")
        return {"offsite": {"ok": False, "skipped": "not configured"}}
    import pyrage  # installed with hashes at container start (requirements-nas.txt)

    now = dt.datetime.now(dt.timezone.utc)
    monthly = force_monthly if force_monthly is not None else now.day <= 7
    key = f"{S3_PREFIX}/{'monthly' if monthly else 'weekly'}/{utc_stamp(now)}.tar.zst.age"
    started = time.monotonic()
    with tempfile.TemporaryDirectory(dir=DATA_DIR) as tmp:
        archive, included = build_offsite_archive(Path(tmp))
        sealed = Path(tmp) / "offsite.tar.zst.age"
        pyrage.encrypt_file(str(archive), str(sealed), [pyrage.x25519.Recipient.from_str(recipient)])
        archive.unlink()
        size, digest = sealed.stat().st_size, sha256_file(sealed)
        put = s3_request(cfg, "PUT", key, sealed)
    result = {"ok": True, "key": key, "bytes": size, "sha256": digest, "etag": put.get("etag"), "stores": len(included), "storage_class": cfg["storage_class"], "created_utc": utc_stamp(now), "seconds": round(time.monotonic() - started)}
    state = load_state()
    state["last_offsite"] = result
    save_state(state)
    log(f"offsite ok {key} {size} bytes, {len(included)} stores, {cfg['storage_class']}")
    return {"offsite": result}


# --- Restore and drill -----------------------------------------------------


def compare_counts(expected: dict[str, int], actual: dict[str, int], exact: bool) -> dict:
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    diffs = {t: (expected[t], actual[t]) for t in expected if t in actual and expected[t] != actual[t]}
    total_expected = sum(expected.values())
    total_actual = sum(actual.get(t, 0) for t in expected)
    allowed = 0 if exact else max(10, int(total_expected * COUNT_TOLERANCE))
    ok = not missing and not extra and abs(total_expected - total_actual) <= allowed and (not exact or not diffs)
    return {"ok": ok, "tables": len(expected), "rows_expected": total_expected, "rows_restored": total_actual, "missing_tables": missing, "extra_tables": extra, "differing_tables": {t: list(v) for t, v in list(diffs.items())[:10]}}


def drill_sqlite(raw: Path, manifest: dict) -> dict:
    conn = sqlite3.connect(raw)
    try:
        check = conn.execute("PRAGMA integrity_check").fetchone()[0]
        counts = sqlite_counts(conn)
    finally:
        conn.close()
    result = compare_counts(manifest["counts"], counts, exact=True)
    result["integrity_check"] = check
    result["ok"] = result["ok"] and check == "ok"
    return result


def drill_files(raw: Path, manifest: dict) -> dict:
    with tarfile.open(raw, "r:") as tar:
        members = [m for m in tar.getmembers() if m.isfile()]
    total = sum(m.size for m in members)
    ok = len(members) == manifest["files"] and total == manifest["raw_bytes"]
    return {"ok": ok, "files_expected": manifest["files"], "files_restored": len(members), "bytes_expected": manifest["raw_bytes"], "bytes_restored": total}


def ensure_image(image: str) -> None:
    try:
        docker("GET", f"/images/{urllib.parse.quote(image, safe='')}/json")
    except RuntimeError:
        name, _, tag = image.rpartition(":") if ":" in image.split("/")[-1] else (image, "", "latest")
        docker("POST", f"/images/create?fromImage={urllib.parse.quote(name)}&tag={urllib.parse.quote(tag or 'latest')}")


def drill_postgres(raw: Path, manifest: dict) -> dict:
    ensure_image(manifest["image"])
    name = f"homelab-backup-drill-{manifest['name']}-{int(time.time())}"
    spec = {
        "Image": manifest["image"],
        "Env": ["POSTGRES_USER=drill", "POSTGRES_DB=drill", "POSTGRES_HOST_AUTH_METHOD=trust"],
        "Labels": {"homelab-backup-drill": "true"},
        "HostConfig": {"NetworkMode": "none"},
    }
    docker("POST", f"/containers/create?name={name}", spec)
    try:
        docker("POST", f"/containers/{name}/start")
        deadline = time.monotonic() + 180
        while docker_exec(name, ["pg_isready", "-h", "127.0.0.1", "-U", "drill", "-d", "drill"])[0] != 0:
            if time.monotonic() > deadline:
                raise TimeoutError("scratch Postgres did not become ready")
            time.sleep(2)
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            info = tarfile.TarInfo("restore.dump")
            info.size = raw.stat().st_size
            info.mode = 0o644
            with open(raw, "rb") as fh:
                tar.addfile(info, fh)
        docker("PUT", f"/containers/{name}/archive?path=/tmp", archive.getvalue(), content_type="application/x-tar")
        code, _, err = docker_exec(name, ["pg_restore", "--no-owner", "--no-privileges", "-U", "drill", "-d", "drill", "/tmp/restore.dump"])
        result = compare_counts(manifest["counts"], postgres_counts(name, "drill", "drill"), exact=False)
        result["pg_restore_exit"] = code
        result["pg_restore_errors"] = [line for line in err.decode(errors="replace").splitlines() if "error" in line.lower()][:5]
        return result
    finally:
        docker("DELETE", f"/containers/{name}?force=true&v=true")


def cleanup_stale_drills() -> None:
    filters = urllib.parse.quote(json.dumps({"label": ["homelab-backup-drill=true"]}))
    for container in docker("GET", f"/containers/json?all=true&filters={filters}"):
        docker("DELETE", f"/containers/{container['Id']}?force=true&v=true")


def drill_one(raw: Path, manifest: dict) -> dict:
    if manifest["kind"] == "sqlite":
        return drill_sqlite(raw, manifest)
    if manifest["kind"] == "postgres":
        return drill_postgres(raw, manifest)
    return drill_files(raw, manifest)


def drill_items_local(only: str | None):
    for manifest, artifact in local_latest():
        if only and only not in (manifest["store"], manifest["name"], manifest["service"]):
            continue
        if sha256_file(artifact) != manifest["sha256"]:
            yield manifest, None, "checksum mismatch"
            continue
        yield manifest, artifact, f"local:{manifest['store']}/{manifest['file']}"


def run_drill(only: str | None = None, source: str = "local") -> dict:
    state = load_state()
    if os.path.exists(DOCKER_SOCKET):
        cleanup_stale_drills()
    summary = {}
    with tempfile.TemporaryDirectory(dir=DATA_DIR) as tmp:
        work = Path(tmp)
        if source == "s3":
            items = list(drill_items_s3(work, state))
        else:
            items = list(drill_items_local(only))
        for manifest, artifact, origin in items:
            sid = manifest["store"]
            try:
                if artifact is None:
                    raise RuntimeError(origin)
                raw = work / "raw"
                decompress_to(artifact, raw)
                result = drill_one(raw, manifest)
                raw.unlink()
                result.update({"source": origin, "backup_utc": manifest["created_utc"]})
            except Exception as exc:
                result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                traceback.print_exc()
            result["at_utc"] = utc_stamp()
            log(f"drill[{source}] {'ok' if result['ok'] else 'FAILED'} {sid} {json.dumps(result, sort_keys=True)}")
            state["stores"].setdefault(sid, {})[f"last_drill_{source}"] = result
            summary[sid] = result
    if not summary:
        summary["(none)"] = {"ok": False, "error": f"nothing to drill from {source}"}
    save_state(state)
    return summary


def drill_items_s3(work: Path, state: dict):
    cfg = s3_config()
    identity = os.environ.get("BACKUP_AGE_IDENTITY", "")
    key = state.get("last_offsite", {}).get("key")
    if not (cfg and identity and key):
        raise RuntimeError("S3 drill needs S3 settings, BACKUP_AGE_IDENTITY and a previous offsite upload")
    import pyrage

    sealed = work / "offsite.tar.zst.age"
    got = s3_request(cfg, "GET", key, sealed)
    log(f"downloaded {key} ({sealed.stat().st_size} bytes, {got['storage_class']})")
    if sha256_file(sealed) != state["last_offsite"]["sha256"]:
        raise RuntimeError("offsite archive checksum mismatch")
    archive = work / "offsite.tar.zst"
    pyrage.decrypt_file(str(sealed), str(archive), [pyrage.x25519.Identity.from_str(identity)])
    sealed.unlink()
    extract = work / "extract"
    with zstd.open(archive, "rb") as packed, tarfile.open(fileobj=packed, mode="r|") as tar:
        tar.extractall(extract, filter="data")
    archive.unlink()
    for manifest_path in sorted(extract.glob("*/*/*.manifest.json")):
        manifest = json.loads(manifest_path.read_text())
        raw_name = re.sub(r"\.(zst|gz)$", "", manifest["file"])
        yield manifest, manifest_path.parent / raw_name, f"s3:{key}"


def restore(store_name: str, destination: Path) -> None:
    matches = [(m, a) for m, a in local_latest() if store_name in (m["store"], m["name"])]
    if len(matches) != 1:
        raise SystemExit(f"store {store_name!r} matched {len(matches)} stores")
    manifest, artifact = matches[0]
    if destination.exists():
        raise SystemExit(f"{destination} exists; refusing to overwrite")
    if sha256_file(artifact) != manifest["sha256"]:
        raise SystemExit("checksum mismatch; pick an older copy by hand")
    decompress_to(artifact, destination)
    log(f"restored {manifest['store']} backup {manifest['created_utc']} to {destination}")
    hints = {"postgres": f"pg_restore --no-owner -U <user> -d <empty database> {destination}", "files": f"tar -xf {destination} -C <empty dir>", "sqlite": "stop the owning service, then swap the file in"}
    print(f"Next: {hints[manifest['kind']]}")


# --- Reporting and the nightly loop ----------------------------------------


def report(kind: str, summary: dict) -> None:
    failed = sorted(sid for sid, r in summary.items() if not r.get("ok") and not r.get("skipped"))
    url = os.environ.get("HOMELAB_FUNCTIONS_URL", "")
    token = os.environ.get("HOMELAB_FUNCTIONS_TOKEN", "")
    if not (url and token):
        return
    text = f"{ROLE} {kind}: {len(summary) - len(failed)}/{len(summary)} ok" + (f"; failed: {', '.join(failed)}" if failed else "")

    def post(path: str, payload: dict) -> None:
        request = urllib.request.Request(url.rstrip("/") + path, data=json.dumps(payload).encode(), method="POST", headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            urllib.request.urlopen(request, timeout=20).read()
        except Exception as exc:
            log(f"report to homelab-functions failed: {exc}")

    if kind.startswith("drill") or kind == "offsite" or failed:
        post("/v1/workflow-reports", {"workflow_slug": f"homelab-backup-{kind}", "summary": text, "source": f"homelab-backup-{ROLE}", "event": {"results": summary}})
    if failed:
        post("/v1/notify/joe", {"title": f"Homelab backup {kind} failed", "message": text, "tag": f"homelab-backup-{kind}"})


def next_run(now: dt.datetime, at: str) -> dt.datetime:
    hour, minute = (int(x) for x in at.split(":"))
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return candidate if candidate > now else candidate + dt.timedelta(days=1)


def files_due(stores: list[dict], today: dt.datetime) -> list[dict]:
    """Files stores to archive tonight: all of them on BACKUP_FILES_WEEKDAY, plus the
    `service/name` stores listed in BACKUP_NIGHTLY_FILES every night."""
    weekly = today.weekday() == int(os.environ.get("BACKUP_FILES_WEEKDAY", "6"))
    nightly = {name.strip() for name in os.environ.get("BACKUP_NIGHTLY_FILES", "").split(",") if name.strip()}
    return [s for s in stores if s["kind"] == "files" and (weekly or f"{s['service']}/{s['name']}" in nightly)]


def nightly_mac(today: dt.datetime) -> None:
    stores = load_stores()
    report("backup", run_stores([s for s in stores if s["kind"] != "files"], "backup"))
    files = files_due(stores, today)
    if files:
        report("files", run_stores(files, "files"))


def nightly_nas(today: dt.datetime) -> None:
    report("pull", pull())
    report("nas-local", run_stores(load_stores(), "nas-local"))
    removed = sum(prune_gfs(d) for d in DATA_DIR.glob("*/*") if d.is_dir())
    log(f"GFS prune removed {removed} old backups")
    if today.weekday() == int(os.environ.get("BACKUP_OFFSITE_WEEKDAY", "6")):
        try:
            report("offsite", offsite())
        except Exception as exc:
            report("offsite", {"offsite": {"ok": False, "error": f"{type(exc).__name__}: {exc}"}})
    if today.day == int(os.environ.get("BACKUP_DRILL_DAY", "1")):
        report("drill-nas", run_drill(source="local"))
        if today.month in {int(m) for m in os.environ.get("BACKUP_S3_DRILL_MONTHS", "1,4,7,10").split(",")}:
            if not (s3_config() and os.environ.get("BACKUP_AGE_IDENTITY") and load_state().get("last_offsite")):
                log("drill-s3 skipped: S3 not configured or no offsite upload yet")
                return
            try:
                report("drill-s3", run_drill(source="s3"))
            except Exception as exc:
                report("drill-s3", {"s3": {"ok": False, "error": f"{type(exc).__name__}: {exc}"}})


def serve() -> None:
    tz = zoneinfo.ZoneInfo(os.environ.get("TZ", "America/New_York"))
    at = os.environ.get("BACKUP_AT", "03:30" if ROLE == "mac" else "04:30")
    if ROLE == "mac":
        start_pull_server()
    log(f"homelab-backup role={ROLE} nightly at {at}, s3={'on' if s3_config() else 'off'}")
    while True:
        target = next_run(dt.datetime.now(tz), at)
        log(f"next run at {target.isoformat()}")
        time.sleep(max(1, (target - dt.datetime.now(tz)).total_seconds()))
        today = dt.datetime.now(tz)
        try:
            (nightly_mac if ROLE == "mac" else nightly_nas)(today)
        except Exception as exc:
            traceback.print_exc()
            report("nightly", {"nightly": {"ok": False, "error": f"{type(exc).__name__}: {exc}"}})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Homelab backups")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve")
    sub.add_parser("list")
    sub.add_parser("pull")
    o = sub.add_parser("offsite")
    o.add_argument("--monthly", action="store_true")
    b = sub.add_parser("backup")
    b.add_argument("--store")
    b.add_argument("--files", action="store_true", help="include files: stores")
    d = sub.add_parser("drill")
    d.add_argument("--store")
    d.add_argument("--source", choices=["local", "s3"], default="local")
    r = sub.add_parser("restore")
    r.add_argument("--store", required=True)
    r.add_argument("--to", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command == "serve":
        serve()
        return 0
    if args.command == "list":
        for store in load_stores():
            print(store_id(store), store["kind"], "offsite" if store.get("offsite", True) else "nas-only")
        return 0
    if args.command == "restore":
        restore(args.store, args.to)
        return 0
    if args.command == "backup":
        stores = select([s for s in load_stores() if args.files or s["kind"] != "files" or ROLE == "nas"], args.store)
        summary = run_stores(stores, "backup")
    elif args.command == "pull":
        summary = pull()
    elif args.command == "offsite":
        summary = offsite(force_monthly=True if args.monthly else None)
    else:
        summary = run_drill(args.store, args.source)
    report(args.command if args.command != "drill" else f"drill-{args.source}", summary)
    return 0 if summary and all(r.get("ok") for r in summary.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
