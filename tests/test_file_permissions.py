"""Permissions of new receipts, the database and the secret key (fileperms.py, 2.1.9).

Without an ACL, files stay 600 and folders 700, whatever the umask (every server set up before
2.1.9). With a default ACL naming a backup account on the data and upload folders, the app keeps
the ACL mask at read, so that account can read every new receipt, folder and database file,
while the secret key keeps no ACL at all. The tests with real ACLs run on Linux with setfacl
(CI installs the acl package); uid 65534 stands for the backup account.
"""
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

import app as appmod
import db
import fileperms
from tests.helpers import AppTestCase

BACKUP_UID = 65534


def mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def acls_work():
    """setfacl and getfacl exist, and the temporary folder's file system takes ACLs."""
    if not sys.platform.startswith("linux") or not hasattr(os, "getxattr"):
        return False
    if not (shutil.which("setfacl") and shutil.which("getfacl")):
        return False
    folder = tempfile.mkdtemp()
    try:
        return subprocess.run(["setfacl", "-m", f"u:{BACKUP_UID}:r", folder],
                              capture_output=True).returncode == 0
    finally:
        shutil.rmtree(folder, ignore_errors=True)


ACLS = acls_work()


def give_backup_account(folder):
    """What setup_vps.md asks for: read for the backup account, now and for every new file."""
    subprocess.run(["setfacl", "-m", f"u:{BACKUP_UID}:rX", folder], check=True)
    subprocess.run(["setfacl", "-d", "-m", f"u::rwX,g::---,o::---,u:{BACKUP_UID}:rX", folder],
                   check=True)


def effective(path):
    """{"user:65534": "r--", "group:": "---", "other:": "---", ...}: the rights each entry of
    the access ACL really gives (getfacl -e), with numeric ids."""
    out = subprocess.run(["getfacl", "-n", "-p", "-e", "--omit-header", path],
                         capture_output=True, text=True, check=True).stdout
    rights = {}
    for line in out.splitlines():
        line = line.strip()
        if not line or line.startswith("default:"):
            continue
        entry, _, eff = line.partition("#effective:")
        tag, qualifier, perms = entry.strip().split(":", 2)
        rights[f"{tag}:{qualifier}"] = eff.strip() or perms.strip()
    return rights


class UmaskMixin:
    def loose_umask(self):
        """The widest common umask: modes must not depend on UMask=0077."""
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)


class ReceiptPermissionTests(UmaskMixin, AppTestCase):
    def stored(self):
        with self.db() as conn:
            row = conn.execute("SELECT user_id, stored_name FROM documents").fetchone()
        folder = os.path.join(self.app.config["UPLOAD_DIR"], str(row["user_id"]))
        return folder, os.path.join(folder, row["stored_name"])

    def upload_and_rename(self):
        self.signup()
        self.new_year(2026)
        self.upload("/year/2026/base", "a.pdf", b"%PDF-1.7\n" + os.urandom(2000))
        folder, path = self.stored()
        first = (mode(folder), mode(path))
        with self.db() as conn:
            doc_id = conn.execute("SELECT id FROM documents").fetchone()[0]
        self.client.post(f"/documents/{doc_id}/edit", data={"name": "Hotel.pdf", "kind": "other"})
        with zipfile.ZipFile(path) as zf:
            self.assertEqual(zf.namelist(), ["Hotel.pdf"])  # rewritten and moved into place
        self.assertEqual([n for n in os.listdir(folder) if n.endswith(".tmp")], [])
        return folder, path, first

    def test_new_receipt_and_folder_are_private_without_an_acl(self):
        self.loose_umask()
        folder, path, (folder_mode, file_mode) = self.upload_and_rename()
        self.assertEqual((folder_mode, file_mode), (0o700, 0o600))
        self.assertEqual((mode(folder), mode(path)), (0o700, 0o600))  # after the rename too

    def test_with_a_backup_account_in_the_acl_the_mask_is_read_only(self):
        # On any system: what the app does once the inherited ACL names a user.
        self.loose_umask()
        with mock.patch.object(fileperms, "shares_with_a_user", return_value=True):
            folder, path, (folder_mode, file_mode) = self.upload_and_rename()
        self.assertEqual((folder_mode, file_mode), (0o750, 0o640))
        self.assertEqual((mode(folder), mode(path)), (0o750, 0o640))

    def test_a_folder_made_before_is_put_right_on_the_next_upload(self):
        self.signup()
        self.new_year(2026)
        with self.db() as conn:
            uid = conn.execute("SELECT id FROM users").fetchone()[0]
        folder = os.path.join(self.app.config["UPLOAD_DIR"], str(uid))
        os.makedirs(folder, mode=0o755)
        os.chmod(folder, 0o755)
        self.upload("/year/2026/base", "a.pdf", b"%PDF-1.7\nx")
        self.assertEqual(mode(folder), 0o700)

    @unittest.skipUnless(ACLS, "needs Linux ACLs (setfacl)")
    def test_backup_account_reads_new_receipts_and_folders(self):
        give_backup_account(self.app.config["UPLOAD_DIR"])
        folder, path, _first = self.upload_and_rename()
        for target, want in ((folder, "r-x"), (path, "r--")):
            rights = effective(target)
            self.assertEqual(rights[f"user:{BACKUP_UID}"], want, target)
            self.assertEqual(rights["group:"], "---", target)
            self.assertEqual(rights["other:"], "---", target)
            named = {k for k in rights if k.split(":")[1] and k.split(":")[0] in ("user", "group")}
            self.assertEqual(named, {f"user:{BACKUP_UID}"}, target)  # nobody else, no www-data


