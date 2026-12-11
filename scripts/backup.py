"""Back up Nomad Life: the database, and the receipts or the secret key on request.

    .venv/bin/python scripts/backup.py --dest /home/paolo/backup/nomadlife --keep 14
    .venv/bin/python scripts/backup.py --dest /home/paolo/backup/nomadlife --with-receipts

Writes <dest>/nomadlife-YYYY-MM-DD_HHMMSS.tar.gz (mode 600) holding nomad.db, then deletes all
but the newest --keep archives of this kind; other files in <dest> are left alone. The paths
come from config.env, read the same way as the app reads them.

The secret key (data/.secret_key, which signs the session cookies and every emailed link) is
NOT in the archive unless --with-secret-key is given: with the key and a copy of the users table
anyone can forge a session for any account, so the two must not travel together to an off-site
copy. Keep the key somewhere else, once (a password manager). Restoring without it only makes
the app create a new one: everyone signs in again and links emailed earlier stop working.

Receipts are left out unless --with-receipts is given. A receipt never changes once saved (the
app writes a temporary file and renames it), so the nightly off-site copy should take
UPLOAD_DIR as it is: each receipt is then stored once. Put in every nightly archive, the
receipts were stored --keep times over on the server's own disk, which fills up as they grow.
--with-receipts is for a one-off complete archive, for example before moving to a new server.

Safe while the app runs: the database is copied with SQLite's online backup, before the
receipts, so a receipt uploaded meanwhile is at worst an extra file; half written receipts
(*.tmp) are skipped and receipts deleted meanwhile are ignored. The archive is written under a
temporary name and renamed when complete, so a failed run never leaves a partial backup, and a
temporary file left by a run that was killed (no finally block runs then) is removed by a later
run once it is hours old.

The copy is checked (PRAGMA integrity_check, and it must hold the users table) before it goes in
the archive: a copy that fails writes no archive, removes no older one and exits 1.

It may run as another account than the app (setup_vps.md, "Dedicated service account"): one
that reads the database and the receipts through an ACL and cannot write the data folder. The
copy then reads the write-ahead log without changing anything, and when there is no
nomad.db-wal (the app stopped, or between requests) it opens the database as immutable and
starts again if nomad.db changed meanwhile. The secret key stays private to the app's
account; --with-secret-key then says how to copy it once. --check writes nothing and reports
whether this account can read everything a backup needs (and warns when it can read a secret
key it does not own): run it after setting the ACL up and after each deploy.

To restore: stop the app, delete nomad.db-wal and nomad.db-shm if they are there (they belong
to the database being replaced), put nomad.db (and .secret_key, if you kept it) back in the
database folder and the receipts in UPLOAD_DIR, owned by the app's account, then run
`python fileperms.py data uploads` as that account and start the app. Never copy nomad.db by
hand while the app runs: recent changes may still be in nomad.db-wal.
"""
import argparse
import contextlib
import os
import pathlib
import re
import sqlite3
import sys
import tarfile
import tempfile
import time

from dotenv import dotenv_values

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARCHIVE = re.compile(r"^nomadlife-\d{4}-\d{2}-\d{2}_\d{6}\.tar\.gz$")
# The temporary name tempfile.mkstemp gives an archive being written (8 random characters).
PARTIAL = re.compile(r"^\.nomadlife-[a-z0-9_]{8}\.partial$")
# Older than this, a partial archive belongs to a run that was killed, not to one still running.
STALE_SECONDS = 6 * 3600
# A reader that cannot write nomad.db-shm may meet the app in the middle of a checkpoint.
COPY_ATTEMPTS = 3
COPY_PAUSE_SECONDS = 1.0


class BackupError(Exception):
    """A backup that must not be written; the message says why."""


def setting(config, key, default):
    """config.env wins over the environment, as in the app (load_dotenv(override=True))."""
    value = config.get(key)
    if value is None:
        value = os.environ.get(key, default)
    return value


def resolve(path):
    """Like app._abs: "~" is the home folder and relative paths start at the app folder."""
    path = os.path.expanduser(path)
    return path if os.path.isabs(path) else os.path.join(ROOT, path)


