"""scripts/backup.py: one archive with the database, the secret key and the receipts."""
import contextlib
import importlib.util
import io
import os
import shutil
import sqlite3
import stat
import tarfile
import tempfile
import time
import unittest
from unittest import mock

import app as appmod

spec = importlib.util.spec_from_file_location(
    "backup", os.path.join(appmod.BASE_DIR, "scripts", "backup.py"))
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)


class BackupCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        # A cleanup, not tearDown: cleanups added by a test (giving back permissions it took
        # away) run first, so everything can be removed.
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.data = os.path.join(self.tmp, "data")
        self.uploads = os.path.join(self.tmp, "uploads")
        self.dest = os.path.join(self.tmp, "backup")
        os.makedirs(self.data)
        os.makedirs(os.path.join(self.uploads, "1"))
        self.db = os.path.join(self.data, "nomad.db")
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE users (email TEXT)")
            conn.execute("INSERT INTO users VALUES ('ada@example.com')")
            conn.commit()
        with open(os.path.join(self.data, ".secret_key"), "w") as fh:
            fh.write("k" * 64)
        with open(os.path.join(self.uploads, "1", "a.zip"), "wb") as fh:
            fh.write(b"receipt")
        with open(os.path.join(self.uploads, "1", "b.zip.tmp"), "wb") as fh:
            fh.write(b"half written")
        self.config = os.path.join(self.tmp, "config.env")
        with open(self.config, "w") as fh:
            fh.write(f"DATABASE_PATH={self.db}\nUPLOAD_DIR={self.uploads}\n")


    def run_backup(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = backup.main(["--dest", self.dest, "--config", self.config, *extra])
        return code, out.getvalue()

    def archives(self):
        return sorted(n for n in os.listdir(self.dest) if backup.ARCHIVE.match(n))


class BackupTests(BackupCase):
    def test_archive_holds_the_database_only(self):
        # Since 1.2.15: every nightly archive held every receipt, so --keep 14 stored them
        # 14 times on the server's own disk. The off-site copy takes UPLOAD_DIR directly.
        # Since 2.1.3 the secret key stays out too (see test_secret_key_only_on_request).
        code, out = self.run_backup()
        self.assertEqual(code, 0, out)
        self.assertNotIn("receipt", out)
        [name] = self.archives()
        path = os.path.join(self.dest, name)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with tarfile.open(path) as tar:
            self.assertEqual(sorted(tar.getnames()), ["nomad.db"])
            restored = os.path.join(self.tmp, "restored.db")
            with open(restored, "wb") as fh:
                fh.write(tar.extractfile("nomad.db").read())
        with contextlib.closing(sqlite3.connect(restored)) as conn:
            self.assertEqual(conn.execute("SELECT email FROM users").fetchall(),
                             [("ada@example.com",)])
        self.assertEqual([n for n in os.listdir(self.dest) if n.endswith(".partial")], [])

    def test_secret_key_only_on_request(self):
        # With the key and a copy of the users table anyone can forge a session for any
        # account: the two must not travel together unless asked for.
        code, out = self.run_backup("--with-secret-key")
        self.assertEqual(code, 0, out)
        with tarfile.open(os.path.join(self.dest, self.archives()[0])) as tar:
            self.assertEqual(sorted(tar.getnames()), [".secret_key", "nomad.db"])

    def test_with_receipts_adds_every_receipt(self):
        code, out = self.run_backup("--with-receipts")
        self.assertEqual(code, 0, out)
        self.assertIn("1 receipt files", out)
        with tarfile.open(os.path.join(self.dest, self.archives()[0])) as tar:
            self.assertEqual(sorted(tar.getnames()),
                             ["nomad.db", "uploads/1/a.zip"])
            self.assertEqual(tar.extractfile("uploads/1/a.zip").read(), b"receipt")

    def test_partial_archive_of_a_killed_run_is_removed_once_stale(self):
        # A run killed part way (reboot, out-of-memory kill) runs no finally block, so its
        # hidden .partial stayed forever, possibly as large as every receipt.
        os.makedirs(self.dest)
        old = os.path.join(self.dest, ".nomadlife-abcd1234.partial")
        fresh = os.path.join(self.dest, ".nomadlife-wxyz5678.partial")
        other = os.path.join(self.dest, ".notes-abcd1234.partial")
        for path in (old, fresh, other):
            open(path, "w").close()
        hours_ago = time.time() - 7 * 3600
        os.utime(old, (hours_ago, hours_ago))
        os.utime(other, (hours_ago, hours_ago))
        code, out = self.run_backup()
        self.assertEqual(code, 0, out)
        self.assertIn("removed 1 left by an interrupted run", out)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(fresh))  # may belong to a run still writing
        self.assertTrue(os.path.exists(other))  # not this script's file

    def test_keeps_only_the_newest_and_leaves_other_files(self):
        os.makedirs(self.dest)
        old = [f"nomadlife-2026-01-0{d}_030000.tar.gz" for d in range(1, 5)]
        for name in old + ["notes.txt"]:
            open(os.path.join(self.dest, name), "w").close()
        code, out = self.run_backup("--keep", "2")
        self.assertEqual(code, 0, out)
        kept = self.archives()
        self.assertEqual(len(kept), 2)
        self.assertEqual(kept[0], old[-1])
        self.assertTrue(os.path.exists(os.path.join(self.dest, "notes.txt")))

    def test_missing_database_fails_without_creating_one(self):
        os.remove(self.db)
        code, out = self.run_backup()
        self.assertEqual(code, 1)
        self.assertIn("no database", out)
        self.assertFalse(os.path.exists(self.db))
        self.assertEqual(self.archives() if os.path.isdir(self.dest) else [], [])

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_a_folder_it_cannot_write_says_how_to_make_it(self):
        locked = os.path.join(os.path.dirname(self.dest), "locked")
        os.mkdir(locked, 0o500)
        try:
            self.dest = os.path.join(locked, "nomad-life")
            code, out = self.run_backup()
        finally:
            os.chmod(locked, 0o700)
        self.assertEqual(code, 1)
        self.assertIn("cannot write to", out)
        self.assertIn("sudo install -d", out)

    def test_receipt_removed_while_running_is_skipped(self):
        real_walk = os.walk

        def walk_with_a_vanished_file(top, **kwargs):
            for folder, dirs, files in real_walk(top, **kwargs):
                yield folder, dirs, files + (["gone.zip"] if folder.endswith("1") else [])

        backup.os.walk = walk_with_a_vanished_file
        try:
            code, out = self.run_backup("--with-receipts")
        finally:
            backup.os.walk = real_walk
        self.assertEqual(code, 0, out)
        with tarfile.open(os.path.join(self.dest, self.archives()[0])) as tar:
            self.assertEqual(sorted(tar.getnames()),
                             ["nomad.db", "uploads/1/a.zip"])

    def test_relative_paths_start_at_the_app_folder(self):
        self.assertEqual(backup.resolve("data/nomad.db"),
                         os.path.join(appmod.BASE_DIR, "data", "nomad.db"))