class FileTests(UmaskMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_database_is_private_without_an_acl(self):
        self.loose_umask()
        path = os.path.join(self.tmp, "nomad.db")
        db.init_db(path)
        self.assertEqual(mode(path), 0o600)
        os.chmod(path, 0o644)  # a file from an older version
        db.init_db(path)
        self.assertEqual(mode(path), 0o600)

    def test_database_gets_the_read_mask_with_an_acl(self):
        path = os.path.join(self.tmp, "nomad.db")
        with mock.patch.object(fileperms, "shares_with_a_user", return_value=True):
            db.init_db(path)
        self.assertEqual(mode(path), 0o640)

    @unittest.skipIf(os.geteuid() == 0, "root can write anything")
    def test_another_account_is_told_to_use_the_apps(self):
        path = os.path.join(self.tmp, "nomad.db")
        db.init_db(path)
        os.chmod(path, 0o400)
        self.addCleanup(os.chmod, path, 0o600)
        with self.assertRaises(db.NotTheServiceAccount) as caught:
            db.init_db(path)
        self.assertIn("sudo -u nomadlife", str(caught.exception))

    def test_secret_key_is_owner_only(self):
        self.loose_umask()
        path = os.path.join(self.tmp, ".secret_key")
        key = appmod.load_or_create_secret(path)
        self.assertEqual(mode(path), 0o600)
        os.chmod(path, 0o644)
        self.assertEqual(appmod.load_or_create_secret(path), key)
        self.assertEqual(mode(path), 0o600)  # put right at the next start

    def test_secret_key_loses_an_acl_even_one_naming_a_user(self):
        path = os.path.join(self.tmp, ".secret_key")
        removed = []
        with mock.patch.object(fileperms, "shares_with_a_user", return_value=True), \
                mock.patch.object(fileperms, "has_acl", return_value=True), \
                mock.patch.object(fileperms.os, "removexattr", create=True,
                                  side_effect=lambda p, name, **kw: removed.append(name)):
            appmod.load_or_create_secret(path)
            appmod.load_or_create_secret(path)
        self.assertEqual(removed, [fileperms.ACCESS_ACL] * 2)  # created, then at the next start
        self.assertEqual(mode(path), 0o600)

    def test_repair_replaces_chmod_go_rwx(self):
        data = os.path.join(self.tmp, "data")
        sub = os.path.join(self.tmp, "uploads", "7")
        os.makedirs(data, 0o755)
        os.makedirs(sub, 0o755)
        files = {os.path.join(data, "nomad.db"): 0o644, os.path.join(sub, "a.zip"): 0o664,
                 os.path.join(data, ".secret_key"): 0o640}
        for path, bits in files.items():
            with open(path, "w") as fh:
                fh.write("x")
            os.chmod(path, bits)
        outside = os.path.join(self.tmp, "outside")
        with open(outside, "w") as fh:
            fh.write("x")
        os.chmod(outside, 0o644)
        os.symlink(outside, os.path.join(sub, "link"))
        self.assertEqual(fileperms.main([data, os.path.join(self.tmp, "uploads")]), 0)
        for path in files:
            self.assertEqual(mode(path), 0o600, path)
        for folder in (data, sub, os.path.dirname(sub)):
            self.assertEqual(mode(folder), 0o700, folder)
        self.assertEqual(mode(outside), 0o644)  # a link is never followed

        with mock.patch.object(fileperms, "shares_with_a_user", return_value=True), \
                mock.patch.object(fileperms, "has_acl", return_value=False):
            fileperms.repair(data, os.path.join(self.tmp, "uploads"))
        self.assertEqual(mode(os.path.join(sub, "a.zip")), 0o640)
        self.assertEqual(mode(sub), 0o750)
        self.assertEqual(mode(os.path.join(data, ".secret_key")), 0o600)

    def test_runwebapp_no_longer_runs_chmod_recursively(self):
        with open(os.path.join(appmod.BASE_DIR, "runWebApp.sh")) as fh:
            script = fh.read()
        commands = [line.strip() for line in script.splitlines()
                    if line.strip() and not line.strip().startswith("#")]
        self.assertFalse([c for c in commands if c.startswith("chmod")], commands)
        self.assertIn("fileperms.py data uploads config.env", script)

    def test_no_acl_means_no_acl(self):
        path = os.path.join(self.tmp, "f")
        open(path, "w").close()
        self.assertFalse(fileperms.has_acl(path))
        self.assertFalse(fileperms.shares_with_a_user(path))


@unittest.skipUnless(ACLS, "needs Linux ACLs (setfacl)")
class RealAclTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        give_backup_account(self.tmp)

    def assert_backup_reads(self, path, want="r--"):
        rights = effective(path)
        self.assertEqual(rights[f"user:{BACKUP_UID}"], want, path)
        self.assertEqual((rights["group:"], rights["other:"]), ("---", "---"), path)

    def test_database_and_its_journal_files(self):
        path = os.path.join(self.tmp, "nomad.db")
        db.init_db(path)
        self.assert_backup_reads(path)
        db.init_db(path)  # a restart (every deploy) keeps it readable
        self.assert_backup_reads(path)
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE written (x)")  # the write-ahead log and its index appear
        conn.commit()
        for journal in (path + "-wal", path + "-shm"):
            self.assertTrue(os.path.exists(journal), journal)
            self.assert_backup_reads(journal)

    def test_secret_key_never_shared(self):
        path = os.path.join(self.tmp, ".secret_key")
        appmod.load_or_create_secret(path)
        self.assertFalse(fileperms.has_acl(path))
        self.assertEqual(mode(path), 0o600)
        # A recursive setfacl by hand reaches it: the next start takes it back.
        subprocess.run(["setfacl", "-m", f"u:{BACKUP_UID}:r", path], check=True)
        self.assertTrue(fileperms.has_acl(path))
        appmod.load_or_create_secret(path)
        self.assertFalse(fileperms.has_acl(path))
        self.assertEqual(mode(path), 0o600)

    def test_receipt_zip_and_folder(self):
        folder = os.path.join(self.tmp, "12")
        fileperms.make_dir(folder)
        self.assert_backup_reads(folder, "r-x")
        path = os.path.join(folder, "a.zip")
        appmod.write_receipt_zip(path, "a.pdf", b"%PDF-1.7\n")
        self.assert_backup_reads(path)
        appmod.write_receipt_zip(path, "b.pdf", b"%PDF-1.7\n")  # replaced atomically
        self.assert_backup_reads(path)

    def test_a_group_in_the_acl_keeps_the_mask_closed(self):
        # Nothing is shared with a group (such as www-data), even by a careless default ACL.
        subprocess.run(["setfacl", "-d", "-m", "g::r-x", self.tmp], check=True)
        path = os.path.join(self.tmp, "a.zip")
        appmod.write_receipt_zip(path, "a.pdf", b"%PDF-1.7\n")
        rights = effective(path)
        self.assertEqual(rights["group:"], "---")
        self.assertEqual(rights[f"user:{BACKUP_UID}"], "---")
        self.assertEqual(mode(path), 0o600)

    def test_repair_keeps_the_acl_that_chmod_go_rwx_would_cancel(self):
        path = os.path.join(self.tmp, "nomad.db")
        with open(path, "w") as fh:
            fh.write("x")
        os.chmod(path, 0o600)  # what runWebApp.sh did: the mask becomes ---
        self.assertEqual(effective(path)[f"user:{BACKUP_UID}"], "---")
        self.assertEqual(fileperms.repair(self.tmp), [])
        self.assert_backup_reads(path)


if __name__ == "__main__":
    unittest.main()
