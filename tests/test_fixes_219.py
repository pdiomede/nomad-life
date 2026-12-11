"""Fixes of 2.1.9 (the dedicated service account and its backups)."""
import contextlib
import os
import sqlite3
import unittest
from unittest import mock

import app as appmod
from tests.test_backup import BackupCase, backup, restore


class ImmutableCopyTests(BackupCase):
    """Without nomad.db-wal the backup account reads nomad.db as immutable, without locks. On
    Linux the -wal goes away between requests, so the app may be running: a copy during which
    nomad.db changed must be made again, never archived."""

    def stopped_and_read_only(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("INSERT INTO users VALUES ('bob@example.com')")
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for journal in (self.db + "-wal", self.db + "-shm"):
            if os.path.exists(journal):
                os.remove(journal)
        for name in os.listdir(self.data):
            os.chmod(os.path.join(self.data, name), 0o400)
        os.chmod(self.data, 0o500)
        self.addCleanup(restore, self.data)

    def changing_state(self, changes):
        """file_state() that reports nomad.db changed during the first `changes` copies."""
        real = backup.file_state
        calls = []

        def state(path):
            calls.append(path)
            value = real(path)
            # Even calls are the reads after a copy (odd ones are before it).
            if len(calls) % 2 == 0 and len(calls) // 2 <= changes:
                return value[:2] + (value[2] + 1,) + value[3:]
            return value

        return state, calls

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_a_change_during_an_immutable_copy_is_copied_again(self):
        self.stopped_and_read_only()
        state, calls = self.changing_state(1)
        with mock.patch.object(backup, "file_state", state), \
                mock.patch.object(backup, "COPY_PAUSE_SECONDS", 0):
            code, out = self.run_backup()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(calls), 4)  # two copies

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_a_database_that_keeps_changing_gives_no_archive(self):
        self.stopped_and_read_only()
        state, _calls = self.changing_state(backup.COPY_ATTEMPTS)
        with mock.patch.object(backup, "file_state", state), \
                mock.patch.object(backup, "COPY_PAUSE_SECONDS", 0):
            code, out = self.run_backup()
        self.assertEqual(code, 1)
        self.assertIn("changed while it was read", out)
        self.assertIn("No archive was written", out)
        self.assertEqual(self.archives(), [])

    def test_a_locked_copy_is_not_checked_for_changes(self):
        # With nomad.db-wal there (the app has a connection open), SQLite's locks keep the copy
        # consistent: a checkpoint meanwhile is no reason to copy again.
        app_conn = sqlite3.connect(self.db)
        self.addCleanup(app_conn.close)
        app_conn.execute("PRAGMA journal_mode = WAL")
        app_conn.execute("INSERT INTO users VALUES ('bob@example.com')")
        app_conn.commit()
        state, calls = self.changing_state(backup.COPY_ATTEMPTS)
        with mock.patch.object(backup, "file_state", state):
            code, out = self.run_backup()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(calls), 1)  # only the state before the copy


class DamagedDatabaseTests(BackupCase):
    def test_a_damaged_database_is_a_message_not_a_traceback(self):
        with open(self.db, "wb") as fh:
            fh.write(b"this is not a database" * 400)
        with mock.patch.object(backup, "COPY_PAUSE_SECONDS", 0):
            code, out = self.run_backup()
        self.assertEqual(code, 1)
        self.assertIn("cannot read", out)
        self.assertIn("No archive was written", out)
        self.assertEqual(self.archives(), [])


class RestoreGuideTests(unittest.TestCase):
    def test_receipts_restored_on_a_new_server_get_the_acl_again(self):
        with open(os.path.join(appmod.BASE_DIR, "setup_vps.md"), encoding="utf-8") as fh:
            guide = fh.read()
        step = guide[guide.index("6. Only if receipts were lost too"):]
        step = step[:step.index("\n7. ")]
        self.assertIn("setfacl -R -m u:paolo:rX", step)
        self.assertIn("setfacl -d -m", step)
        self.assertIn("backup.py --check", step)


if __name__ == "__main__":
    unittest.main()
