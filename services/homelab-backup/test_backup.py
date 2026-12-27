"""Offline tests for backup.py (Python 3.14+). Run: python3 services/homelab-backup/test_backup.py"""
import datetime as dt
import http.server
import io
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENV_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "BACKUP_S3_BUCKET", "HOMELAB_FUNCTIONS_TOKEN", "BACKUP_PULL_TOKEN", "BACKUP_PULL_URL", "BACKUP_AGE_RECIPIENT", "BACKUP_AGE_IDENTITY")

try:
    import pyrage
except ImportError:  # CI installs only stdlib; the NAS image installs pyrage with hashes
    pyrage = None


def load(data_dir: Path, stores_file: Path, role: str = "mac", name: str = "backup_under_test"):
    os.environ["BACKUP_DATA_DIR"] = str(data_dir)
    os.environ["BACKUP_STORES_FILE"] = str(stores_file)
    os.environ["BACKUP_ROLE"] = role
    os.environ["DOCKER_SOCKET"] = str(data_dir / "no-docker.sock")
    for key in ENV_KEYS:
        os.environ.pop(key, None)
    spec = importlib.util.spec_from_file_location(name, HERE / "backup.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = self.root / "live.sqlite3"
        conn = sqlite3.connect(self.db)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("create table notifications (id integer primary key, body text)")
        conn.executemany("insert into notifications (body) values (?)", [("a",), ("b",), ("c",)])
        conn.execute("create table actions (id integer primary key)")
        conn.commit()
        self.live = conn
        self.files = self.root / "media"
        (self.files / "sub").mkdir(parents=True)
        (self.files / "a.txt").write_text("hello " * 100)
        (self.files / "sub" / "b.bin").write_bytes(os.urandom(2048))
        self.audio = self.root / "library"
        self.audio.mkdir()
        (self.audio / "song.mp3").write_bytes(os.urandom(4096))
        self.clips = self.root / "clips"
        self.clips.mkdir()
        (self.clips / "clip.mp3").write_bytes(os.urandom(200_000))
        self.stores = self.root / "stores.json"
        self.stores.write_text(json.dumps({"stores": [
            {"service": "svc", "name": "live", "kind": "sqlite", "path": str(self.db)},
            {"service": "svc", "name": "media", "kind": "files", "path": str(self.files)},
            {"service": "radio", "name": "library", "kind": "files", "path": str(self.audio), "offsite": False},
            {"service": "radio", "name": "clips", "kind": "files", "path": str(self.clips)},
        ]}))
        self.data = self.root / "mac-data"
        self.data.mkdir()
        self.backup = load(self.data, self.stores)

    def tearDown(self):
        self.live.close()
        self.tmp.cleanup()


class MacMini(Fixture):
    def test_backup_then_drill_matches_counts_exactly(self):
        result = self.backup.run_stores(self.backup.load_stores(), "backup")["svc/live"]
        self.assertTrue(result["ok"], result)
        manifest = json.loads(next((self.data / "svc" / "live").glob("*.manifest.json")).read_text())
        self.assertEqual(manifest["counts"], {"actions": 0, "notifications": 3})
        self.assertTrue(manifest["file"].endswith(".sqlite3.zst"))
        drill = self.backup.run_drill()["svc/live"]
        self.assertTrue(drill["ok"], drill)
        self.assertEqual(drill["rows_restored"], 3)
        self.assertEqual(drill["integrity_check"], "ok")
        self.assertTrue(drill["source"].startswith("local:"))

    def test_files_store_round_trip(self):
        self.backup.run_stores(self.backup.load_stores(), "backup")
        drill = self.backup.run_drill(only="svc/media")["svc/media"]
        self.assertTrue(drill["ok"], drill)
        self.assertEqual(drill["files_restored"], 2)
        target = self.root / "media.tar"
        self.backup.restore("svc/media", target)
        import tarfile
        with tarfile.open(target) as tar:
            self.assertEqual(sorted(tar.getnames()), ["media/a.txt", "media/sub/b.bin"])

    def test_files_backup_archives_the_store_path_only(self):
        """A parent-directory mount makes sibling dirs visible. They are not files stores."""
        data = self.root / "pirate-data"
        library = data / "library"
        library.mkdir(parents=True)
        (library / "song.mp3").write_bytes(b"audio")
        (data / "state.json").write_text("{}\n")
        (data / "postgres").mkdir()
        (data / "postgres" / "PG_VERSION").write_text("17\n")
        (data / "playwright-profile").mkdir()
        (data / "playwright-profile" / "Cookies").write_text("session")
        state_out = self.root / "state-out"
        library_out = self.root / "library-out"
        state_out.mkdir()
        library_out.mkdir()
        _, state_meta = self.backup.backup_files(data / "state.json", "20261206T083000Z", state_out)
        _, library_meta = self.backup.backup_files(library, "20261206T083100Z", library_out)
        self.assertEqual(state_meta, {"files": 1, "raw_bytes": 3})
        self.assertEqual(library_meta["files"], 1)
        from compression import zstd
        import tarfile

        def names(artifact: Path) -> list[str]:
            with zstd.open(artifact, "rb") as packed, tarfile.open(fileobj=packed, mode="r|") as tar:
                return tar.getnames()

        self.assertEqual(names(state_out / "20261206T083000Z.tar.zst"), ["state.json"])
        self.assertEqual(names(library_out / "20261206T083100Z.tar.zst"), ["library/song.mp3"])

    def test_restore_writes_a_usable_copy_and_refuses_to_overwrite(self):
        self.backup.run_stores(self.backup.load_stores(), "backup")
        target = self.root / "restored.sqlite3"
        self.backup.restore("svc/live", target)
        self.assertEqual(sqlite3.connect(target).execute("select count(*) from notifications").fetchone()[0], 3)
        with self.assertRaises(SystemExit):
            self.backup.restore("svc/live", target)

    def test_tampered_backup_fails_the_drill(self):
        self.backup.run_stores(self.backup.load_stores(), "backup")
        artifact = next((self.data / "svc" / "live").glob("*.sqlite3.zst"))
        artifact.write_bytes(artifact.read_bytes() + b"x")
        self.assertFalse(self.backup.run_drill()["svc/live"]["ok"])

    def test_missing_store_fails_without_stopping_others(self):
        self.db.rename(self.db.with_suffix(".gone"))
        summary = self.backup.run_stores(self.backup.load_stores(), "backup")
        self.assertFalse(summary["svc/live"]["ok"])
        self.assertIn("not found", summary["svc/live"]["error"])
        self.assertTrue(summary["svc/media"]["ok"])

    def test_keeps_only_the_last_local_copies(self):
        directory = self.data / "svc" / "live"
        directory.mkdir(parents=True)
        for stamp in ("20260101T000000Z", "20260102T000000Z", "20260103T000000Z"):
            (directory / f"{stamp}.sqlite3.zst").write_bytes(b"")
            (directory / f"{stamp}.manifest.json").write_text("{}")
        self.backup.prune_keep_last(directory, 2)
        self.assertEqual(sorted(p.name[:16] for p in directory.glob("*.manifest.json")), ["20260102T000000Z", "20260103T000000Z"])

    def test_legacy_gzip_manifest_still_restores(self):
        import gzip
        import hashlib
        directory = self.data / "svc" / "live"
        directory.mkdir(parents=True)
        copy = self.root / "copy.sqlite3"
        dst = sqlite3.connect(copy)
        self.live.backup(dst)
        dst.close()
        artifact = directory / "20261129T083000Z.sqlite3.gz"
        artifact.write_bytes(gzip.compress(copy.read_bytes()))
        (directory / "20261129T083000Z.manifest.json").write_text(json.dumps({"store": "svc/live", "kind": "sqlite", "created_utc": "20261129T083000Z", "file": artifact.name, "bytes": artifact.stat().st_size, "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(), "counts": {"actions": 0, "notifications": 3}}))
        self.assertTrue(self.backup.run_drill(only="svc/live")["svc/live"]["ok"])


class FilesSchedule(Fixture):
    monday = dt.datetime(2026, 1, 5)
    sunday = dt.datetime(2026, 1, 4)

    def tearDown(self):
        os.environ.pop("BACKUP_NIGHTLY_FILES", None)
        super().tearDown()

    def due(self, today):
        return sorted(f"{s['service']}/{s['name']}" for s in self.backup.files_due(self.backup.load_stores(), today))

    def test_files_are_weekly_unless_listed_nightly(self):
        os.environ.pop("BACKUP_NIGHTLY_FILES", None)
        self.assertEqual(self.due(self.monday), [])
        self.assertEqual(self.due(self.sunday), ["radio/clips", "radio/library", "svc/media"])
        os.environ["BACKUP_NIGHTLY_FILES"] = " radio/clips , unknown/store,"
        self.assertEqual(self.due(self.monday), ["radio/clips"])
        self.assertEqual(self.due(self.sunday), ["radio/clips", "radio/library", "svc/media"])

    def test_nightly_run_archives_only_the_listed_store_on_a_weekday(self):
        os.environ["BACKUP_NIGHTLY_FILES"] = "radio/clips"
        reports = []
        self.backup.report = lambda kind, summary: reports.append((kind, summary))
        self.backup.nightly_mac(self.monday)
        self.assertEqual([kind for kind, _ in reports], ["backup", "files"])
        self.assertEqual(list(reports[1][1]), ["radio/clips"])
        self.assertTrue(reports[1][1]["radio/clips"]["ok"], reports[1][1])
        self.assertTrue(list((self.data / "radio" / "clips").glob("*.manifest.json")))
        self.assertFalse((self.data / "svc" / "media").exists())

    def test_configured_nightly_stores_exist_in_the_inventory(self):
        config = dict(
            line.split("=", 1)
            for line in (HERE / ".env.config").read_text().splitlines()
            if "=" in line and not line.startswith("#")
        )
        listed = {n.strip() for n in config.get("BACKUP_NIGHTLY_FILES", "").split(",") if n.strip()}
        inventory = json.loads((HERE / "stores.json").read_text())["stores"]
        files = {f"{s['service']}/{s['name']}" for s in inventory if s["kind"] == "files"}
        self.assertIn("homelab-functions/pebble-audio", listed)
        self.assertLessEqual(listed, files)


class PullToNas(Fixture):
    def setUp(self):
        super().setUp()
        self.backup.run_stores(self.backup.load_stores(), "backup")
        os.environ["BACKUP_PULL_TOKEN"] = "test-token"
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self.backup.PullHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        probe = self.root / "probe-data"
        probe.mkdir()
        (probe / "readings.json").write_text("[1,2,3]")
        self.nas_data = self.root / "nas-data"
        self.nas_data.mkdir()
        nas_stores = self.root / "stores-nas.json"
        nas_stores.write_text(json.dumps({"stores": [{"service": "probe", "name": "data", "kind": "files", "path": str(probe)}]}))
        self.nas = load(self.nas_data, nas_stores, role="nas", name="backup_nas_under_test")
        os.environ["BACKUP_PULL_TOKEN"] = "test-token"
        os.environ["BACKUP_PULL_URL"] = self.url
        os.environ["HOMELAB_FUNCTIONS_URL"] = "http://functions.invalid"
        os.environ["HOMELAB_FUNCTIONS_TOKEN"] = "test-token"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        os.environ.pop("HOMELAB_FUNCTIONS_URL", None)
        os.environ.pop("HOMELAB_FUNCTIONS_TOKEN", None)
        super().tearDown()

    def test_pull_requires_the_token(self):
        import urllib.error
        import urllib.request
        with urllib.request.urlopen(self.url + "/health") as response:
            self.assertEqual(json.loads(response.read())["role"], "mac")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(self.url + "/v1/inventory")
        self.assertEqual(caught.exception.code, 401)
        os.environ["BACKUP_PULL_TOKEN"] = ""
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(urllib.request.Request(self.url + "/v1/inventory", headers={"Authorization": "Bearer "}))

    def test_path_traversal_is_refused(self):
        import urllib.error
        import urllib.request
        request = urllib.request.Request(self.url + "/v1/file/svc/live/..%2F..%2Fstate.json", headers={"Authorization": "Bearer test-token"})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request)
        self.assertEqual(caught.exception.code, 404)

    def test_stale_backup_fails_the_health_probe(self):
        import urllib.error
        import urllib.request
        state = self.backup.load_state()
        state["last_backup_utc"] = "20261206T083000Z"
        self.backup.save_state(state)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(self.url + "/health")
        self.assertEqual(caught.exception.code, 503)
        body = json.loads(caught.exception.read())
        self.assertTrue(body["stale"])
        self.assertEqual(body["last_backup_utc"], "20261206T083000Z")
        self.assertTrue(body["reporting"])

    def test_pull_copies_verifies_and_skips_repeats(self):
        first = self.nas.pull()
        self.assertEqual(sorted(first), ["radio/clips", "radio/library", "svc/live", "svc/media"])
        self.assertTrue(all(r["ok"] and "skipped" not in r for r in first.values()), first)
        second = self.nas.pull()
        self.assertTrue(all(r.get("skipped") for r in second.values()), second)
        self.assertTrue(self.nas.run_drill()["svc/live"]["ok"])

    def test_nas_local_stores_are_backed_up(self):
        summary = self.nas.run_stores(self.nas.load_stores(), "nas-local")
        self.assertTrue(summary["probe/data"]["ok"], summary)
        self.assertTrue(self.nas.run_drill(only="probe")["probe/data"]["ok"])

    @unittest.skipIf(pyrage is None, "pyrage not installed")
    def test_offsite_archive_is_encrypted_skips_nas_only_and_drills_from_s3(self):
        self.nas.pull()
        self.nas.run_stores(self.nas.load_stores(), "nas-local")
        identity = pyrage.x25519.Identity.generate()
        bucket = {}

        def fake_s3(cfg, method, key, path):
            if method == "PUT":
                bucket[key] = path.read_bytes()
            else:
                path.write_bytes(bucket[key])
            return {"status": 200, "etag": "e", "storage_class": cfg["storage_class"]}

        self.nas.s3_request = fake_s3
        os.environ.update({"BACKUP_S3_BUCKET": "b", "AWS_ACCESS_KEY_ID": "k", "AWS_SECRET_ACCESS_KEY": "s", "BACKUP_AGE_RECIPIENT": str(identity.to_public()), "BACKUP_AGE_IDENTITY": str(identity)})
        result = self.nas.offsite(force_monthly=False)["offsite"]
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["key"].startswith("db-backups/weekly/"))
        self.assertEqual(result["storage_class"], "GLACIER_IR")
        self.assertEqual(result["stores"], 4)  # svc/live, svc/media, radio/clips, probe/data; radio/library is nas-only
        sealed = bucket[result["key"]]
        self.assertTrue(sealed.startswith(b"age-encryption.org/v1"))
        self.assertNotIn(b"notifications", sealed)
        drill = self.nas.run_drill(source="s3")
        self.assertEqual(sorted(drill), ["probe/data", "radio/clips", "svc/live", "svc/media"])
        self.assertTrue(all(r["ok"] for r in drill.values()), drill)

    def test_offsite_archive_switches_level_for_media_and_stays_one_stream(self):
        self.nas.pull()
        work = self.root / "offsite-work"
        work.mkdir()
        archive, included = self.nas.build_offsite_archive(work)
        self.assertEqual(sorted(m["store"] for m in included), ["radio/clips", "svc/live", "svc/media"])
        self.assertTrue(self.nas.incompressible(next(m for m in included if m["store"] == "radio/clips")))
        self.assertGreaterEqual(archive.read_bytes().count(b"\x28\xb5\x2f\xfd"), 2)  # several zstd frames
        import tarfile
        from compression import zstd
        with zstd.open(archive, "rb") as packed, tarfile.open(fileobj=packed, mode="r|") as tar:
            names = [m.name for m in tar]
        self.assertIn("radio/clips/" + next(m for m in included if m["store"] == "radio/clips")["file"].removesuffix(".zst"), names)

    def test_offsite_skips_cleanly_without_settings(self):
        self.assertEqual(self.nas.offsite()["offsite"]["skipped"], "not configured")

    def test_configured_offsite_failure_alerts_joe(self):
        import shutil
        import types
        import urllib.error
        # Stub age so this runs in CI without pyrage; the failure under test is the PUT.
        stub = types.SimpleNamespace(encrypt_file=lambda src, dst, recipients: shutil.copyfile(src, dst), x25519=types.SimpleNamespace(Recipient=types.SimpleNamespace(from_str=str)))
        saved = sys.modules.get("pyrage")
        sys.modules["pyrage"] = stub
        self.addCleanup(lambda: sys.modules.__setitem__("pyrage", saved) if saved else sys.modules.pop("pyrage", None))
        self.nas.pull()
        os.environ.update({"BACKUP_S3_BUCKET": "b", "AWS_ACCESS_KEY_ID": "k", "AWS_SECRET_ACCESS_KEY": "s", "BACKUP_AGE_RECIPIENT": "age1test", "HOMELAB_FUNCTIONS_URL": "http://functions.invalid", "HOMELAB_FUNCTIONS_TOKEN": "t", "BACKUP_DRILL_DAY": "31"})

        def denied(cfg, method, key, path):
            raise urllib.error.HTTPError("https://s3", 403, "Forbidden", {}, None)

        posts = []
        self.nas.s3_request = denied
        real_urlopen = self.nas.urllib.request.urlopen

        def fake_urlopen(request, timeout=0):
            if isinstance(request, self.nas.urllib.request.Request) and request.full_url.startswith("http://functions.invalid"):
                posts.append((request.full_url, json.loads(request.data)))
                return io.BytesIO(b"{}")
            return real_urlopen(request, timeout=timeout)

        self.nas.urllib.request.urlopen = fake_urlopen
        try:
            self.nas.nightly_nas(self.nas.dt.datetime(2026, 1, 4))  # Sunday: offsite runs
        finally:
            self.nas.urllib.request.urlopen = real_urlopen
            for key in ("BACKUP_DRILL_DAY", "HOMELAB_FUNCTIONS_URL", "HOMELAB_FUNCTIONS_TOKEN"):
                os.environ.pop(key)
        notify = [body for url, body in posts if url.endswith("/v1/notify/joe")]
        self.assertEqual(len(notify), 1, posts)
        self.assertEqual(notify[0]["tag"], "homelab-backup-offsite")
        self.assertIn("403", json.dumps([body for url, body in posts if url.endswith("/v1/workflow-reports")]))

    def test_nightly_without_aws_never_alerts(self):
        reports = []
        self.nas.report = lambda kind, summary: reports.append((kind, summary))
        sunday_first = self.nas.dt.datetime(2026, 1, 4)  # a Sunday in an S3-drill month
        os.environ["BACKUP_DRILL_DAY"] = "4"
        try:
            self.nas.nightly_nas(sunday_first)
        finally:
            os.environ.pop("BACKUP_DRILL_DAY")
        kinds = [k for k, _ in reports]
        self.assertEqual(kinds, ["pull", "nas-local", "offsite", "drill-nas"])
        for kind, summary in reports:
            failed = [sid for sid, r in summary.items() if not r.get("ok") and not r.get("skipped")]
            self.assertEqual(failed, [], (kind, summary))


class Helpers(unittest.TestCase):
    def setUp(self):
        import urllib.request
        self._real_urlopen = urllib.request.urlopen
        self.tmp = tempfile.TemporaryDirectory()
        stores = Path(self.tmp.name) / "stores.json"
        stores.write_text('{"stores": []}')
        self.backup = load(Path(self.tmp.name), stores)

    def tearDown(self):
        import urllib.request
        urllib.request.urlopen = self._real_urlopen
        os.environ.pop("HOMELAB_FUNCTIONS_URL", None)
        os.environ.pop("HOMELAB_FUNCTIONS_TOKEN", None)
        self.tmp.cleanup()

    def test_gfs_keeps_daily_weekly_monthly(self):
        start = dt.datetime(2026, 1, 1, 9, tzinfo=dt.timezone.utc)
        stamps = [self.backup.utc_stamp(start + dt.timedelta(days=i)) for i in range(400)]
        keep = self.backup.gfs_keep(stamps, 14, 8, 12)
        newest = stamps[-1]
        self.assertIn(newest, keep)
        self.assertTrue(set(stamps[-14:]) <= keep)
        months = {s[:6] for s in keep}
        self.assertEqual(len(months), 12)
        self.assertLessEqual(len(keep), 14 + 8 + 12)
        self.assertNotIn(stamps[0], keep)

    def test_sigv4_matches_the_aws_documented_example(self):
        # AWS S3 docs, "Example: GET Object" (examplebucket, Range: bytes=0-9).
        headers = self.backup.sigv4_headers(
            "GET",
            "examplebucket.s3.amazonaws.com",
            "/test.txt",
            {"range": "bytes=0-9"},
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            dt.datetime(2013, 5, 24, tzinfo=dt.timezone.utc),
            "us-east-1",
            "AKIAIOSFODNN7EXAMPLE",
            "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        )
        self.assertTrue(headers["authorization"].endswith("Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"))

    def test_postgres_counts_allow_small_drift_but_not_missing_tables(self):
        expected = {"public.a": 1000, "public.b": 5}
        self.assertTrue(self.backup.compare_counts(expected, {"public.a": 1003, "public.b": 5}, exact=False)["ok"])
        self.assertFalse(self.backup.compare_counts(expected, {"public.a": 1000}, exact=False)["ok"])
        self.assertFalse(self.backup.compare_counts(expected, {"public.a": 500, "public.b": 5}, exact=False)["ok"])
        self.assertFalse(self.backup.compare_counts(expected, {"public.a": 1001, "public.b": 5}, exact=True)["ok"])

    def test_parse_counts(self):
        self.assertEqual(self.backup.parse_counts("public.a|3\npublic.b|0\n"), {"public.a": 3, "public.b": 0})

    def test_next_run_rolls_to_tomorrow_after_the_time(self):
        tz = dt.timezone.utc
        self.assertEqual(self.backup.next_run(dt.datetime(2026, 11, 29, 1, 0, tzinfo=tz), "03:30").day, 29)
        self.assertEqual(self.backup.next_run(dt.datetime(2026, 11, 29, 4, 0, tzinfo=tz), "03:30").day, 30)

    def test_success_is_recorded_and_does_not_notify(self):
        posts = self._capture_reports()
        os.environ["HOMELAB_FUNCTIONS_URL"] = "http://functions.invalid"
        os.environ["HOMELAB_FUNCTIONS_TOKEN"] = "t"
        self.backup.report("backup", {"svc/live": {"ok": True}})
        self.assertEqual([url for url, _ in posts], ["http://functions.invalid/v1/workflow-reports"])
        self.assertIn("1/1 ok", posts[0][1]["summary"])
        self.assertNotIn("failed", posts[0][1]["summary"])

    def test_failure_still_notifies_once(self):
        posts = self._capture_reports()
        os.environ["HOMELAB_FUNCTIONS_URL"] = "http://functions.invalid"
        os.environ["HOMELAB_FUNCTIONS_TOKEN"] = "t"
        self.backup.report("files", {"pirate-radio/state": {"ok": False, "error": "missing"}})
        self.assertEqual(
            [url for url, _ in posts],
            ["http://functions.invalid/v1/workflow-reports", "http://functions.invalid/v1/notify/joe"],
        )
        self.assertEqual(posts[1][1]["tag"], "homelab-backup-files")
        self.assertIn("pirate-radio/state", posts[0][1]["summary"])

    def test_skipped_result_is_recorded_without_a_phone_alert(self):
        posts = self._capture_reports()
        os.environ["HOMELAB_FUNCTIONS_URL"] = "http://functions.invalid"
        os.environ["HOMELAB_FUNCTIONS_TOKEN"] = "t"
        self.backup.report("offsite", {"offsite": {"ok": False, "skipped": "not configured"}})
        self.assertEqual([url for url, _ in posts], ["http://functions.invalid/v1/workflow-reports"])

    def test_unset_credentials_do_not_post(self):
        posts = self._capture_reports()
        os.environ.pop("HOMELAB_FUNCTIONS_URL", None)
        os.environ.pop("HOMELAB_FUNCTIONS_TOKEN", None)
        self.backup.report("backup", {"svc/live": {"ok": True}})
        self.assertEqual(posts, [])

    def test_fresh_backup_is_healthy_and_a_stale_one_is_not(self):
        os.environ["HOMELAB_FUNCTIONS_URL"] = "http://functions.invalid"
        os.environ["HOMELAB_FUNCTIONS_TOKEN"] = "t"
        now = dt.datetime(2026, 12, 13, 16, 0, tzinfo=dt.timezone.utc)
        self.backup.save_state({"stores": {}, "last_backup_utc": "20261213T083000Z"})
        status, body = self.backup.health_payload(now)
        self.assertEqual(status, 200, body)
        self.assertNotIn("stale", body)
        self.backup.save_state({"stores": {}, "last_backup_utc": "20261212T033000Z"})
        status, body = self.backup.health_payload(now)
        self.assertEqual(status, 503, body)
        self.assertTrue(body["stale"])
        self.assertGreater(body["age_hours"], 30)

    def test_missing_or_unreadable_stamp_stays_healthy(self):
        os.environ["HOMELAB_FUNCTIONS_URL"] = "http://functions.invalid"
        os.environ["HOMELAB_FUNCTIONS_TOKEN"] = "t"
        now = dt.datetime(2026, 12, 13, 16, 0, tzinfo=dt.timezone.utc)
        self.backup.save_state({"stores": {}})
        status, body = self.backup.health_payload(now)
        self.assertEqual(status, 200, body)
        self.assertNotIn("last_backup_utc", body)
        self.backup.save_state({"stores": {}, "last_backup_utc": "not-a-stamp"})
        status, body = self.backup.health_payload(now)
        self.assertEqual(status, 200, body)
        self.assertNotIn("stale", body)

    def test_unset_reporting_fails_health_even_when_the_backup_is_fresh(self):
        os.environ.pop("HOMELAB_FUNCTIONS_URL", None)
        os.environ.pop("HOMELAB_FUNCTIONS_TOKEN", None)
        self.backup.save_state({"stores": {}, "last_backup_utc": "20261213T083000Z"})
        status, body = self.backup.health_payload(dt.datetime(2026, 12, 13, 12, 0, tzinfo=dt.timezone.utc))
        self.assertEqual(status, 503, body)
        self.assertFalse(body["reporting"])
        self.assertNotIn("stale", body)

    def _capture_reports(self):
        posts = []

        def fake_urlopen(request, timeout=0):
            posts.append((request.full_url, json.loads(request.data)))
            return io.BytesIO(b"{}")

        self.backup.urllib.request.urlopen = fake_urlopen
        return posts

    def test_s3_is_off_without_all_three_settings(self):
        os.environ["BACKUP_S3_BUCKET"] = "b"
        try:
            self.assertIsNone(self.backup.s3_config())
        finally:
            os.environ.pop("BACKUP_S3_BUCKET")


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]] + sys.argv[1:])
