"""Copy an app's live SQLite databases as root, without letting SQLite near the app's directory.

The database directory belongs to the app. SQLite opens a database by path, follows a link there,
and opens or creates <name>-wal and <name>-shm beside it, so root must not point it at that
directory. Instead the database and its WAL are copied byte by byte, through the directory's
descriptor and without following a link, into a directory only root can enter. SQLite then opens
that private copy and folds the WAL in, which leaves one complete file.

A byte copy is only consistent while nobody changes what was already read, so the copy holds the
locks a SQLite reader would (https://www.sqlite.org/lockingv3.html and walformat.html):

- SHARED on the database file: nobody writes the database in a rollback-journal mode, and nobody
  deletes the WAL. An app that writes at that moment waits, as it does for any reader.
- with a WAL, also the checkpoint lock and one read mark in <name>-shm: nobody moves pages from the
  WAL into the database, and nobody restarts the WAL. The app can go on appending to it: a commit
  that is only partly in the copy fails its checksum, and SQLite ignores it.

A rollback journal is never copied. It can name another file that SQLite then deletes, and it only
matters after a crash in mid-write; that database is refused, and the app repairs it when it starts.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import shutil
import sqlite3
import stat
import time

LOCK_TIMEOUT = 30                  # seconds to wait for a database the app keeps locked
RETRY = 0.05
MAX_LINKS = 10
WAL_HEADER = 32
# Byte offsets of SQLite's locks: in the database file, and in <name>-shm.
PENDING, RESERVED, SHARED, SHARED_SIZE = 0x40000000, 0x40000001, 0x40000002, 510
SHM_CHECKPOINT, SHM_READ_MARK = 121, 127

_O_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_O_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class DbError(Exception):
    pass


def open_dir(path: str) -> int:
    """Open the absolute directory `path`. A link on the way is followed only where nobody but root
    can have made it: in a directory that is root's and that no one else can write."""
    fd, todo, links = os.open("/", _O_DIR), [c for c in path.split("/") if c], 0
    try:
        while todo:
            part = todo.pop(0)
            st = os.stat(part, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                above, links = os.fstat(fd), links + 1
                if above.st_uid not in (0, os.geteuid()) or above.st_mode & 0o022 or links > MAX_LINKS:
                    raise DbError(f"{path}: {show(part)} is a link that root did not make")
                target = os.readlink(part, dir_fd=fd)
                todo[:0] = [c for c in target.split("/") if c]
                if not target.startswith("/"):
                    continue
                part = "/"
            nxt = os.open(part, _O_DIR, dir_fd=fd)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


def databases(dir_fd: int) -> list[str]:
    """The *.db files in the directory: regular files only, so never a link."""
    out = []
    for name in sorted(os.listdir(dir_fd)):
        if name.endswith(".db") and not name.startswith("."):
            with contextlib.suppress(FileNotFoundError):
                if stat.S_ISREG(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
                    out.append(name)
    return out


def copy(dir_fd: int, name: str, out: str) -> None:
    """Copy the database `name`, WAL included, to `out`/`name`. `out` must be root's alone."""
    deadline = time.monotonic() + LOCK_TIMEOUT
    work = os.path.join(out, ".copy")
    while True:
        os.mkdir(work, 0o700)
        try:
            why = _attempt(dir_fd, name, work)
            if why is None:
                _fold(name, work)
                os.rename(os.path.join(work, "copy.db"), os.path.join(out, name))
                return
        finally:
            shutil.rmtree(work)
        if time.monotonic() >= deadline:
            raise DbError(f"{show(name)} {why}")
        time.sleep(RETRY)


def show(name: str) -> str:
    """A name the app chose, safe to print."""
    return name if name.isprintable() else ascii(name)


def _attempt(dir_fd: int, name: str, work: str) -> str | None:
    """Copy the database and its WAL into `work`. None, or why it has to be tried again.

    The locks belong to this process and one file: closing any descriptor of that file drops them.
    So each file is opened once, and looked at again only with stat."""
    with contextlib.ExitStack() as files:
        def opened(suffix: str):
            f = _open(dir_fd, name + suffix)
            return files.enter_context(f) if f else None

        db = opened("")
        if db is None:
            return "disappeared"
        if not _lock(db, PENDING):              # as SQLite does it, so a waiting writer goes first
            return "is locked by the app"
        shared = _lock(db, SHARED, SHARED_SIZE)
        fcntl.lockf(db, fcntl.LOCK_UN, 1, PENDING)
        if not shared:
            return "is locked by the app"
        if not _writer(db) and _journal(opened("-journal")) and not _writer(db):
            return ("was left half written by a crash; start the app, which lets SQLite repair it, "
                    "and then deploy again")
        shm = opened("-shm")
        if shm and not (_lock(shm, SHM_CHECKPOINT) and _lock(shm, SHM_READ_MARK)):
            return "is locked by the app"
        wal = opened("-wal")
        header = os.pread(wal.fileno(), WAL_HEADER, 0) if wal else b""

        sizes = [os.fstat(f.fileno()).st_size if f else 0 for f in (db, wal)]
        st = os.statvfs(work)
        if (need := sizes[0] + 2 * sizes[1]) > (free := st.f_bavail * st.f_frsize):
            raise DbError(f"not enough free space to back up {show(name)}: {free} bytes free, {need} needed")
        _copy(db, sizes[0], os.path.join(work, "copy.db"))
        if wal:
            _copy(wal, sizes[1], os.path.join(work, "copy.db-wal"))

        # The app may have started, and opened the database in WAL mode, after the locks were taken.
        if not (_same(dir_fd, name + "-shm", shm) and _same(dir_fd, name + "-wal", wal)
                and header == (os.pread(wal.fileno(), WAL_HEADER, 0) if wal else b"")):
            return "kept changing while it was copied"
    return None


def _open(dir_fd: int, name: str):
    """Open a regular file; None when there is none."""
    try:
        fd = os.open(name, _O_FILE, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise DbError(f"{show(name)} cannot be opened (is it a link?): {e.strerror}") from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise DbError(f"{show(name)} is not a regular file")
    return os.fdopen(fd, "rb", buffering=0)


def _lock(f, start: int, size: int = 1) -> bool:
    try:
        fcntl.lockf(f, fcntl.LOCK_SH | fcntl.LOCK_NB, size, start)
    except (BlockingIOError, PermissionError):
        return False
    return True


def _writer(db) -> bool:
    """Whether the app is in a write transaction, which holds the RESERVED lock."""
    if not _lock(db, RESERVED):
        return True
    fcntl.lockf(db, fcntl.LOCK_UN, 1, RESERVED)
    return False


def _journal(f) -> bool:
    """Whether a rollback journal has content. SQLite empties, zeroes, or deletes a finished one."""
    return f is not None and f.read(1) not in (b"", b"\0")


def _same(dir_fd: int, name: str, f) -> bool:
    try:
        now = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return f is None
    return f is not None and os.path.samestat(now, os.fstat(f.fileno()))


def _copy(f, size: int, dst: str) -> None:
    """The first `size` bytes, so an app that keeps appending cannot keep the copy going."""
    f.seek(0)
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as out:
        while size > 0 and (chunk := f.read(min(size, 1024 * 1024))):
            out.write(chunk)
            size -= len(chunk)


def _fold(name: str, work: str) -> None:
    """Open the private copy, which fails when it is no database, and fold its WAL into it."""
    path = os.path.join(work, "copy.db")
    try:
        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as c:
            c.execute("PRAGMA schema_version").fetchone()
            busy = c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    except sqlite3.Error as e:
        raise DbError(f"{show(name)} cannot be backed up: {e}") from None
    if busy or os.path.exists(f"{path}-wal"):
        raise DbError(f"{show(name)} cannot be backed up: its WAL could not be folded in")
