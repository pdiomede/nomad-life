"""Fixes of 2.1.9 (the dedicated service account and its backups)."""
import os
import unittest
from unittest import mock

import app as appmod
from tests.test_backup import BackupCase, backup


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
