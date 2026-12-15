"""Backups by an account that cannot write the database (2.1.9, setup_vps.md section 6).

Such an account cannot take SQLite's locks on a WAL database whose nomad.db-shm is missing (on
Linux it goes away whenever the last connection closes, between requests), and reading without
them (immutable=1) is unsafe while the app may write. So the app's account makes the copy:
`backup.py --make-snapshot`, run by nomad-life-snapshot.service, writes a checked, locked copy
to data/snapshot/nomad.db, and the backup account archives that snapshot. Here the unit is
simulated: run_command() runs make_snapshot() in this process, and live_writable() is False
for the backup side.
"""
import contextlib
import io
import os
import sqlite3
import stat
import subprocess
import tarfile
import threading
import time
import unittest
from unittest import mock

from tests.helpers import AppTestCase
from tests.test_backup import BackupCase, backup
from tests.test_file_permissions import ACLS, BACKUP_UID, effective, give_backup_account


def mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def rows(path, sql="SELECT email FROM users ORDER BY rowid"):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return [r[0] for r in conn.execute(sql)]


def integrity(path):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return [r[0] for r in conn.execute("PRAGMA integrity_check")]


class SnapshotCase(BackupCase):
    def wal_writer(self, count=200):
        """The app with a connection open: its newest rows are only in nomad.db-wal."""
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        conn.executemany("INSERT INTO users VALUES (?)",
                         [(f"u{i}@example.com",) for i in range(count)])
        conn.commit()
        self.assertGreater(os.path.getsize(self.db + "-wal"), 0)
        return conn

    def idle_wal(self):
        """A WAL database with no connection open, as on Linux between two requests: no
        nomad.db-wal, no nomad.db-shm."""
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("INSERT INTO users VALUES ('bob@example.com')")
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for journal in (self.db + "-wal", self.db + "-shm"):
            if os.path.exists(journal):
                os.remove(journal)

    def snapshot(self):
        return backup.snapshot_path(self.db)

    def old_archives(self):
        os.makedirs(self.dest)
        old = [f"nomadlife-2026-01-0{d}_030000.tar.gz" for d in range(1, 4)]
        for name in old:
            open(os.path.join(self.dest, name), "w").close()
        return old

    def archived(self, sql="SELECT email FROM users ORDER BY rowid"):
        [name] = self.archives()
        with tarfile.open(os.path.join(self.dest, name)) as tar:
            names = tar.getnames()
            data = tar.extractfile("nomad.db").read()
        restored = os.path.join(self.tmp, "restored.db")
        with open(restored, "wb") as fh:
            fh.write(data)
        return names, rows(restored, sql)

    @contextlib.contextmanager
    def backup_account(self, service=None, allowed=True):
        """The backup side cannot write the live database; the snapshot unit is `service`
        (default: make the snapshot like the real unit). Records every database the backup
        side opens itself."""
        opened, in_service = [], []
        real_open = backup.open_database

        def open_database(src):
            if not in_service:
                opened.append(src)
            return real_open(src)

        def unit():
            backup.make_snapshot(self.db)
            return subprocess.CompletedProcess([], 0, "", "")

        def run_command(command, timeout):
            if "-l" in command:
                return subprocess.CompletedProcess(command, 0 if allowed else 1, "", "")
            self.assertEqual(command, backup.SNAPSHOT_COMMAND + [backup.SNAPSHOT_UNIT])
            self.assertEqual(timeout, backup.SNAPSHOT_TIMEOUT)
            in_service.append(True)
            try:
                return (service or unit)()
            finally:
                in_service.clear()

        with mock.patch.object(backup, "live_writable", return_value=False), \
                mock.patch.object(backup, "open_database", open_database), \
                mock.patch.object(backup, "run_command", run_command), \
                mock.patch.object(backup, "COPY_PAUSE_SECONDS", 0):
            yield opened