def open_database(src, how=None):
    """A connection that reads src without ever changing it, also for an account that cannot
    write the database or its folder. The way that worked ("ro", "rw" or "immutable") is
    appended to the list how, when one is given."""
    if not os.path.isfile(src):  # never create an empty database in its place
        raise FileNotFoundError(src)
    uri = pathlib.Path(src).as_uri()
    ways = [("ro", lambda: sqlite3.connect(uri + "?mode=ro", uri=True)),
            # A WAL database while no connection is open has no nomad.db-shm, which a read
            # only connection cannot create. A normal one can (and removes it again); it only
            # reads.
            ("rw", lambda: sqlite3.connect(src))]
    if not os.path.exists(src + "-wal"):
        # Neither can an account without write access to the folder. With no write-ahead log
        # everything is in nomad.db: read it as it is, without locks or journal files. The app
        # may still open a connection and write meanwhile (on Linux the -wal and -shm go away
        # between requests, not only while the app is stopped): copy_database checks that
        # nomad.db did not change while it was read.
        ways.append(("immutable",
                     lambda: sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True)))
    error = None
    for name, way in ways:
        conn = None
        try:
            conn = way()
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1")
            if how is not None:
                how.append(name)
            return conn
        except sqlite3.DatabaseError as exc:
            if conn is not None:
                conn.close()
            error = error or exc
    raise error


def copy_database(src, dst):
    """A consistent copy of a database that may be in use, including what is still in its
    write-ahead log (nomad.db-wal), without ever changing the original. The copy is one
    self-contained file (rollback journal); the app turns WAL on again when it starts on it.
    Tried again after a pause when SQLite refuses for a moment."""
    for attempt in range(COPY_ATTEMPTS):
        try:
            before = file_state(src)
            how = []
            source = open_database(src, how)
            try:
                target = sqlite3.connect(dst)
                try:
                    source.backup(target)
                    target.execute("PRAGMA journal_mode = DELETE")
                finally:
                    target.close()
                if how == ["immutable"] and (file_state(src) != before
                                             or os.path.exists(src + "-wal")):
                    # Read without locks while the app wrote: the copy may mix two states.
                    raise sqlite3.OperationalError("the database changed while it was read")
            finally:
                source.close()
            return
        except sqlite3.DatabaseError as exc:  # also a damaged nomad.db, never a traceback
            if os.path.exists(dst):
                os.remove(dst)
            if attempt == COPY_ATTEMPTS - 1:
                if os.path.exists(src + "-wal") and not os.path.exists(src + "-shm"):
                    raise BackupError(
                        f"cannot read {src}: its write-ahead log has no {os.path.basename(src)}"
                        f"-shm, which this account cannot create. Run the backup once as "
                        f"the app's account, or start the app.") from exc
                raise BackupError(f"cannot read {src}: {exc}") from exc
            time.sleep(COPY_PAUSE_SECONDS * (attempt + 1))


def file_state(path):
    """What changes when anything writes the file."""
    st = os.stat(path)
    return st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def verify_copy(path):
    """Refuse a copy that is damaged or is not a Nomad Life database."""
    try:
        with contextlib.closing(sqlite3.connect(path)) as conn:
            result = [row[0] for row in conn.execute("PRAGMA integrity_check")]
            users = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                                 "AND name = 'users'").fetchone()
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"the copy of the database cannot be read: {exc}") from exc
    if result != ["ok"]:
        raise BackupError("the copy of the database failed its integrity check: "
                          + "; ".join(map(str, result[:5])))
    if users is None:
        raise BackupError("the copy of the database has no users table: is DATABASE_PATH "
                          "the Nomad Life database?")


