"""Tests for server-backup/server_backup.py.

    python3 -m unittest discover -s tests -v

Fake rclone, systemctl and garage-admin are small scripts that record how
they were called; snapshots run against temporary directories.
"""
import datetime
import io
import os
import shutil
import sqlite3
import stat
import sys
import tarfile
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "server-backup"))
import server_backup as sb  # noqa: E402


def fake(path, body):
    path.write_text("#!/bin/sh\n" + textwrap.dedent(body))
    path.chmod(0o755)
    return str(path)


class Base(unittest.TestCase):
    NOW = datetime.datetime(2026, 12, 6, 3, 30)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.calls = self.tmp / "calls.log"
        bin_ = self.tmp / "bin"
        bin_.mkdir()
        self.meta = self.tmp / "meta"
        self.systemctl = fake(bin_ / "systemctl", f'echo "systemctl $*" >> {self.calls}\n')
        fake(bin_ / "garage-admin", f'''
            echo "garage-admin $*" >> {self.calls}
            d={self.meta}/snapshots/$(date +%s%N); mkdir -p $d; echo snap > $d/db.sqlite
        ''')
        self.rclone_fail = self.tmp / "rclone-fail"  # a line per argument that makes it fail
        self.months = self.tmp / "months"            # what "lsf backup:state/monthly" lists
        self.rclone = fake(bin_ / "rclone", f'''
            if [ "$1" = obscure ]; then printf 'OBS(%s)' "$(cat)"; exit 0; fi
            echo "rclone $*" >> {self.calls}
            case " $* " in *" lsf "*)
                if [ -f {self.months} ]; then cat {self.months}; exit 0; fi
                echo "ERROR : error listing: directory not found" >&2; exit 3;;
            esac
            if [ -f {self.rclone_fail} ]; then
                for a in "$@"; do grep -qxF -- "$a" {self.rclone_fail} && exit 3; done
            fi
            exit 0
        ''')
        env = {"CACHE_DIRECTORY": str(self.tmp / "cache"), "RUNTIME_DIRECTORY": str(self.tmp / "run"),
               "CREDENTIALS_DIRECTORY": str(self.tmp / "creds"),
               "PATH": f"{bin_}:{os.environ['PATH']}"}
        for k in ("CACHE_DIRECTORY", "RUNTIME_DIRECTORY", "CREDENTIALS_DIRECTORY"):
            Path(env[k]).mkdir()
        for name in sb.AWS_CREDENTIALS + sb.GARAGE_CREDENTIALS:  # as LoadCredential=backup:DIR names them
            (self.tmp / "creds" / f"backup_{name}").write_text(f"secret-{name}\n")
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("JOURNAL_STREAM", None)
        for attr, value in [("RCLONE", self.rclone), ("SYSTEMCTL", self.systemctl), ("IN_JOURNAL", False)]:
            p = mock.patch.object(sb, attr, value)
            p.start()
            self.addCleanup(p.stop)

        self.app_db = self.tmp / "app" / "app.db"
        self.app_db.parent.mkdir()
        con = sqlite3.connect(self.app_db)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE photos (id INTEGER PRIMARY KEY, name TEXT)")
        con.executemany("INSERT INTO photos (name) VALUES (?)", [(f"p{i}",) for i in range(50)])
        con.commit()
        con.close()
        self.archive = self.tmp / "archive"
        (self.archive / "dgraph").mkdir(parents=True)
        (self.archive / "dgraph" / "MANIFEST").write_text("m")
        self.meta.mkdir()
        for name in ("db.sqlite", "db.sqlite-wal", "node_key", "node_key.pub", "cluster_layout"):
            (self.meta / name).write_text(name)
        for old in ("100", "200", "300"):
            (self.meta / "snapshots" / old).mkdir(parents=True)
            os.utime(self.meta / "snapshots" / old, (int(old), int(old)))
        self.conf_file = self.tmp / "backup.conf"
        self.write_conf()

    def write_conf(self, extra="", garage=True, bucket="my-backup"):
        text = f"""
            [backup]
            aws_bucket = {bucket}

            [sqlite img]
            path = {self.app_db}

            [directory rootsy-archive]
            path = {self.archive}
            stop = rootsy-archive.socket rootsy-archive.service
            start = rootsy-archive.socket

            [garage-meta garage]
            path = {self.meta}
            command = garage-admin meta snapshot
        """
        if garage:
            text += """
            [garage]
            endpoint = https://s3.fika.dev
            buckets = img-albums files.rootsy.nu   # a comment
            """
        self.conf_file.write_text(textwrap.dedent(text) + textwrap.dedent(extra))
        self.conf = sb.load_config(self.conf_file)

    def quietly(self, fn, *args):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            try:
                return fn(*args), out.getvalue()
            except sb.Error as e:
                return e, out.getvalue()

    def called(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def copies(self):
        return [c for c in self.called() if c.startswith("rclone") and " copy " in c]

    def staging(self):
        return Path(os.environ["CACHE_DIRECTORY"]) / "staging"


class ConfigTest(Base):
    def test_parse(self):
        c = self.conf
        self.assertEqual(c.backup["aws_bucket"], "my-backup")
        self.assertEqual(c.backup["storage_class"], "GLACIER_IR")
        self.assertEqual(c.backup["daily_storage_class"], "STANDARD")
        self.assertEqual(c.buckets, ["img-albums", "files.rootsy.nu"])
        self.assertEqual([(k, n) for k, n, _ in c.sources],
                         [("sqlite", "img"), ("directory", "rootsy-archive"), ("garage-meta", "garage")])

    def test_errors(self):
        for text, want in [
            ("[backup]\nfoo = 1\n", "unknown keys foo"),
            ("[sqlite]\npath = /x\n", "unique name"),
            ("[sqlite a]\npath = /x\n[directory a]\npath = /y\n", "unique name"),
            ("[sqlite a]\n", "needs path"),
            ("[mysql a]\npath = /x\n", "unknown section"),
            ("[garage]\nbuckets = x\n", "needs endpoint"),
            ("not ini", "File contains no section headers"),
        ]:
            self.conf_file.write_text(text)
            with self.assertRaisesRegex(sb.Error, want):
                sb.load_config(self.conf_file)

    def test_example_config_parses(self):
        c = sb.load_config(HERE.parent / "server-backup/example.conf")
        self.assertEqual(len(c.sources), 3)

    def test_check_lists_everything(self):
        result, out = self.quietly(sb.cmd_check, self.conf)
        self.assertEqual(result, 0)
        self.assertIn("sqlite img", out)
        self.assertIn("bucket files.rootsy.nu", out)


class SnapshotTest(Base):
    def test_all_three(self):
        result, _ = self.quietly(sb.cmd_snapshot, self.conf)
        self.assertEqual(result, 0)
        self.assertEqual(sorted(p.name for p in self.staging().iterdir()),
                         ["garage.tar", "img.db", "rootsy-archive.tar"])
        con = sqlite3.connect(self.staging() / "img.db")
        self.assertEqual(con.execute("SELECT count(*) FROM photos").fetchone()[0], 50)
        con.close()
        with tarfile.open(self.staging() / "rootsy-archive.tar") as t:
            self.assertIn("rootsy-archive/dgraph/MANIFEST", t.getnames())
        with tarfile.open(self.staging() / "garage.tar") as t:
            names = t.getnames()
        self.assertIn("garage/node_key", names)
        self.assertTrue(any(n.startswith("garage/snapshot/") for n in names))
        self.assertFalse(any(n.startswith("garage/db.") for n in names), names)

    def test_files_are_private(self):
        self.quietly(sb.cmd_snapshot, self.conf)
        for p in self.staging().iterdir():
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600, p)
        self.assertEqual(stat.S_IMODE(self.staging().stat().st_mode), 0o700)

    def test_units_stopped_then_started(self):
        self.quietly(sb.cmd_snapshot, self.conf)
        self.assertEqual([c for c in self.called() if c.startswith("systemctl")],
                         ["systemctl stop rootsy-archive.socket rootsy-archive.service",
                          "systemctl start rootsy-archive.socket"])

    def test_start_defaults_to_stop(self):
        sb.snapshot_directory("a", {"path": str(self.archive), "stop": "a.service"}, self.tmp)
        self.assertEqual(self.called()[-1], "systemctl start a.service")

    def test_no_units_no_systemctl(self):
        sb.snapshot_directory("a", {"path": str(self.archive)}, self.tmp)
        self.assertEqual(self.called(), [])

    def test_started_again_when_the_copy_fails(self):
        with mock.patch.object(sb.tarfile, "open", side_effect=OSError("disk full")), \
                self.assertRaises(OSError):
            sb.snapshot_directory("rootsy-archive", self.conf.sources[1][2], self.tmp)
        self.assertEqual(self.called()[-1], "systemctl start rootsy-archive.socket")

    def test_old_garage_snapshots_pruned(self):
        self.quietly(sb.cmd_snapshot, self.conf)
        left = sorted(p.name for p in (self.meta / "snapshots").iterdir())
        self.assertEqual(len(left), 2)
        self.assertNotIn("100", left)

    def test_one_failure_does_not_stop_the_others(self):
        self.app_db.write_text("not a database")
        result, _ = self.quietly(sb.cmd_snapshot, self.conf)
        self.assertIsInstance(result, sb.Error)
        self.assertIn("img", str(result))
        self.assertEqual(sorted(p.name for p in self.staging().iterdir()), ["garage.tar", "rootsy-archive.tar"])

    def test_missing_data_skipped_with_a_warning(self):
        self.app_db.unlink()
        result, out = self.quietly(sb.cmd_snapshot, self.conf)
        self.assertEqual(result, 0)
        self.assertIn("skipping img", out)