class MakeSnapshotTests(SnapshotCase):
    def test_rows_still_in_the_write_ahead_log_are_in_the_snapshot(self):
        self.wal_writer()
        path = backup.make_snapshot(self.db)
        emails = rows(path)
        self.assertEqual(len(emails), 201)  # no committed transaction left out
        self.assertEqual(emails[-1], "u199@example.com")
        self.assertEqual(integrity(path), ["ok"])
        self.assertEqual(rows(path, "PRAGMA journal_mode"), ["delete"])  # self-contained

    def test_idle_wal_database_without_wal_or_shm(self):
        self.idle_wal()
        path = backup.make_snapshot(self.db)
        self.assertEqual(rows(path), ["ada@example.com", "bob@example.com"])
        # The live database is untouched and still in WAL mode.
        self.assertEqual(rows(self.db, "PRAGMA journal_mode"), ["wal"])
        self.assertEqual(integrity(self.db), ["ok"])

    def test_wal_and_shm_come_and_go_between_snapshots(self):
        self.idle_wal()
        backup.make_snapshot(self.db)
        writer = sqlite3.connect(self.db)  # a request: the -wal and -shm appear
        writer.execute("INSERT INTO users VALUES ('cy@example.com')")
        writer.commit()
        self.assertTrue(os.path.exists(self.db + "-wal"))
        self.assertEqual(rows(backup.make_snapshot(self.db))[-1], "cy@example.com")
        writer.close()  # the last connection closes (Linux removes the -wal and -shm)
        for journal in (self.db + "-wal", self.db + "-shm"):
            if os.path.exists(journal):
                os.remove(journal)
        self.assertEqual(rows(backup.make_snapshot(self.db))[-1], "cy@example.com")

    def test_rollback_journal_database(self):
        path = backup.make_snapshot(self.db)  # setUp's database never used WAL
        self.assertEqual(rows(path), ["ada@example.com"])
        self.assertEqual(rows(self.db, "PRAGMA journal_mode"), ["delete"])

    def test_concurrent_writes_give_one_consistent_state(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("CREATE TABLE events (n INTEGER PRIMARY KEY)")
            conn.commit()
        committed, stop, errors = [0], threading.Event(), []

        def write():
            try:
                with contextlib.closing(sqlite3.connect(self.db, timeout=30)) as conn:
                    n = 0
                    while not stop.is_set():
                        n += 1
                        conn.execute("INSERT INTO events VALUES (?)", (n,))
                        conn.commit()
                        committed[0] = n
            except Exception as exc:  # reported below, never lost in the thread
                errors.append(exc)

        thread = threading.Thread(target=write)
        thread.start()
        try:
            deadline = time.time() + 10
            while committed[0] < 50 and time.time() < deadline:
                time.sleep(0.001)
            before = committed[0]
            path = backup.make_snapshot(self.db)
            after = committed[0]
        finally:
            stop.set()
            thread.join()
        self.assertEqual(errors, [])
        self.assertGreaterEqual(before, 50)
        self.assertEqual(integrity(path), ["ok"])
        events = rows(path, "SELECT n FROM events ORDER BY n")
        # Every row committed before the snapshot, a gapless run (one commit's state), and
        # nothing committed after it.
        self.assertGreaterEqual(len(events), before)
        self.assertLessEqual(len(events), after)
        self.assertEqual(events, list(range(1, len(events) + 1)))

    def test_never_read_without_locks(self):
        self.idle_wal()
        real_connect = sqlite3.connect
        calls = []

        def connect(*args, **kwargs):
            calls.append(repr((args, kwargs)))
            return real_connect(*args, **kwargs)

        with mock.patch("sqlite3.connect", connect):
            backup.make_snapshot(self.db)
            with self.backup_account():
                code, out = self.run_backup()
        self.assertEqual(code, 0, out)
        self.assertTrue(calls)
        self.assertFalse([c for c in calls if "immutable" in c])

    def test_snapshot_is_private_without_an_acl(self):
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        path = backup.make_snapshot(self.db)
        self.assertEqual(mode(os.path.dirname(path)), 0o700)
        self.assertEqual(mode(path), 0o600)

    def test_snapshot_holds_the_database_only(self):
        path = backup.make_snapshot(self.db)
        self.assertEqual(os.listdir(os.path.dirname(path)), ["nomad.db"])  # no secret key

    def test_a_snapshot_replaces_the_previous_one_whole(self):
        first = backup.make_snapshot(self.db)
        held = open(first, "rb")  # a backup still reading the previous snapshot
        self.addCleanup(held.close)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("INSERT INTO users VALUES ('dee@example.com')")
            conn.commit()
        backup.make_snapshot(self.db)
        self.assertEqual(rows(first)[-1], "dee@example.com")
        self.assertTrue(held.read(16).startswith(b"SQLite format 3"))  # the old file, whole

    def test_temporary_snapshots_of_a_killed_run_are_removed(self):
        folder = os.path.dirname(self.snapshot())
        os.makedirs(folder)
        old = os.path.join(folder, ".nomad-abcdefgh.tmp")
        fresh = os.path.join(folder, ".nomad-ijklmnop.tmp")
        for path in (old, fresh):
            open(path, "w").close()
        past = time.time() - backup.STALE_SECONDS - 60
        os.utime(old, (past, past))
        backup.make_snapshot(self.db)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(fresh))  # may belong to a run still going

    def test_a_damaged_database_makes_no_snapshot(self):
        backup.make_snapshot(self.db)
        before = os.path.getmtime(self.snapshot())
        with open(self.db, "wb") as fh:
            fh.write(b"this is not a database" * 400)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch.object(backup, "COPY_PAUSE_SECONDS", 0):
            code = backup.main(["--make-snapshot", "--config", self.config])
        self.assertEqual(code, 1)
        self.assertIn("no snapshot was made", out.getvalue())
        self.assertEqual(os.path.getmtime(self.snapshot()), before)  # the old one stays
        folder = os.path.dirname(self.snapshot())
        self.assertEqual(os.listdir(folder), ["nomad.db"])  # no temporary file left

    def test_make_snapshot_command(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = backup.main(["--make-snapshot", "--config", self.config])
        self.assertEqual(code, 0)
        self.assertIn(self.snapshot(), out.getvalue())
        self.assertFalse(os.path.exists(self.dest))  # no archive, nothing pruned

    def test_make_snapshot_refuses_an_account_that_cannot_write(self):
        out = io.StringIO()
        with contextlib.redirect_stderr(out), \
                mock.patch.object(backup, "live_writable", return_value=False):
            code = backup.main(["--make-snapshot", "--config", self.config])
        self.assertEqual(code, 1)
        self.assertIn("runs as the account that owns", out.getvalue())
        self.assertFalse(os.path.exists(self.snapshot()))


class BackupAccountTests(SnapshotCase):
    def test_backup_through_the_snapshot_includes_the_write_ahead_log(self):
        self.wal_writer()
        with self.backup_account() as opened:
            code, out = self.run_backup()
        self.assertEqual(code, 0, out)
        self.assertIn("from the app account's snapshot", out)
        self.assertEqual(opened, [self.snapshot()])  # never the live database
        names, emails = self.archived()
        self.assertEqual(names, ["nomad.db"])  # no secret key
        self.assertEqual(len(emails), 201)

    def test_backup_of_an_idle_database(self):
        self.idle_wal()
        with self.backup_account() as opened:
            code, out = self.run_backup()
        self.assertEqual(code, 0, out)
        self.assertEqual(opened, [self.snapshot()])
        self.assertEqual(self.archived()[1], ["ada@example.com", "bob@example.com"])

    def test_receipts_still_come_from_uploads(self):
        with self.backup_account():
            code, out = self.run_backup("--with-receipts")
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(self.archived()[0]), ["nomad.db", "uploads/1/a.zip"])

    def test_the_account_that_owns_the_database_copies_it_directly(self):
        # A server where the app still runs as paolo: no unit, no sudo.
        with mock.patch.object(backup, "run_command", side_effect=AssertionError):
            code, out = self.run_backup()
        self.assertEqual(code, 0, out)
        self.assertNotIn("snapshot", out)
        self.assertFalse(os.path.exists(self.snapshot()))

    def failed(self, service, expected):
        old = self.old_archives()
        with self.backup_account(service):
            code, out = self.run_backup("--keep", "1")
        self.assertEqual(code, 1, out)
        self.assertIn(expected, out)
        self.assertIn("No archive was written", out)
        self.assertEqual(self.archives(), old)  # nothing new, nothing pruned
        self.assertEqual([n for n in os.listdir(self.dest) if n.endswith(".partial")], [])
        return out

    def test_sudo_rule_missing(self):
        out = self.failed(lambda: subprocess.CompletedProcess(
            [], 1, "", "sudo: a password is required\n"), "without a password")
        self.assertIn("sudoers", out)

    def test_sudo_not_installed(self):
        def missing():
            raise FileNotFoundError(2, "No such file or directory", "sudo")
        self.failed(missing, "cannot run sudo")

    def test_unit_failed(self):
        out = self.failed(lambda: subprocess.CompletedProcess(
            [], 1, "", "Job for nomad-life-snapshot.service failed because the control "
                       "process exited with error code.\n"), "failed")
        self.assertIn("journalctl -u nomad-life-snapshot.service", out)

    def test_unit_timed_out(self):
        def slow():
            raise subprocess.TimeoutExpired(backup.SNAPSHOT_COMMAND, backup.SNAPSHOT_TIMEOUT)
        self.failed(slow, "did not finish within")

    def test_no_snapshot_made(self):
        self.failed(lambda: subprocess.CompletedProcess([], 0, "", ""), "made no")

    def test_an_old_snapshot_is_never_archived(self):
        backup.make_snapshot(self.db)
        past = time.time() - 3600
        os.utime(self.snapshot(), (past, past))
        self.failed(lambda: subprocess.CompletedProcess([], 0, "", ""),
                    "older than this backup run")

    def test_a_damaged_snapshot_is_never_archived(self):
        def damaged():
            path = backup.make_snapshot(self.db)
            with open(path, "r+b") as fh:  # the users table's page
                fh.seek(4096 + 8)
                fh.write(b"\xff" * 200)
            return subprocess.CompletedProcess([], 0, "", "")
        # Depending on the SQLite version, the damage fails the integrity check or
        # makes the copy unreadable: either way it is refused.
        out = self.failed(damaged, "the copy of the database")
        self.assertRegex(out, "failed its integrity check|cannot be read")

    def check(self, allowed=True):
        out = io.StringIO()

        def never(src):
            raise AssertionError(f"--check opened {src}")

        with self.backup_account(allowed=allowed), \
                mock.patch.object(backup, "open_database", never), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = backup.main(["--check", "--config", self.config])
        return code, out.getvalue()

    def test_check_reports_the_sudo_rule_and_the_snapshot(self):
        self.wal_writer()
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn("database readable", out)
        self.assertIn("may start nomad-life-snapshot.service without a password", out)
        self.assertIn("no snapshot yet", out)
        backup.make_snapshot(self.db)
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn("last snapshot readable, made 0.0 hours ago", out)

    def test_check_names_a_missing_sudo_rule(self):
        code, out = self.check(allowed=False)
        self.assertEqual(code, 1)
        self.assertIn("PROBLEM: this account cannot write the database and may not start", out)