def add_receipts(tar, upload_dir):
    """Add every receipt under uploads/, skipping temporary files and files that disappear
    while the backup runs. Size and contents come from the same open file, so a receipt
    replaced meanwhile is stored whole (old or new version). A file or folder this account
    cannot read fails the backup: a complete archive that is missing receipts is not one."""
    count = 0
    unreadable = []

    def refused(exc):
        if not isinstance(exc, FileNotFoundError):
            unreadable.append(exc.filename)

    for folder, dirs, files in os.walk(upload_dir, onerror=refused):
        dirs.sort()
        for name in sorted(files):
            if name.endswith(".tmp"):
                continue
            path = os.path.join(folder, name)
            arcname = os.path.join("uploads", os.path.relpath(path, upload_dir))
            try:
                fh = open(path, "rb")
            except FileNotFoundError:
                continue
            except PermissionError:
                unreadable.append(path)
                continue
            with fh:
                info = tar.gettarinfo(arcname=arcname, fileobj=fh)
                tar.addfile(info, fh)
            count += 1
    if unreadable:
        raise BackupError(unreadable_message(unreadable))
    return count


def unreadable_message(paths):
    shown = "\n".join(f"  {path}" for path in paths[:10])
    more = f"\n  and {len(paths) - 10} more" if len(paths) > 10 else ""
    return (f"this account cannot read {len(paths)} file(s) or folder(s):\n{shown}{more}\n"
            f"Give it read access with an ACL (setup_vps.md, Dedicated service account), then "
            f"run `python fileperms.py data uploads` as the app's account.")


def check_access(db_path, upload_dir, secret_key):
    """What this account can read: ([problems], [lines of what is fine]). Writes nothing."""
    problems, fine = [], []
    for path in (db_path, db_path + "-wal", db_path + "-shm"):
        if os.path.exists(path) and not os.access(path, os.R_OK):
            problems.append(f"cannot read {path}")
    if not problems:
        try:
            with contextlib.closing(open_database(db_path)) as conn:
                tables = conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
            fine.append(f"database readable ({tables} schema entries)")
        except (sqlite3.Error, OSError) as exc:
            problems.append(f"cannot read the database {db_path}: {exc}")
    unreadable, folders, receipts = [], 0, 0
    if os.path.isdir(upload_dir):
        for folder, dirs, files in os.walk(
                upload_dir, onerror=lambda exc: unreadable.append(exc.filename)):
            folders += 1
            for name in dirs:
                path = os.path.join(folder, name)
                if not os.access(path, os.R_OK | os.X_OK):
                    unreadable.append(path)
            for name in files:
                if name.endswith(".tmp"):
                    continue
                receipts += 1
                path = os.path.join(folder, name)
                if not os.access(path, os.R_OK):
                    unreadable.append(path)
        unreadable = sorted(set(unreadable))
        if unreadable:
            problems.append(unreadable_message(unreadable))
        else:
            fine.append(f"{receipts} receipt file(s) in {folders} folder(s) readable")
    else:
        problems.append(f"no receipts folder at {upload_dir}")
    if os.path.exists(secret_key):
        if os.access(secret_key, os.R_OK) and not owned_by_me(secret_key):
            problems.append(f"this account can read {secret_key}, which belongs to another "
                            f"account: the session key must stay private to the app "
                            f"(setfacl -b {secret_key}, or restart the app)")
        else:
            fine.append("secret key private" if not os.access(secret_key, os.R_OK)
                        else "secret key owned by this account")
    return problems, fine


def owned_by_me(path):
    return os.stat(path).st_uid == os.geteuid()


def remove_stale_partials(dest):
    """Delete partial archives left by runs that were killed part way (a reboot, the
    out-of-memory killer), which nothing else ever removes. Only hours-old ones, so a run
    still writing is never touched."""
    now = time.time()
    removed = []
    for name in os.listdir(dest):
        path = os.path.join(dest, name)
        if PARTIAL.match(name) and now - os.path.getmtime(path) > STALE_SECONDS:
            os.remove(path)
            removed.append(name)
    return removed


def prune(dest, keep):
    """Delete all but the newest `keep` archives made by this script."""
    archives = sorted(name for name in os.listdir(dest) if ARCHIVE.match(name))
    removed = archives[:-keep]
    for name in removed:
        os.remove(os.path.join(dest, name))
    return removed