def restore(*paths, mode=0o700):
    for path in paths:
        os.chmod(path, mode)


class ServiceAccountBackupTests(BackupCase):
    """2.1.9: the app runs as its own account and the backup account (paolo) only reads, through
    an ACL. Simulated with a folder this account cannot write and read only files."""

    def read_only(self):
        """The data folder as the backup account sees it: read, never write."""
        for name in os.listdir(self.data):
            os.chmod(os.path.join(self.data, name), 0o400)
        os.chmod(self.data, 0o500)
        self.addCleanup(restore, self.data)

    def archived_emails(self):
        with tarfile.open(os.path.join(self.dest, self.archives()[0])) as tar:
            data = tar.extractfile("nomad.db").read()
        restored = os.path.join(self.tmp, "restored.db")
        with open(restored, "wb") as fh:
            fh.write(data)
        with contextlib.closing(sqlite3.connect(restored)) as conn:
            return [r[0] for r in conn.execute("SELECT email FROM users ORDER BY rowid")]

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_live_write_ahead_log_read_without_write_access(self):
        # The app is running: its latest rows are only in nomad.db-wal, which the backup
        # account reads through a read only nomad.db-shm.
        app_conn = sqlite3.connect(self.db)
        self.addCleanup(app_conn.close)
        app_conn.execute("PRAGMA journal_mode = WAL")
        app_conn.execute("PRAGMA wal_autocheckpoint = 0")
        app_conn.executemany("INSERT INTO users VALUES (?)",
                             [(f"u{i}@example.com",) for i in range(200)])
        app_conn.commit()
        self.assertGreater(os.path.getsize(self.db + "-wal"), 0)
        self.read_only()
        code, out = self.run_backup()
        self.assertEqual(code, 0, out)
        emails = self.archived_emails()
        self.assertEqual(len(emails), 201)
        self.assertEqual(emails[-1], "u199@example.com")

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_stopped_app_read_without_write_access(self):
        # No nomad.db-wal or -shm (a stopped app on Linux), and the backup account cannot
        # create the -shm a read only connection needs: read the database as immutable.
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("INSERT INTO users VALUES ('bob@example.com')")
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for journal in (self.db + "-wal", self.db + "-shm"):
            if os.path.exists(journal):
                os.remove(journal)
        self.read_only()
        code, out = self.run_backup()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.archived_emails(), ["ada@example.com", "bob@example.com"])
        self.assertEqual(sorted(os.listdir(self.data)), [".secret_key", "nomad.db"])

    def test_damaged_copy_writes_no_archive_and_keeps_the_old_ones(self):
        os.makedirs(self.dest)
        old = [f"nomadlife-2026-01-0{d}_030000.tar.gz" for d in range(1, 4)]
        for name in old:
            open(os.path.join(self.dest, name), "w").close()
        real_copy = backup.copy_database

        def damaged_copy(src, dst):
            real_copy(src, dst)
            with open(dst, "r+b") as fh:  # the users table's page
                fh.seek(4096 + 8)
                fh.write(b"\xff" * 200)

        with mock.patch.object(backup, "copy_database", damaged_copy):
            code, out = self.run_backup("--keep", "1")
        self.assertEqual(code, 1)
        self.assertIn("No archive was written", out)
        self.assertEqual(self.archives(), old)  # nothing new, nothing pruned
        self.assertEqual([n for n in os.listdir(self.dest) if n.endswith(".partial")], [])

    def test_a_database_that_is_not_nomad_life_is_refused(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DROP TABLE users")
            conn.execute("CREATE TABLE other (x)")
            conn.commit()
        code, out = self.run_backup()
        self.assertEqual(code, 1)
        self.assertIn("no users table", out)
        self.assertEqual(self.archives(), [])

    def test_a_busy_database_is_tried_again(self):
        calls = []
        real_open = backup.open_database

        def busy_once(src, how=None):
            calls.append(src)
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            return real_open(src, how)

        with mock.patch.object(backup, "open_database", busy_once), \
                mock.patch.object(backup, "COPY_PAUSE_SECONDS", 0):
            code, out = self.run_backup()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(calls), 2)

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_unreadable_receipt_fails_a_complete_archive(self):
        secret = os.path.join(self.uploads, "1", "a.zip")
        os.makedirs(os.path.join(self.uploads, "2"))
        hidden = os.path.join(self.uploads, "2")
        os.chmod(secret, 0o000)
        os.chmod(hidden, 0o000)
        self.addCleanup(restore, secret, hidden)
        code, out = self.run_backup("--with-receipts")
        self.assertEqual(code, 1)
        self.assertIn(secret, out)
        self.assertIn(hidden, out)
        self.assertIn("No archive was written", out)
        self.assertEqual(self.archives(), [])
        self.assertEqual([n for n in os.listdir(self.dest) if n.endswith(".partial")], [])

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_unreadable_secret_key_says_how_to_copy_it(self):
        key = os.path.join(self.data, ".secret_key")
        os.chmod(key, 0o000)
        self.addCleanup(restore, key, mode=0o600)
        code, out = self.run_backup("--with-secret-key")
        self.assertEqual(code, 1)
        self.assertIn("private to the app's account", out)
        self.assertIn(f"sudo cat {key}", out)

    def check(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = backup.main(["--check", "--config", self.config])
        return code, out.getvalue()

    def test_check_reports_everything_readable(self):
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn("database readable", out)
        self.assertIn("1 receipt file(s) in 2 folder(s) readable", out)
        self.assertIn("secret key owned by this account", out)
        self.assertFalse(os.path.exists(self.dest))  # writes nothing

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_check_names_what_it_cannot_read(self):
        receipt = os.path.join(self.uploads, "1", "a.zip")
        os.chmod(receipt, 0o000)
        self.addCleanup(restore, receipt, mode=0o600)
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn(f"PROBLEM: this account cannot read 1 file(s)", out)
        self.assertIn(receipt, out)

    def test_check_flags_a_readable_secret_key_of_another_account(self):
        # The backup account must never read the key that signs every session.
        with mock.patch.object(backup, "owned_by_me", return_value=False):
            code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("can read", out)
        self.assertIn("setfacl -b", out)

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_check_accepts_a_private_secret_key_of_another_account(self):
        key = os.path.join(self.data, ".secret_key")
        os.chmod(key, 0o000)
        self.addCleanup(restore, key, mode=0o600)
        with mock.patch.object(backup, "owned_by_me", return_value=False):
            code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn("secret key private", out)

    def test_dest_is_needed_without_check(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            backup.main(["--config", self.config])