class UploadTest(Base):
    def test_state_in_tiers_and_buckets_never_sync(self):
        self.quietly(sb.cmd_snapshot, self.conf)
        result, _ = self.quietly(sb.cmd_upload, self.conf, self.NOW)
        self.assertEqual(result, 0)
        c = self.copies()
        self.assertIn(f"copy {self.staging()} backup:state/daily/2026-12-06", c[0])
        self.assertIn("--s3-storage-class STANDARD", c[0])
        self.assertIn(f"copy {self.staging()} backup:state/monthly/2026-12", c[1])
        self.assertNotIn("--s3-storage-class", c[1])
        self.assertIn("copy garage:img-albums backup:buckets/img-albums", c[2])
        self.assertIn("copy garage:files.rootsy.nu backup:buckets/files.rootsy.nu", c[3])
        self.assertEqual(len(c), 4)
        for call in self.called():
            self.assertNotIn(" sync ", call)
            self.assertNotIn("secret-", call)
        self.assertEqual(list(self.staging().iterdir()), [])

    def test_monthly_only_once(self):
        self.months.write_text("2026-11/\n2026-12/\n")
        self.quietly(sb.cmd_snapshot, self.conf)
        self.quietly(sb.cmd_upload, self.conf, self.NOW)
        self.assertFalse(any("state/monthly/" in c for c in self.copies()))

    def test_failed_tier_keeps_the_snapshots(self):
        self.rclone_fail.write_text("backup:state/monthly/2026-12\n")
        self.quietly(sb.cmd_snapshot, self.conf)
        result, _ = self.quietly(sb.cmd_upload, self.conf, self.NOW)
        self.assertIsInstance(result, sb.Error)
        self.assertEqual(len(list(self.staging().iterdir())), 3)

    def test_failed_bucket_fails_the_run_but_the_rest_is_tried(self):
        self.rclone_fail.write_text("garage:img-albums\n")
        self.quietly(sb.cmd_snapshot, self.conf)
        result, _ = self.quietly(sb.cmd_upload, self.conf, self.NOW)
        self.assertIsInstance(result, sb.Error)
        self.assertTrue(any("files.rootsy.nu" in c for c in self.copies()))

    def test_rclone_config(self):
        text = sb.write_rclone_config(self.conf).read_text()
        self.assertIn("remote = aws:my-backup", text)
        self.assertIn("storage_class = GLACIER_IR", text)
        self.assertIn("password = OBS(secret-crypt-password)", text)
        self.assertIn("password2 = OBS(secret-crypt-salt)", text)
        self.assertIn("access_key_id = secret-garage-access-key-id", text)

    def test_without_garage_no_garage_credentials_needed(self):
        self.write_conf(garage=False)
        for name in sb.GARAGE_CREDENTIALS:
            (Path(os.environ["CREDENTIALS_DIRECTORY"]) / f"backup_{name}").unlink()
        text = sb.write_rclone_config(self.conf).read_text()
        self.assertNotIn("[garage]", text)

    def test_unset_bucket_is_an_error(self):
        self.write_conf(bucket="CHANGE_ME")
        result, _ = self.quietly(sb.cmd_upload, self.conf)
        self.assertIsInstance(result, sb.Error)
        self.assertEqual(self.called(), [])

    def test_missing_credential_is_an_error(self):
        (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "backup_crypt-salt").unlink()
        result, _ = self.quietly(sb.cmd_upload, self.conf)
        self.assertIn("crypt-salt", str(result))

    def test_rclone_by_hand_reads_the_credential_files(self):
        files = self.tmp / "files"
        files.mkdir()
        for name in sb.AWS_CREDENTIALS + sb.GARAGE_CREDENTIALS:
            (files / name).write_text(f"file-{name}")
        os.environ.pop("CREDENTIALS_DIRECTORY")
        os.environ.pop("RUNTIME_DIRECTORY")
        with mock.patch.object(sb, "CREDENTIALS_FILES", files):
            result, _ = self.quietly(sb.cmd_rclone, self.conf, ["lsd", "backup:state"])
        self.assertEqual(result, 0)
        self.assertIn("lsd backup:state", self.called()[-1])

    def test_upload_does_not_fall_back_to_the_files(self):
        os.environ.pop("CREDENTIALS_DIRECTORY")
        result, _ = self.quietly(sb.cmd_upload, self.conf)
        self.assertIsInstance(result, sb.Error)


if __name__ == "__main__":
    unittest.main()