def main(argv=None):
    parser = argparse.ArgumentParser(description="Back up the Nomad Life database.")
    parser.add_argument("--dest", help="folder that holds the backups")
    parser.add_argument("--keep", type=int, default=8, help="how many backups to keep (default 8)")
    parser.add_argument("--config", default=os.path.join(ROOT, "config.env"),
                        help="the app's config.env (default: the one next to app.py)")
    parser.add_argument("--with-receipts", action="store_true",
                        help="also put every receipt in the archive (a one-off complete copy)")
    parser.add_argument("--with-secret-key", action="store_true",
                        help="also put data/.secret_key in the archive (not with the users table "
                             "to an off-site copy: together they allow forged sessions)")
    parser.add_argument("--check", action="store_true",
                        help="write nothing: report whether this account can read the database "
                             "and every receipt, and cannot read the secret key")
    args = parser.parse_args(argv)
    if args.keep < 1:
        parser.error("--keep must be at least 1")
    if not args.dest and not args.check:
        parser.error("--dest is required")

    os.umask(0o077)
    config = dotenv_values(args.config) if os.path.exists(args.config) else {}
    db_path = resolve(setting(config, "DATABASE_PATH", "data/nomad.db"))
    upload_dir = resolve(setting(config, "UPLOAD_DIR", "uploads"))
    secret_key = os.path.join(os.path.dirname(db_path), ".secret_key")
    if not os.path.isfile(db_path):
        print(f"backup: no database at {db_path}", file=sys.stderr)
        return 1
    if args.check:
        problems, fine = check_access(db_path, upload_dir, secret_key)
        for line in fine:
            print(f"check: ok: {line}")
        for line in problems:
            print(f"check: PROBLEM: {line}", file=sys.stderr)
        return 1 if problems else 0
    if args.with_secret_key and os.path.isfile(secret_key) \
            and not os.access(secret_key, os.R_OK):
        print(f"backup: cannot read {secret_key}: it is private to the app's account, as it "
              f"should be. Copy it once to your password manager instead, for example:\n"
              f"  sudo cat {secret_key}", file=sys.stderr)
        return 1

    dest = os.path.abspath(os.path.expanduser(args.dest))
    try:
        os.makedirs(dest, exist_ok=True)
        if not os.access(dest, os.W_OK | os.X_OK):
            raise PermissionError
    except PermissionError:
        # /var/backups belongs to root: the folder is made once, owned by the app's user.
        print(f"backup: cannot write to {dest}. Create it once for this user, for example:\n"
              f"  sudo install -d -o $(id -un) -g $(id -gn) -m 700 {dest}", file=sys.stderr)
        return 1
    stale = remove_stale_partials(dest)
    name = f"nomadlife-{time.strftime('%Y-%m-%d_%H%M%S')}.tar.gz"
    fd, partial = tempfile.mkstemp(dir=dest, prefix=".nomadlife-", suffix=".partial")
    os.close(fd)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            db_copy = os.path.join(tmp, "nomad.db")
            copy_database(db_path, db_copy)
            verify_copy(db_copy)
            with tarfile.open(partial, "w:gz") as tar:
                tar.add(db_copy, arcname="nomad.db")
                if args.with_secret_key and os.path.isfile(secret_key):
                    tar.add(secret_key, arcname=".secret_key")
                receipts = None
                if args.with_receipts:
                    receipts = add_receipts(tar, upload_dir) if os.path.isdir(upload_dir) else 0
        os.chmod(partial, 0o600)
        os.replace(partial, os.path.join(dest, name))
    except BackupError as exc:
        print(f"backup: {exc}. No archive was written.", file=sys.stderr)
        return 1
    finally:
        if os.path.exists(partial):
            os.remove(partial)

    removed = prune(dest, args.keep)
    size = os.path.getsize(os.path.join(dest, name))
    details = [f"{size} bytes"]
    if receipts is not None:
        details.append(f"{receipts} receipt files")
    if removed:
        details.append(f"removed {len(removed)} old")
    if stale:
        details.append(f"removed {len(stale)} left by an interrupted run")
    print(f"backup: {os.path.join(dest, name)} ({', '.join(details)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
