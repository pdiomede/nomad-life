"""Permissions of the database, the receipts and the secret key.

One rule, applied wherever the app creates a private file or folder:

- Without an ACL (a server where the app runs as the account that also makes the backups, a
  Mac): files 600 and folders 700, whatever the umask, as before 2.1.9.
- With an ACL inherited from the folder's default ACL (the app runs as its own account and the
  backup account reads through a named ACL entry, setup_vps.md): the owner keeps its bits, the
  ACL mask is read only (files 640, folders 750 as ls shows them) and other gets nothing. The
  mask is opened only when the ACL names a user and grants no group anything, so a group (such
  as www-data) never gains access through it.
- The secret key (.secret_key) never has an ACL: it is 600 and readable by its owner only.

Why the app must care: with a default ACL on the folder, a new file's ACL mask is the group bits
of the mode it is created with, and chmod on a file with an ACL sets the mask. Created or
chmodded 600 or 700, every named entry shows "#effective:---" and the backup account reads
nothing.

    python fileperms.py data uploads config.env    # put an existing tree right (runWebApp.sh)
"""
import os
import stat
import struct
import sys

ACCESS_ACL = "system.posix_acl_access"
SECRET_NAME = ".secret_key"
# Tags of the Linux xattr form of a POSIX ACL (linux/posix_acl_xattr.h): version 2, then
# entries of tag (u16), permissions (u16) and id (u32), little endian.
ACL_VERSION = 2
ACL_USER = 0x02
ACL_GROUP_OBJ = 0x04
ACL_GROUP = 0x08


def acl_entries(path):
    """[(tag, perm, id)] of the path's access ACL, or None when it has none (also on systems
    without POSIX ACLs, such as macOS). Never follows a symbolic link."""
    getxattr = getattr(os, "getxattr", None)
    if getxattr is None:
        return None
    try:
        raw = getxattr(path, ACCESS_ACL, follow_symlinks=False)
    except OSError:  # ENODATA: no ACL; ENOTSUP: a file system without them
        return None
    if len(raw) < 4 or (len(raw) - 4) % 8 or struct.unpack_from("<I", raw)[0] != ACL_VERSION:
        return None
    return [struct.unpack_from("<HHI", raw, 4 + 8 * i) for i in range((len(raw) - 4) // 8)]


def has_acl(path):
    return acl_entries(path) is not None


def shares_with_a_user(path):
    """True when the path's ACL names a user and grants no group anything: then, and only
    then, the mask may be opened to read."""
    entries = acl_entries(path)
    if not entries:
        return False
    if any(tag in (ACL_GROUP_OBJ, ACL_GROUP) and perm for tag, perm, _id in entries):
        return False
    return any(tag == ACL_USER for tag, _perm, _id in entries)


def _settle(path, is_dir):
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        return  # never change what a link points to
    current = stat.S_IMODE(st.st_mode)
    # The owner's bits and the setgid/sticky bits stay; group and other are decided here.
    want = current & 0o7700
    if shares_with_a_user(path):
        want |= 0o050 if is_dir else 0o040
    if want != current:
        os.chmod(path, want)


def share_file(path):
    """A private file: 600, or 640 as the read only mask of the ACL it inherited."""
    _settle(path, is_dir=False)


def share_dir(path):
    """A private folder: 700, or 750 as the read only mask of the ACL it inherited."""
    _settle(path, is_dir=True)


def make_dir(path):
    """Create a private folder (or put an existing one right). Created 700, then opened to
    the folder's ACL users, if any."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    share_dir(path)


def private_file(path):
    """Owner only, whatever ACL the folder gave it: for the secret key."""
    if has_acl(path):
        os.removexattr(path, ACCESS_ACL, follow_symlinks=False)
    if stat.S_IMODE(os.lstat(path).st_mode) != 0o600:
        os.chmod(path, 0o600)


def repair(*paths):
    """Apply the rule to every file and folder under the paths (links are left alone).
    Returns [(path, error)] of what could not be changed, for example a file of another
    account."""
    problems = []

    def fix(path, is_dir):
        try:
            if is_dir:
                share_dir(path)
            elif os.path.basename(path) == SECRET_NAME:
                private_file(path)
            else:
                share_file(path)
        except OSError as exc:
            problems.append((path, exc.strerror or str(exc)))

    for top in paths:
        if os.path.islink(top) or not os.path.exists(top):
            continue
        if not os.path.isdir(top):
            fix(top, False)
            continue
        fix(top, True)
        for folder, dirs, files in os.walk(
                top, onerror=lambda exc: problems.append((exc.filename, exc.strerror))):
            for name in dirs:
                path = os.path.join(folder, name)
                if not os.path.islink(path):
                    fix(path, True)
            for name in files:
                path = os.path.join(folder, name)
                if not os.path.islink(path):
                    fix(path, False)
    return problems


def main(argv=None):
    paths = sys.argv[1:] if argv is None else argv
    if not paths:
        print("usage: python fileperms.py PATH [PATH ...]", file=sys.stderr)
        return 2
    problems = repair(*paths)
    for path, error in problems:
        print(f"fileperms: {path}: {error}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