class NewReceiptFolderTests(AppTestCase):
    """A receipt folder the app creates after the backup was set up is in the next backup."""

    def setUp(self):
        super().setUp()
        self.config_file = os.path.join(self.tmp, "backup-config.env")
        with open(self.config_file, "w") as fh:
            fh.write(f"DATABASE_PATH={self.app.config['DATABASE_PATH']}\n"
                     f"UPLOAD_DIR={self.app.config['UPLOAD_DIR']}\n")
        if ACLS:
            give_backup_account(self.app.config["UPLOAD_DIR"])

    def backup(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = backup.main(["--config", self.config_file, *args])
        return code, out.getvalue()

    def test_new_receipt_folder_is_checked_and_archived(self):
        self.signup()
        self.new_year(2026)
        self.upload("/year/2026/base", "a.pdf", b"%PDF-1.7\n" + os.urandom(2000))
        with self.db() as conn:
            row = conn.execute("SELECT user_id, stored_name FROM documents").fetchone()
        folder = os.path.join(self.app.config["UPLOAD_DIR"], str(row["user_id"]))
        receipt = os.path.join(folder, row["stored_name"])
        code, out = self.backup("--check")
        self.assertEqual(code, 0, out)
        self.assertIn("1 receipt file(s) in 2 folder(s) readable", out)
        dest = os.path.join(self.tmp, "backups")
        code, out = self.backup("--dest", dest, "--with-receipts")
        self.assertEqual(code, 0, out)
        [name] = [n for n in os.listdir(dest) if backup.ARCHIVE.match(n)]
        with tarfile.open(os.path.join(dest, name)) as tar:
            self.assertIn(f"uploads/{row['user_id']}/{row['stored_name']}", tar.getnames())
        if ACLS:
            self.assertEqual(effective(folder)[f"user:{BACKUP_UID}"], "r-x")
            self.assertEqual(effective(receipt)[f"user:{BACKUP_UID}"], "r--")


@unittest.skipUnless(ACLS, "needs Linux with setfacl and a file system with ACLs")
class RealAclSnapshotTests(SnapshotCase):
    def test_backup_account_reads_the_snapshot_and_nothing_else_gains(self):
        give_backup_account(self.data)
        path = backup.make_snapshot(self.db)
        for target, want in ((os.path.dirname(path), "r-x"), (path, "r--")):
            rights = effective(target)
            self.assertEqual(rights[f"user:{BACKUP_UID}"], want, target)
            self.assertEqual((rights["group:"], rights["other:"]), ("---", "---"), target)
            named = [k for k in rights if k.startswith(("user:", "group:")) and k.split(":")[1]]
            self.assertEqual(named, [f"user:{BACKUP_UID}"], target)
        path = backup.make_snapshot(self.db)  # the next one, renamed over it, too
        self.assertEqual(effective(path)[f"user:{BACKUP_UID}"], "r--")


if __name__ == "__main__":
    unittest.main()
