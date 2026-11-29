"""Offline tests for backup.py. Run: python3 services/homelab-backup/test_backup.py"""
import datetime as dt
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(data_dir: Path, stores_file: Path):
    os.environ["BACKUP_DATA_DIR"] = str(data_dir)
    os.environ["BACKUP_STORES_FILE"] = str(stores_file)
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "BACKUP_S3_BUCKET", "HOMELAB_FUNCTIONS_TOKEN"):
        os.environ.pop(name, None)
    spec = importlib.util.spec_from_file_location("backup_under_test", HERE / "backup.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class SqliteRoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db = root / "live.sqlite3"
        conn = sqlite3.connect(self.db)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("create table notifications (id integer primary key, body text)")
        conn.executemany("insert into notifications (body) values (?)", [("a",), ("b",), ("c",)])
        conn.execute("create table actions (id integer primary key)")
        conn.commit()
        self.live = conn
        stores = root / "stores.json"
        stores.write_text(json.dumps({"stores": [{"service": "svc", "name": "live", "kind": "sqlite", "path": str(self.db)}]}))
        self.data = root / "data"
        self.data.mkdir()
        self.backup = load(self.data, stores)

    def tearDown(self):
        self.live.close()
        self.tmp.cleanup()

    def test_backup_then_drill_matches_counts_exactly(self):
        summary = self.backup.run_backups()
        result = summary["svc/live"]
        self.assertTrue(result["ok"], result)
        self.assertIsNone(result["s3_key"])
        manifest = json.loads(next((self.data / "svc" / "live").glob("*.manifest.json")).read_text())
        self.assertEqual(manifest["counts"], {"actions": 0, "notifications": 3})
        drill = self.backup.run_drill()["svc/live"]
        self.assertTrue(drill["ok"], drill)
        self.assertEqual(drill["rows_restored"], 3)
        self.assertEqual(drill["integrity_check"], "ok")
        self.assertTrue(drill["source"].startswith("local:"))

    def test_restore_writes_a_usable_copy_and_refuses_to_overwrite(self):
        self.backup.run_backups()
        target = Path(self.tmp.name) / "restored.sqlite3"
        self.backup.restore("svc/live", target)
        count = sqlite3.connect(target).execute("select count(*) from notifications").fetchone()[0]
        self.assertEqual(count, 3)
        with self.assertRaises(SystemExit):
            self.backup.restore("svc/live", target)

    def test_tampered_backup_fails_the_drill(self):
        self.backup.run_backups()
        artifact = next((self.data / "svc" / "live").glob("*.sqlite3.gz"))
        artifact.write_bytes(artifact.read_bytes() + b"x")
        self.assertFalse(self.backup.run_drill()["svc/live"]["ok"])

    def test_missing_store_fails_without_stopping_others(self):
        self.db.rename(self.db.with_suffix(".gone"))
        result = self.backup.run_backups()["svc/live"]
        self.assertFalse(result["ok"])
        self.assertIn("not found", result["error"])

    def test_local_copies_are_pruned(self):
        self.backup.KEEP_LOCAL = 2
        directory = self.data / "svc" / "live"
        directory.mkdir(parents=True)
        for stamp in ("20260101T000000Z", "20260102T000000Z", "20260103T000000Z"):
            (directory / f"{stamp}.sqlite3.gz").write_bytes(b"")
            (directory / f"{stamp}.manifest.json").write_text("{}")
        self.backup.prune_local(directory)
        self.assertEqual(sorted(p.name for p in directory.iterdir()), ["20260102T000000Z.manifest.json", "20260102T000000Z.sqlite3.gz", "20260103T000000Z.manifest.json", "20260103T000000Z.sqlite3.gz"])


class Helpers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        stores = Path(self.tmp.name) / "stores.json"
        stores.write_text('{"stores": []}')
        self.backup = load(Path(self.tmp.name), stores)

    def tearDown(self):
        self.tmp.cleanup()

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

    def test_s3_is_off_without_all_three_settings(self):
        os.environ["BACKUP_S3_BUCKET"] = "b"
        try:
            self.assertIsNone(self.backup.s3_config())
        finally:
            os.environ.pop("BACKUP_S3_BUCKET")


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]] + sys.argv[1:])
