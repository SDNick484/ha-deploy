"""Root verbs for release mode, reached only through doas (bin/ha-deploy-root <verb> <id>).

    build         build the requested commit as the project's build user; place it at /opt/<name>/releases/<sha>
    apply-system  apply the system side of that release's manifest: user, packages, init
                  scripts, cron files, directories; prints {"changed": [...]}
    snapshot      copy the data directories of the running release to BACKUP_DIR/<id>/<name>/<n>
                  (SQLite through the online backup, as the service user); prints <name>
    restore       stop the services and make each data directory match the requested snapshot
    activate      point /opt/<name>/current at the requested release; keep it and the previous one
    migrate       run the manifest's migrate command as the service user in the requested release

Every verb takes one registered project id and nothing else. What it needs beyond that comes
from root-owned files (the registry, a release directory this helper wrote) or is hostile input
and validated as such:

- artifacts/<id>/request.json is written by `deploy`. It is opened without following links,
  through a directory descriptor that was itself opened without following links, size-capped,
  and copied into root-only staging before use. It names a commit and a snapshot, no more: the
  source of a release comes from GitHub (hadeploy/mirror.py), never from `deploy`.
- Data directories are owned by the app's service user. They are walked through directory
  descriptors without following any link; sockets, FIFOs, devices, and links are not copied;
  restore writes each file under a fresh name and renames it into place, so a link the app
  planted is replaced, never written through. SQLite files are read by the online backup API
  running as the service user, so a link swapped in under a database name gives the backup no
  more access than the app already has.
- The build output is written by the project's own build user. It is never moved into place: it is copied,
  entry by entry, into a fresh root-owned tree, refusing anything the build user did not write,
  anything that is not a directory, regular file, or symlink, links that leave the tree, and
  trees over MAX_RELEASE. Setuid and setgid bits are dropped on the way.

No code from an app repo runs as root here: `build` runs as the project's build user and `migrate` and cron
jobs run as the service user, each through su-exec with a fixed, minimal environment. The one
exception is the init script, which OpenRC runs.

Paths that come from the registry or a manifest (/opt/<name>, /var/lib/<name>, /var/log/<name>)
are resolved with _host(), which is the identity in production; tests move ROOT to a temporary
directory. Fixed paths are module constants for the same reason.
"""
from __future__ import annotations

import ctypes
import datetime as dt
import hashlib
import itertools
import json
import os
import re
import platform
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

from . import APK, BACKUP_DIR, BUILD_DIR, BUILD_USER, RC_SERVICE, REGISTRY, ROOT_TMP, STATE_DIR, SU_EXEC
from . import manifest as mf
from . import mirror
from . import registry as reg
from . import rootctl

ROOT = "/"
ROOT_UID = 0
PROC = "/proc"
INITD = "/etc/init.d"
PERIODIC = "/etc/periodic"
CRONTABS = "/etc/crontabs"
ADDUSER = "/usr/sbin/adduser"
ADDGROUP = "/usr/sbin/addgroup"
PYTHON = sys.executable or "/usr/bin/python3"
SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
SNAP_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{7}\Z")
REQUEST_KEYS = {"id", "sha", "snapshot"}
MAX_REQUEST = 4096
MAX_RELEASE = 2 * 1024**3          # bytes of regular-file content in one release
MAX_SCRIPT = 1024 * 1024           # an init or cron script named by the manifest
MAX_DEPTH = 128                    # directory depth in a build output or a data directory
BUILD_TIMEOUT = 900
SQLITE_TIMEOUT = 600
MIGRATE_TIMEOUT = 900
APK_TIMEOUT = 600                  # apk add, which downloads
APK_INFO_TIMEOUT = 60              # apk info -e, local
USER_TIMEOUT = 60                  # adduser, addgroup
STOP_TIMEOUT = 120                 # rc-service <service> stop in restore
KILL_WAIT = 10                     # seconds to wait for a killed process group's leader
SWEEP_ROUNDS = 50                  # passes over /proc when stopping what the build left running
SWEEP_PAUSE = 0.05
SWEEP_CLEAN = 3                    # empty passes in a row that end the sweep
# Free space that must be there before a build or a snapshot starts. A release can be
# MAX_RELEASE (2 GiB) and the deployer keeps two, but the limit is a ceiling and most apps are a
# fraction of it: a floor that demanded the ceiling would refuse every deploy on a small host.
# 1 GiB leaves room for a typical build (source, output, and the copy of the output) and, with
# the floor on the scratch filesystem as well, keeps the apps that are running from being starved
# of disk by a build that fills it.
MIN_FREE_BUILD = 1024**3           # on the filesystem of the releases, and on the one of BUILD_DIR
# A snapshot is about the size of the last one. The margin covers growth since then.
SNAPSHOT_MARGIN = 128 * 1024**2    # added to the newest snapshot's size
SNAPSHOT_RESERVE = 64 * 1024**2    # never used by a snapshot, however much the data has grown
PIPE_GRACE = 10.0                  # seconds for the end of a database backup to arrive once it has exited
MIN_FREE_SNAPSHOT = 256 * 1024**2  # the whole requirement when the project has no snapshot yet
BUILD_NICE = 10                    # CPU priority of the build child, on top of its own (0 to 19)
IOPRIO_CLASS_IDLE = 3              # the I/O scheduler serves the idle class only when no one else waits
IOPRIO_CLASS_SHIFT = 13
IOPRIO_WHO_PROCESS = 1
# ioprio_set has no libc wrapper. Its number by machine; an unknown machine skips the I/O class.
IOPRIO_SET = {"x86_64": 251, "aarch64": 30, "arm64": 30, "riscv64": 30, "i386": 289, "i686": 289,
              "armv7l": 314, "armv8l": 314, "ppc64le": 273, "s390x": 282}
SQLITE_MAGIC = b"SQLite format 3\x00"
SQLITE_SIDECARS = ("-wal", "-shm", "-journal")
BUILD_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
RESERVED = ("COMMIT", ".ha-deploy")   # top-level names in a release that only this helper writes

_O_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_O_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class RelError(Exception):
    pass


def _run(argv: list[str], **kw) -> subprocess.CompletedProcess:
    """Every external command goes through here, so tests can replace it.

    Takes subprocess.run's arguments. With start_new_session=True and a timeout, the command is
    its own process group, and a timeout kills that whole group, not only the command, before
    TimeoutExpired is raised as subprocess.run raises it."""
    if not kw.get("start_new_session") or kw.get("timeout") is None:
        return subprocess.run(argv, **kw)
    kw = dict(kw)
    timeout = kw.pop("timeout")
    if kw.pop("capture_output", False):
        kw["stdout"] = kw["stderr"] = subprocess.PIPE
    proc = subprocess.Popen(argv, **kw)
    try:
        out, err = proc.communicate(timeout=timeout)
    except BaseException:                   # the timeout, or an interrupt: leave nothing behind
        _kill_group(proc)
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=KILL_WAIT)
    except subprocess.TimeoutExpired:
        print(f"{os.path.basename(proc.args[0])} (pid {proc.pid}) did not stop after SIGKILL",
              file=sys.stderr)
    for f in (proc.stdout, proc.stderr):
        if f is not None:
            f.close()


def _uid_pids(uid: int) -> list[int]:
    """Live processes whose real, effective, or saved uid is `uid`, read from /proc."""
    pids = []
    for name in os.listdir(PROC):
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(PROC, name, "status"), encoding="utf-8", errors="replace") as f:
                fields = dict(line.split(":", 1) for line in f if ":" in line)
        except OSError:                     # gone since the listing
            continue
        state, uids = fields.get("State", "").split(), fields.get("Uid", "").split()
        if not state or state[0] in ("Z", "X") or len(uids) < 3:
            continue                        # a zombie is already dead; its parent reaps it
        try:
            if uid in {int(u) for u in uids[:3]}:
                pids.append(int(name))
        except ValueError:
            continue
    return pids


def build_user(pid: str) -> str:
    """The user that runs one project's build command and nothing else. Every project has its own,
    so a process that slips past the sweep can reach no other project's build. An id that would
    make a name longer than the 32 characters Linux allows is hashed."""
    name = f"{BUILD_USER}-{pid}"
    if len(name) > 32:
        name = f"{BUILD_USER}-{hashlib.sha256(pid.encode()).hexdigest()[:32 - len(BUILD_USER) - 1]}"
    return name


def _ensure_build_user(user: str) -> tuple[int, int]:
    if not _group_exists(user):
        _check([ADDGROUP, "-S", user], "creating the build group", USER_TIMEOUT)
    if not _user_exists(user):
        _check([ADDUSER, "-S", "-D", "-H", "-h", "/var/empty", "-s", "/sbin/nologin", "-G", user, user],
               "creating the build user", USER_TIMEOUT)
    return _ids(user)


def _drop_crontab(user: str) -> None:
    """Where the host lets any user install a crontab, a build could leave one that crond runs."""
    try:
        os.unlink(os.path.join(CRONTABS, user))
    except FileNotFoundError:
        pass


def _sweep_uid(uid: int) -> int:
    """Kill every process owned by `uid`; the number of processes signalled.

    Only for a project's build user after its build: one build runs at a time (the global lock), and
    nothing else runs as that user, so whatever is left is the build's. Repeats until SWEEP_CLEAN
    passes over /proc in a row find nothing: a process that forks and exits while the directory is
    read is missed by a single pass."""
    if uid in (0, os.getuid()):
        raise RelError(f"refusing to stop every process of uid {uid}")
    killed: set[int] = set()
    clean = 0
    for _ in range(SWEEP_ROUNDS):
        pids = _uid_pids(uid)
        clean = 0 if pids else clean + 1
        if clean == SWEEP_CLEAN:
            return len(killed)
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
                killed.add(pid)
            except ProcessLookupError:
                pass
        time.sleep(SWEEP_PAUSE)
    if left := _uid_pids(uid):
        print(f"{len(left)} processes of build uid {uid} are still running after "
              f"{SWEEP_ROUNDS} passes: {' '.join(map(str, left[:10]))}", file=sys.stderr)
    return len(killed)


def run_as_build_user(user: str, uid: int, argv: list[str], *, preexec_fn=None, **kw) -> subprocess.CompletedProcess:
    """Run `argv` as a build user, in a session of its own and at lowered priority, with whatever else
    _run takes (a timeout among it). The build user runs builds and nothing else, so when this returns
    or raises, nothing of it is left: no process, and no crontab."""
    lower = _lowered_priority()

    def before() -> None:
        lower()
        if preexec_fn is not None:
            preexec_fn()
    kw.setdefault("stdin", subprocess.DEVNULL)
    try:
        return _run([SU_EXEC, user, *argv], start_new_session=True, preexec_fn=before, **kw)
    finally:
        _drop_crontab(user)
        if n := _sweep_uid(uid):
            print(f"stopped {n} processes the build left running", flush=True)
        _drop_crontab(user)          # again: a process may have put it back while it lived


def _load_projects() -> dict[str, reg.Project]:
    return reg.load(REGISTRY)


def _ids(user: str) -> tuple[int, int]:
    import pwd
    pw = pwd.getpwnam(user)
    return pw.pw_uid, pw.pw_gid


def _user_exists(user: str) -> bool:
    import pwd
    try:
        pwd.getpwnam(user)
    except KeyError:
        return False
    return True


def _group_exists(group: str) -> bool:
    import grp
    try:
        grp.getgrnam(group)
    except KeyError:
        return False
    return True


def _host(path: str) -> str:
    """Where a registry or manifest path lives on this filesystem (itself, unless tests moved ROOT)."""
    return path if ROOT == "/" else ROOT.rstrip("/") + path


def _project(pid: str) -> reg.Project:
    p = _load_projects().get(pid)
    if p is None:
        raise RelError(f"unknown project {pid!r}")
    if p.mode != "release":
        raise RelError(f"project {pid} is not in release mode (mode=release)")
    return p


# ---------------------------------------------------------------- descriptors, not paths

def _open_dir(path: str) -> int:
    """Open a directory without following a link at any component of its path."""
    if not os.path.isabs(path):
        raise RelError(f"{path} is not an absolute path")
    fd = os.open("/", _O_DIR)
    try:
        for part in [c for c in path.split("/") if c]:
            if part in (".", ".."):
                raise RelError(f"{path} is not a normalised path")
            nfd = os.open(part, _O_DIR, dir_fd=fd)
            os.close(fd)
            fd = nfd
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_file(dir_fd: int, rel: str, limit: int) -> tuple[bytes, os.stat_result]:
    """Read dir_fd/rel, a regular file of at most `limit` bytes, following no link on the way."""
    parts = rel.split("/")
    fd = os.dup(dir_fd)
    try:
        for part in parts[:-1]:
            nfd = os.open(part, _O_DIR, dir_fd=fd)
            os.close(fd)
            fd = nfd
        ffd = os.open(parts[-1], _O_FILE, dir_fd=fd)
    finally:
        os.close(fd)
    with os.fdopen(ffd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise RelError(f"{rel} is not a regular file")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise RelError(f"{rel} is larger than {limit} bytes")
    return data, st


def _check_root_dir(path: str) -> None:
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise RelError(f"{path} is not a directory")
    if st.st_uid != ROOT_UID or st.st_mode & 0o022:
        raise RelError(f"{path} must be owned by root and not group or world writable")


def _releases(p: reg.Project) -> str:
    """The host path of <dest>/releases, created root-owned, after checking <dest> is root's."""
    dest = _host(p.dest)
    for d in (dest, os.path.join(dest, "releases")):
        if not os.path.lexists(d):
            os.mkdir(d, 0o755)
            os.chmod(d, 0o755)
        _check_root_dir(d)
    return os.path.join(dest, "releases")


def _rmtree(path: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        _remove_dir(path)
    else:
        os.unlink(path)


def _remove_dir(name: str, dir_fd: int | None = None) -> None:
    """Remove a directory and all in it, following no link. Its owner chose how deep it goes, and
    shutil.rmtree recurses or holds a descriptor per level. Here each directory's subdirectories are
    moved up into `name` before it is removed, so nothing is ever more than two levels down."""
    prefix, count = f".ha-deploy-rm-{secrets.token_hex(8)}-", itertools.count()
    top = os.open(name, _O_DIR, dir_fd=dir_fd)
    try:
        while entries := _entries(top):
            for entry, is_dir in entries:
                if not is_dir:
                    os.unlink(entry, dir_fd=top)
                    continue
                fd = os.open(entry, _O_DIR, dir_fd=top)
                try:
                    for inner, inner_is_dir in _entries(fd):
                        if inner_is_dir:
                            os.rename(inner, f"{prefix}{next(count)}", src_dir_fd=fd, dst_dir_fd=top)
                        else:
                            os.unlink(inner, dir_fd=fd)
                finally:
                    os.close(fd)
                os.rmdir(entry, dir_fd=top)
    finally:
        os.close(top)
    os.rmdir(name, dir_fd=dir_fd)


def _entries(fd: int) -> list[tuple[str, bool]]:
    with os.scandir(fd) as it:
        return [(e.name, e.is_dir(follow_symlinks=False)) for e in it]


# ---------------------------------------------------------------- shared

def _free_bytes(path: str) -> int:
    """Bytes a non-root writer can still use on the filesystem holding `path`, which need not
    exist yet: the nearest directory above it that does is asked."""
    while not os.path.lexists(path) and os.path.dirname(path) != path:
        path = os.path.dirname(path)
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def _need_space(path: str, need: int, what: str, then: str) -> None:
    free = _free_bytes(path)
    if free < need:
        raise RelError(f"not enough free space on {path} for {what}: {free} bytes free, "
                       f"{need} needed; {then}")


def _tree_size(path: str) -> int:
    """Bytes of regular-file content under `path`. Nothing is followed: a link, even one to a
    directory, counts for nothing, and a directory that is a link is not entered."""
    if not stat.S_ISDIR(os.lstat(path).st_mode):
        return 0
    total, todo = 0, [path]
    while todo:
        with os.scandir(todo.pop()) as it:
            for e in it:
                st = e.stat(follow_symlinks=False)
                if stat.S_ISDIR(st.st_mode):
                    todo.append(e.path)
                elif stat.S_ISREG(st.st_mode):
                    total += st.st_size
    return total


def _lowered_priority():
    """The pre-exec step for the build child: lowers its CPU priority and puts it in the idle
    I/O class, and both are inherited through su-exec and everything the build starts. It is
    for the child only; the helper keeps its own priority. libc is loaded here, before the fork,
    so the step between fork and exec only calls into it. A host that refuses the I/O class
    (a kernel or sandbox without ioprio_set) is not an error."""
    nr = IOPRIO_SET.get(platform.machine())
    try:
        syscall = ctypes.CDLL(None, use_errno=True).syscall if nr is not None else None
    except (OSError, AttributeError):
        syscall = None

    def lower() -> None:
        os.nice(BUILD_NICE)
        if syscall is not None:
            syscall(nr, IOPRIO_WHO_PROCESS, 0, IOPRIO_CLASS_IDLE << IOPRIO_CLASS_SHIFT)

    return lower


def release_dir(p: reg.Project, sha: str) -> str:
    return f"{p.dest}/releases/{sha}"


def load_request(p: reg.Project, stage: str) -> dict:
    """Read artifacts/<id>/request.json, which `deploy` writes, as hostile input."""
    dfd = _open_dir(os.path.join(STATE_DIR, "artifacts", p.id))
    local = os.path.join(stage, "request.json")
    try:
        # /proc/self/fd/<n> is the directory opened above, so only the last component is looked
        # up again, and _copy_untrusted opens that with O_NOFOLLOW.
        rootctl._copy_untrusted(f"/proc/self/fd/{dfd}/request.json", local, limit=MAX_REQUEST)
    except rootctl.PromoteError as e:
        raise RelError(f"request.json: {_why(e)}") from None
    finally:
        os.close(dfd)
    try:
        with open(local, encoding="utf-8") as f:
            req = json.load(f)
    except (ValueError, UnicodeDecodeError):
        raise RelError("request.json is not valid JSON") from None
    # Never echo the request back: the deploy user wrote it, and stderr goes to its log.
    if not isinstance(req, dict) or set(req) - REQUEST_KEYS:
        raise RelError("request.json must be an object with only id, sha, and snapshot")
    if req.get("id") != p.id:
        raise RelError(f"request.json is not for project {p.id}")
    if not isinstance(req.get("sha"), str) or not SHA_RE.match(req["sha"]):
        raise RelError("request.json sha must be 40 lowercase hex characters")
    snap = req.get("snapshot")
    if snap is None:
        req.pop("snapshot", None)
    elif not isinstance(snap, str) or not SNAP_RE.match(snap):
        raise RelError("request.json snapshot must look like YYYYmmdd-HHMMSS-<sha7>")
    return req


def _why(e: Exception) -> str:
    msg = str(e)
    return "too large" if "too large" in msg else "not a regular file" if "regular" in msg else "unreadable"


def _staged():
    os.makedirs(ROOT_TMP, mode=0o700, exist_ok=True)
    os.chmod(ROOT_TMP, 0o700)
    return tempfile.TemporaryDirectory(dir=ROOT_TMP)


def _parse_checked(text: bytes, p: reg.Project, where: str) -> mf.Manifest:
    try:
        m = mf.parse(text.decode("utf-8"))
    except UnicodeDecodeError:
        raise RelError(f"{where}: not UTF-8") from None
    except mf.ManifestError as e:
        raise RelError(f"{where}: {e}") from None
    if problems := mf.check_pins(m, p):
        raise RelError(f"{where} is outside the registry pins for {p.id} (needs a registry edit): "
                       + "; ".join(problems))
    return m


def load_manifest(p: reg.Project, sha: str) -> mf.Manifest:
    """The manifest a release was built with, from <release>/.ha-deploy/app.toml (root-owned)."""
    rel = _host(release_dir(p, sha))
    if not os.path.isfile(os.path.join(rel, "COMMIT")):
        raise RelError(f"release {sha[:7]} of {p.id} is not built")
    fd = _open_dir(rel)
    try:
        text, _ = _read_file(fd, ".ha-deploy/app.toml", mf.MAX_BYTES)
    finally:
        os.close(fd)
    return _parse_checked(text, p, f"the manifest of release {sha[:7]}")


# ---------------------------------------------------------------- build

class _Copy:
    """Copy a build output into a fresh root-owned tree without trusting it."""

    def __init__(self, out_path: str, build_uid: int, dst: str):
        self.out_path, self.uid, self.dst = out_path, build_uid, dst
        self.budget = MAX_RELEASE
        self.links: list[str] = []          # relative paths of the symlinks copied

    def run(self, out_fd: int) -> None:
        os.mkdir(self.dst, 0o755)
        self._dir(out_fd, "", 0)
        for rel in self.links:
            self._check_link(rel)

    def _dir(self, fd: int, rel: str, depth: int) -> None:
        if depth > MAX_DEPTH:
            raise RelError(f"build output is deeper than {MAX_DEPTH} directories")
        with os.scandir(fd) as it:
            names = sorted(e.name for e in it)
        for name in names:
            path = f"{rel}{name}"
            if not rel and name in RESERVED:
                raise RelError(f"build output must not contain {name}: the deployer writes it")
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            target = os.path.join(self.dst, path)
            if stat.S_ISDIR(st.st_mode):
                cfd = os.open(name, _O_DIR, dir_fd=fd)
                try:
                    os.mkdir(target, 0o755)
                    self._dir(cfd, f"{path}/", depth + 1)
                finally:
                    os.close(cfd)
            elif stat.S_ISREG(st.st_mode):
                self._file(fd, name, path, target)
            elif stat.S_ISLNK(st.st_mode):
                os.symlink(self._link_target(os.readlink(name, dir_fd=fd), rel), target)
                self.links.append(path)
            else:
                raise RelError(f"build output {path!r} is not a file, directory, or symlink")

    def _file(self, fd: int, name: str, path: str, target: str) -> None:
        ffd = os.open(name, _O_FILE, dir_fd=fd)
        with os.fdopen(ffd, "rb") as fin:
            st = os.fstat(fin.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise RelError(f"build output {path!r} changed while it was copied")
            if st.st_uid != self.uid:
                # A hard link to someone else's file (the build user cannot create one it may
                # not read and write, but do not depend on protected_hardlinks).
                raise RelError(f"build output {path!r} was not written by the build user")
            mode = 0o755 if st.st_mode & 0o100 else 0o644
            wfd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
            with os.fdopen(wfd, "wb") as fout:
                while chunk := fin.read(1024 * 1024):
                    self.budget -= len(chunk)
                    if self.budget < 0:
                        raise RelError(f"build output is over the size limit of {MAX_RELEASE} bytes")
                    fout.write(chunk)
                os.fchmod(fout.fileno(), mode)

    def _link_target(self, target: str, rel_dir: str) -> str:
        """A link the build wrote as an absolute path into its own output becomes relative."""
        out = self.out_path.rstrip("/")
        if target == out or target.startswith(out + "/"):
            inside = target[len(out):].lstrip("/") or "."
            target = os.path.relpath(inside, rel_dir.rstrip("/") or ".")
        return target

    def _check_link(self, rel: str) -> None:
        target = os.readlink(os.path.join(self.dst, rel))
        lexical = os.path.normpath(os.path.join(os.path.dirname(rel), target))
        if os.path.isabs(target) or lexical == ".." or lexical.startswith("../"):
            raise RelError(f"build output link {rel!r} points outside the release")
        # Each link can stay inside on its own and still leave in combination (a/up -> ..,
        # b -> a/up/..), so resolve it for real in the new tree. Only this helper has written to
        # that tree, and resolving reads links, never file contents.
        base = os.path.realpath(self.dst)
        real = os.path.realpath(os.path.join(self.dst, rel))
        if real != base and not real.startswith(base + "/"):
            raise RelError(f"build output link {rel!r} resolves outside the release")


def _place_script(src_fd: int, rel: str, tree: str, *, executable: bool) -> None:
    """Copy a script the manifest names from the commit into the release, at its repo path."""
    data, st = _read_file(src_fd, rel, MAX_SCRIPT)
    if executable and not st.st_mode & 0o100:
        raise RelError(f"{rel} must be executable (git update-index --chmod=+x {rel})")
    parts = rel.split("/")
    cur = tree
    for part in parts[:-1]:
        cur = os.path.join(cur, part)
        if not os.path.lexists(cur):
            os.mkdir(cur, 0o755)
        elif os.path.islink(cur) or not os.path.isdir(cur):
            raise RelError(f"build output {cur[len(tree) + 1:]!r} is in the way of {rel}")
    target = os.path.join(tree, rel)
    if os.path.lexists(target):
        if os.path.isdir(target) and not os.path.islink(target):
            raise RelError(f"build output {rel!r} is a directory, but the manifest names a script there")
        os.unlink(target)
    with open(target, "xb") as f:
        f.write(data)
    os.chmod(target, 0o755 if st.st_mode & 0o100 else 0o644)


def _extract_source(p: reg.Project, sha: str, stage: str, src: str) -> None:
    """Unpack commit `sha`, as root itself got it from the pinned repository, into `src`."""
    local = os.path.join(stage, "source.tar")
    try:
        mirror.export(p, sha, local, run=_run, ids=_ids)
    except mirror.MirrorError as e:
        raise RelError(str(e)) from None
    with tarfile.open(local, "r:") as t:
        members = t.getmembers()
        if sum(m.size for m in members if m.isreg()) > MAX_RELEASE:
            raise RelError(f"the commit unpacks to more than {MAX_RELEASE} bytes")
        os.mkdir(src, 0o755)
        t.extractall(src, filter="data")
    rootctl._normalise_tree(src)


def build(pid: str) -> int:
    p = _project(pid)
    with _staged() as stage:
        sha = load_request(p, stage)["sha"]
        releases = _releases(p)
        final = os.path.join(releases, sha)
        if os.path.isfile(os.path.join(final, "COMMIT")) and not os.path.islink(final):
            print("exists")
            return 0
        user = build_user(p.id)
        build_uid, build_gid = _ensure_build_user(user)
        scratch = os.path.join(BUILD_DIR, p.id)
        # Before anything is written: a build that fills the disk takes the running apps with it.
        # A refusal marks the commit bad like any failed build; it can be deployed by hand later.
        for where in (releases, BUILD_DIR):
            _need_space(where, MIN_FREE_BUILD, f"building {sha[:7]}",
                        f"the commit is marked bad and will not be retried; free some space, "
                        f"then run `ha-deploy run {p.id} deploy` to deploy it by hand")
        new = os.path.join(releases, f"{sha}.new")
        try:
            _rmtree(scratch)
            _rmtree(new)
            os.mkdir(scratch, 0o750)
            os.chown(scratch, 0, build_gid)
            os.chmod(scratch, 0o750)
            src, out, home = (os.path.join(scratch, d) for d in ("src", "out", "home"))
            _extract_source(p, sha, stage, src)

            # Check the manifest at this commit before anything from the repo runs.
            src_fd = _open_dir(src)
            try:
                try:
                    text, _ = _read_file(src_fd, mf.MANIFEST_PATH, mf.MAX_BYTES)
                except FileNotFoundError:
                    raise RelError(f"the commit has no {mf.MANIFEST_PATH}") from None
                m = _parse_checked(text, p, mf.MANIFEST_PATH)

                for d in (out, home):
                    os.mkdir(d, 0o700)
                    os.chown(d, build_uid, build_gid)
                env = {"PATH": BUILD_PATH, "HOME": home, "HADEPLOY_OUT": out, "HADEPLOY_SHA": sha}
                print(f"building {p.id} {sha[:7]} as {user}: {' '.join(m.build)}", flush=True)
                try:
                    r = run_as_build_user(user, build_uid, list(m.build), cwd=src, env=env, timeout=BUILD_TIMEOUT)
                except subprocess.TimeoutExpired:
                    raise RelError(f"build timed out after {BUILD_TIMEOUT} s") from None
                if r.returncode != 0:
                    raise RelError(f"build exited {r.returncode}")

                out_fd = _open_dir(out)
                try:
                    _Copy(out, build_uid, new).run(out_fd)
                finally:
                    os.close(out_fd)
                for rel in m.init_scripts.values():
                    _place_script(src_fd, rel, new, executable=False)
                for job in m.cron:
                    _place_script(src_fd, job.script, new, executable=True)
            finally:
                os.close(src_fd)

            rootctl._normalise_tree(new)
            os.mkdir(os.path.join(new, ".ha-deploy"), 0o755)
            with open(os.path.join(new, ".ha-deploy", "app.toml"), "xb") as f:
                f.write(text)
            with open(os.path.join(new, "COMMIT"), "x", encoding="utf-8") as f:
                f.write(f"{sha}\n{p.repo}\n")
            _rmtree(final)
            os.rename(new, final)
        finally:
            _rmtree(new)
            _rmtree(scratch)
    print(f"built {p.id} {sha[:7]} into {release_dir(p, sha)}")
    return 0


# ---------------------------------------------------------------- apply-system

def _check(argv: list[str], what: str, timeout: int) -> None:
    try:
        # From /, not from where the caller stood: apk takes a name ending in .apk as a local file.
        r = _run(argv, stdin=subprocess.DEVNULL, timeout=timeout, start_new_session=True, cwd="/")
    except subprocess.TimeoutExpired:
        raise RelError(f"{what} timed out after {timeout} s: {' '.join(argv)}") from None
    if r.returncode != 0:
        raise RelError(f"{what} failed: {' '.join(argv)} exited {r.returncode}")


def _apk_has(pkg: str) -> bool:
    try:
        r = _run([APK, "info", "-e", pkg], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                 stderr=subprocess.DEVNULL, timeout=APK_INFO_TIMEOUT, start_new_session=True, cwd="/")
    except subprocess.TimeoutExpired:
        raise RelError(f"apk info -e {pkg} timed out after {APK_INFO_TIMEOUT} s") from None
    return r.returncode == 0


def _install(path: str, data: bytes, mode: int) -> bool:
    """Make `path` hold `data` with `mode`, replacing it atomically. True when it changed."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    if st is not None and stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == mode:
        with open(path, "rb") as f:
            if f.read(len(data) + 1) == data:
                return False
    tmp = f"{path}.ha-deploy-new"
    _rmtree(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        os.fchmod(f.fileno(), mode)
    os.replace(tmp, path)
    return True


def _cron_owner(fname: str, projects: dict[str, reg.Project]) -> str | None:
    """The project a cron file belongs to: the longest id that, with a dash, prefixes the name.
    Ids may contain dashes, so "app-x-backup" is app-x's "backup", never app's "x-backup"."""
    owners = [pid for pid in projects if fname.startswith(pid + "-")]
    return max(owners, key=len) if owners else None


def _cron_file(p: reg.Project, m: mf.Manifest, script: str) -> bytes:
    # The repo's script never runs as root: crond runs this root-written wrapper, which drops to
    # the service user with an empty environment. Every value is quoted, and the script path is
    # the only manifest-controlled one.
    cmd = " ".join(shlex.quote(a) for a in (
        "env", "-i", f"PATH={BUILD_PATH}", SU_EXEC, m.service_user, f"{p.dest}/current/{script}"))
    return (f"#!/bin/sh\n{_cron_marker(p.id)} "
            f"Do not edit: every deploy rewrites it.\nexec {cmd}\n").encode()


def _cron_marker(pid: str) -> str:
    return f"# Generated by ha-deploy-root apply-system for {pid}."


def _generated_cron(path: str, pid: str) -> bool:
    """True when the file is one apply-system wrote for this project. A job someone installed by
    hand (an app's own installer, a root-run backup) shares the name prefix and is never ours to
    remove."""
    try:
        with open(path, "rb") as f:
            head = f.read(512)
    except OSError:
        return False
    return head.startswith(f"#!/bin/sh\n{_cron_marker(pid)} ".encode())


def _ensure_dir(path: str, uid: int, gid: int) -> bool:
    """Create a directory owned by the service user, mode 0750, only when missing.

    A directory above it may belong to the app, which can put a link there at any moment. So each
    step works in the directory it has open, and no link is followed on the way or at the end."""
    if os.path.lexists(path):
        return False
    *parents, name = [c for c in path.split("/") if c]
    fd = os.open("/", _O_DIR)
    try:
        for part in parents:
            try:
                os.mkdir(part, 0o755, dir_fd=fd)
            except FileExistsError:
                pass
            fd = _step_into(fd, part)
        os.mkdir(name, 0o750, dir_fd=fd)
        fd = _step_into(fd, name)
        os.fchown(fd, uid, gid)
        os.fchmod(fd, 0o750)
    except OSError as e:
        raise RelError(f"cannot create {path}: {e.strerror} (is a link in the way?)") from None
    finally:
        os.close(fd)
    return True


def _step_into(fd: int, name: str) -> int:
    """Open the directory `name` in `fd`, which must not be a link, and close `fd`."""
    nfd = os.open(name, _O_DIR, dir_fd=fd)
    os.close(fd)
    return nfd


def _save_init_scripts(p: reg.Project, init: dict[str, bytes]) -> None:
    """Before an adoption replaces the init scripts of the old install, keep them for a recovery by
    hand. Here, and not in release.py, because root copies them back: deploy must not hold them."""
    base = os.path.join(BACKUP_DIR, p.id)
    for service, data in init.items():
        try:
            with os.fdopen(os.open(os.path.join(INITD, service), _O_FILE), "rb") as f:
                old = f.read(MAX_SCRIPT)
        except OSError:                             # none, or a link: nothing of the old install's
            continue
        saved = os.path.join(base, "init.d", service)
        if old == data or os.path.lexists(saved):   # the first attempt holds the original
            continue
        for d in (base, os.path.dirname(saved)):
            os.makedirs(d, mode=0o700, exist_ok=True)
        with os.fdopen(os.open(saved, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600), "wb") as f:
            f.write(old)


def apply_system(pid: str) -> int:
    p = _project(pid)
    with _staged() as stage:
        sha = load_request(p, stage)["sha"]
    m = load_manifest(p, sha)
    rel = _host(release_dir(p, sha))
    projects = _load_projects()
    changed = set()

    # Read everything from the release, and check every cron name, before changing anything.
    rel_fd = _open_dir(rel)
    try:
        init = {s: _read_file(rel_fd, path, MAX_SCRIPT)[0] for s, path in m.init_scripts.items()}
        for job in m.cron:
            _read_file(rel_fd, job.script, MAX_SCRIPT)
    finally:
        os.close(rel_fd)
    wanted = {}
    for job in m.cron:
        fname = f"{p.id}-{job.name}"
        if (owner := _cron_owner(fname, projects)) != p.id:
            raise RelError(f"cron {job.name!r} would be installed as {fname}, which belongs to "
                           f"project {owner}; rename the job")
        wanted[os.path.join(PERIODIC, job.period, fname)] = _cron_file(p, m, job.script)

    user = m.service_user
    if not _group_exists(user):
        _check([ADDGROUP, "-S", user], "creating the group", USER_TIMEOUT)
        changed.add("user")
    if not _user_exists(user):
        _check([ADDUSER, "-S", "-D", "-H", "-s", "/sbin/nologin", "-G", user, user],
               "creating the user", USER_TIMEOUT)
        changed.add("user")

    missing = [pkg for pkg in m.apk_packages if not _apk_has(pkg)]
    if missing:
        _check([APK, "add", "--no-cache", *missing], "apk add", APK_TIMEOUT)
        changed.add("packages")

    if _current_sha(p) is None:
        _save_init_scripts(p, init)
    for service, data in init.items():
        if _install(os.path.join(INITD, service), data, 0o755):
            changed.add("init_script")

    for path, data in wanted.items():
        if _install(path, data, 0o755):
            changed.add("cron")
    for period in mf.CRON_PERIODS:
        pdir = os.path.join(PERIODIC, period)
        if not os.path.isdir(pdir):
            continue
        for name in sorted(os.listdir(pdir)):
            path = os.path.join(pdir, name)
            if (_cron_owner(name, projects) == p.id and path not in wanted
                    and not name.endswith(".ha-deploy-new") and not os.path.islink(path)
                    and os.path.isfile(path) and _generated_cron(path, p.id)):
                os.unlink(path)
                changed.add("cron")

    uid, gid = _ids(user)
    for d in (*m.data_dirs, f"/var/log/{os.path.basename(p.dest)}"):
        if _ensure_dir(_host(d), uid, gid):
            changed.add("dirs")

    print(json.dumps({"changed": sorted(changed)}))
    return 0


# ---------------------------------------------------------------- snapshot and restore

# Run as the service user: back up one database with the online backup API to a private
# temporary file, check that copy with PRAGMA quick_check (never the live database), then
# stream it to stdout, a pipe that root reads: another process of that user could take over
# any descriptor this one holds, so it never holds the file in the snapshot. A failed check exits 1
# with one line on stderr starting "quick_check failed: ".
_SQLITE_BACKUP = """\
import pathlib, shutil, sqlite3, sys, tempfile
src = sqlite3.connect(pathlib.Path(sys.argv[1]).as_uri() + "?mode=ro", uri=True, timeout=30)
with tempfile.TemporaryDirectory() as d:
    dst = sqlite3.connect(d + "/copy.db")
    try:
        src.backup(dst)
    except sqlite3.DatabaseError as e:
        sys.exit("backup failed: " + " ".join(str(e).split()))
    try:
        verdict = [row[0] for row in dst.execute("PRAGMA quick_check")]
    except sqlite3.DatabaseError as e:
        verdict = [str(e)]
    dst.close()
    src.close()
    if verdict != ["ok"]:
        sys.exit("quick_check failed: " + " ".join(" ".join(verdict).split()))
    with open(d + "/copy.db", "rb") as f:
        shutil.copyfileobj(f, sys.stdout.buffer)
"""


def _now() -> dt.datetime:
    return dt.datetime.now()


def _current_sha(p: reg.Project) -> str | None:
    """The release <dest>/current points at, or None when there is no current link yet."""
    link = os.path.join(_host(p.dest), "current")
    try:
        target = os.readlink(link)
    except FileNotFoundError:
        return None
    except OSError:
        raise RelError(f"{p.dest}/current exists but is not a link") from None
    mt = re.fullmatch(r"releases/([0-9a-f]{40})", target)
    if not mt:
        raise RelError(f"{p.dest}/current does not point at releases/<sha>")
    return mt.group(1)


def _under(path: str, base: str) -> bool:
    return path == base or path.startswith(base.rstrip("/") + "/")


def _is_sqlite(dir_fd: int, name: str) -> bool:
    try:
        fd = os.open(name, _O_FILE, dir_fd=dir_fd)
    except OSError:
        return False
    with os.fdopen(fd, "rb") as f:
        return stat.S_ISREG(os.fstat(f.fileno()).st_mode) and f.read(16) == SQLITE_MAGIC


def _sidecar(name: str, sqlite: set[str]) -> bool:
    return any(name.endswith(suf) and name[: -len(suf)] in sqlite for suf in SQLITE_SIDECARS)


def _keep_attrs(fd: int, st: os.stat_result, *, directory: bool = False) -> None:
    os.fchown(fd, st.st_uid, st.st_gid)
    mode = stat.S_IMODE(st.st_mode) & ~(stat.S_ISUID | (0 if directory else stat.S_ISGID))
    os.fchmod(fd, mode)
    if not directory:
        os.utime(fd, ns=(st.st_atime_ns, st.st_mtime_ns))


def _copy_fd(fin, fd_out: int) -> None:
    with os.fdopen(os.dup(fd_out), "wb") as fout:
        shutil.copyfileobj(fin, fout, 1024 * 1024)


class _Snap:
    """Copies the data of an app, which is hostile and goes on changing: `budget` is how many bytes
    the copy may take, so that a sparse or growing file cannot fill the disk."""

    def __init__(self, user: str, exclude: tuple[str, ...], budget: int):
        self.user, self.exclude, self.budget, self.skipped = user, exclude, budget, 0

    def _copy(self, fin, fout, logical: str) -> None:
        while chunk := fin.read(1024 * 1024):
            self.budget -= len(chunk)
            if self.budget < 0:
                raise RelError(f"not enough free space for the snapshot: it ran out at {logical}")
            fout.write(chunk)

    def dir(self, fd: int, host: str, logical: str, dst: str, depth: int) -> None:
        if depth > MAX_DEPTH:
            raise RelError(f"{logical} is deeper than {MAX_DEPTH} directories")
        with os.scandir(fd) as it:
            names = sorted(e.name for e in it)
        stats = {n: os.stat(n, dir_fd=fd, follow_symlinks=False) for n in names}
        sqlite = {n for n in names if stat.S_ISREG(stats[n].st_mode) and _is_sqlite(fd, n)}
        for name in names:
            st, lg = stats[name], f"{logical}/{name}"
            if any(_under(lg, e) for e in self.exclude) or _sidecar(name, sqlite):
                continue
            target = os.path.join(dst, name)
            if stat.S_ISDIR(st.st_mode):
                cfd = os.open(name, _O_DIR, dir_fd=fd)
                try:
                    os.mkdir(target, 0o700)
                    self.dir(cfd, os.path.join(host, name), lg, target, depth + 1)
                    tfd = os.open(target, _O_DIR)
                    try:
                        _keep_attrs(tfd, os.fstat(cfd), directory=True)
                    finally:
                        os.close(tfd)
                finally:
                    os.close(cfd)
            elif stat.S_ISREG(st.st_mode) and name in sqlite:
                self.sqlite(os.path.join(host, name), lg, target, st)
            elif stat.S_ISREG(st.st_mode):
                self.file(fd, name, lg, target)
            else:
                self.skipped += 1           # links, sockets, FIFOs, devices: never copied

    def file(self, fd: int, name: str, logical: str, target: str) -> None:
        try:
            ffd = os.open(name, _O_FILE, dir_fd=fd)
        except OSError:                     # swapped for a link since the listing
            self.skipped += 1
            return
        with os.fdopen(ffd, "rb") as fin:
            st = os.fstat(fin.fileno())
            if not stat.S_ISREG(st.st_mode):
                self.skipped += 1
                return
            wfd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            with os.fdopen(wfd, "wb") as fout:
                self._copy(fin, fout, logical)
                fout.flush()
                _keep_attrs(wfd, st)

    def _receive(self, rfd: int, out, logical: str, failed: list[Exception]) -> None:
        """Copy the pipe `rfd` to `out`. Closing it early stops the writer."""
        try:
            with os.fdopen(rfd, "rb", buffering=0) as fin:
                self._copy(fin, out, logical)
        except (OSError, ValueError, RelError) as e:
            failed.append(e)

    def sqlite(self, host: str, logical: str, target: str, st: os.stat_result) -> None:
        wfd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(wfd, "wb") as out:
            rfd, pipe = os.pipe()
            failed: list[Exception] = []
            reader = threading.Thread(target=self._receive, args=(rfd, out, logical, failed), daemon=True)
            reader.start()
            try:
                r = _run([SU_EXEC, self.user, PYTHON, "-I", "-c", _SQLITE_BACKUP, host],
                         stdin=subprocess.DEVNULL, stdout=pipe, stderr=subprocess.PIPE, cwd="/",
                         env={"PATH": BUILD_PATH, "HOME": "/"}, timeout=SQLITE_TIMEOUT,
                         start_new_session=True)
            except subprocess.TimeoutExpired:
                raise RelError(f"SQLite backup of {logical} timed out") from None
            finally:
                os.close(pipe)
            reader.join(PIPE_GRACE)
            if reader.is_alive():
                raise RelError(f"SQLite backup of {logical} exited, but something still holds its output")
            if failed:
                raise failed[0]
            if r.returncode != 0:
                lines = (r.stderr or b"").decode("utf-8", "replace").strip().splitlines()
                why = f": {lines[-1][:300]}" if lines else ""
                raise RelError(f"SQLite backup of {logical} as {self.user} exited {r.returncode}{why}")
            out.flush()
            _keep_attrs(out.fileno(), st)
        with open(target, "rb") as f:
            if f.read(16) != SQLITE_MAGIC:
                raise RelError(f"SQLite backup of {logical} did not produce a database")


def _prune_snapshots(base: str, keep: str | None) -> None:
    for old in rootctl.expired([n for n in os.listdir(base) if SNAP_RE.match(n)], _now()):
        if old != keep:
            _rmtree(os.path.join(base, old))
    for n in os.listdir(base):
        if n.endswith(".partial"):
            _rmtree(os.path.join(base, n))


def snapshot(pid: str) -> int:
    p = _project(pid)
    with _staged() as stage:
        req = load_request(p, stage)
    running = _current_sha(p) or req["sha"]      # adoption: nothing is current yet
    m = load_manifest(p, running)
    name = f"{_now():%Y%m%d-%H%M%S}-{running[:7]}"
    base = os.path.join(BACKUP_DIR, p.id)
    newest = sorted(n for n in os.listdir(base) if SNAP_RE.match(n)) if os.path.isdir(base) else []
    need = (_tree_size(os.path.join(base, newest[-1])) + SNAPSHOT_MARGIN) if newest else MIN_FREE_SNAPSHOT
    _need_space(base, need, f"a snapshot of {p.id}",
                f"the commit is marked bad and will not be retried; free some space, "
                f"then run `ha-deploy run {p.id} deploy` to deploy it by hand")
    os.makedirs(base, mode=0o700, exist_ok=True)
    os.chmod(base, 0o700)
    final, partial = os.path.join(base, name), os.path.join(base, f"{name}.partial")
    if os.path.lexists(final):
        raise RelError(f"snapshot {name} already exists; try again in a second")
    _rmtree(partial)
    os.mkdir(partial, 0o700)
    walker = _Snap(m.service_user, m.snapshot_exclude, _free_bytes(base) - SNAPSHOT_RESERVE)
    try:
        for n, d in enumerate(m.data_dirs):
            dst = os.path.join(partial, str(n))
            os.mkdir(dst, 0o700)
            try:
                fd = _open_dir(_host(d))
            except FileNotFoundError:
                continue                    # nothing there yet: an empty snapshot of it
            try:
                walker.dir(fd, _host(d), d, dst, 0)
            finally:
                os.close(fd)
        os.rename(partial, final)
    finally:
        _rmtree(partial)
    _prune_snapshots(base, req.get("snapshot"))    # the one a rollback is about to restore
    if walker.skipped:
        print(f"skipped {walker.skipped} entries that are not regular files or directories",
              file=sys.stderr)
    print(name)
    return 0


class _Restore:
    def __init__(self, exclude: tuple[str, ...]):
        self.exclude = exclude

    def _excluded(self, logical: str) -> bool:
        return any(_under(logical, e) for e in self.exclude)

    def _holds_excluded(self, logical: str) -> bool:
        return any(e.startswith(logical + "/") for e in self.exclude)

    @staticmethod
    def _remove(fd: int, name: str, st: os.stat_result) -> None:
        if stat.S_ISDIR(st.st_mode):
            _remove_dir(name, dir_fd=fd)
        else:
            os.unlink(name, dir_fd=fd)

    def dir(self, snap_fd: int | None, data_fd: int, logical: str, depth: int) -> None:
        if depth > MAX_DEPTH:
            raise RelError(f"{logical} is deeper than {MAX_DEPTH} directories")
        snap = {}
        if snap_fd is not None:
            with os.scandir(snap_fd) as it:
                snap = {e.name: os.stat(e.name, dir_fd=snap_fd, follow_symlinks=False) for e in it}
        with os.scandir(data_fd) as it:
            cur = {e.name: os.stat(e.name, dir_fd=data_fd, follow_symlinks=False) for e in it}

        for name, st in sorted(cur.items()):
            lg = f"{logical}/{name}"
            if self._excluded(lg):
                continue
            want = snap.get(name)
            if want is not None and stat.S_ISDIR(want.st_mode) == stat.S_ISDIR(st.st_mode):
                continue                    # same kind: handled below
            if want is None and stat.S_ISDIR(st.st_mode) and self._holds_excluded(lg):
                cfd = os.open(name, _O_DIR, dir_fd=data_fd)
                try:
                    self.dir(None, cfd, lg, depth + 1)
                finally:
                    os.close(cfd)
                continue
            if want is None or stat.S_ISDIR(st.st_mode) or stat.S_ISDIR(want.st_mode):
                self._remove(data_fd, name, st)
            # else: a non-directory the snapshot replaces with a file; the rename below does it
            # (rename replaces a link itself, never what it points to)

        for name, want in sorted(snap.items()):
            lg = f"{logical}/{name}"
            if self._excluded(lg):
                continue
            if stat.S_ISDIR(want.st_mode):
                try:
                    os.mkdir(name, 0o700, dir_fd=data_fd)
                except FileExistsError:
                    pass
                cfd = os.open(name, _O_DIR, dir_fd=data_fd)
                sfd = os.open(name, _O_DIR, dir_fd=snap_fd)
                try:
                    self.dir(sfd, cfd, lg, depth + 1)
                    _keep_attrs(cfd, want, directory=True)
                finally:
                    os.close(sfd)
                    os.close(cfd)
            elif stat.S_ISREG(want.st_mode):
                tmp = f".ha-deploy-restore-{secrets.token_hex(8)}"
                wfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                              0o600, dir_fd=data_fd)
                try:
                    with os.fdopen(os.open(name, _O_FILE, dir_fd=snap_fd), "rb") as fin:
                        _copy_fd(fin, wfd)
                    _keep_attrs(wfd, want)
                finally:
                    os.close(wfd)
                os.rename(tmp, name, src_dir_fd=data_fd, dst_dir_fd=data_fd)


def restore(pid: str) -> int:
    p = _project(pid)
    with _staged() as stage:
        req = load_request(p, stage)
    name = req.get("snapshot")
    if not name:
        raise RelError("request.json names no snapshot to restore")
    m = load_manifest(p, req["sha"])
    snapdir = os.path.join(BACKUP_DIR, p.id, name)
    try:
        st = os.lstat(snapdir)
    except FileNotFoundError:
        raise RelError(f"there is no snapshot {name} for {p.id}") from None
    if not stat.S_ISDIR(st.st_mode):
        raise RelError(f"snapshot {name} is not a directory")

    fds: list[tuple[int, int, str]] = []
    try:
        for n, d in enumerate(m.data_dirs):
            try:
                sfd = _open_dir(os.path.join(snapdir, str(n)))
            except FileNotFoundError:
                raise RelError(f"snapshot {name} has no copy of {d}") from None
            fds.append((sfd, -1, d))
            try:
                dfd = _open_dir(_host(d))
            except FileNotFoundError:
                raise RelError(f"data directory {d} is missing; run apply-system first") from None
            fds[-1] = (sfd, dfd, d)

        for s in p.services:
            if os.path.lexists(os.path.join(INITD, s)):
                _check([RC_SERVICE, s, "stop"], f"stopping {s}", STOP_TIMEOUT)
        walker = _Restore(m.snapshot_exclude)
        for sfd, dfd, d in fds:
            walker.dir(sfd, dfd, d, 0)
    finally:
        for sfd, dfd, _ in fds:
            os.close(sfd)
            if dfd >= 0:
                os.close(dfd)
    print(f"restored {p.id} from snapshot {name}; its services are stopped")
    return 0


# ---------------------------------------------------------------- activate and migrate

def activate(pid: str) -> int:
    p = _project(pid)
    with _staged() as stage:
        sha = load_request(p, stage)["sha"]
    releases = _releases(p)
    target = os.path.join(releases, sha)
    if (not os.path.isdir(target) or os.path.islink(target)
            or not os.path.isfile(os.path.join(target, "COMMIT"))):
        raise RelError(f"release {sha[:7]} of {p.id} is not built")
    previous = _current_sha(p)
    dest = _host(p.dest)
    tmp = os.path.join(dest, f".current.{secrets.token_hex(8)}")
    os.symlink(f"releases/{sha}", tmp)
    try:
        os.replace(tmp, os.path.join(dest, "current"))      # atomic: a rename over the old link
    except OSError:
        os.unlink(tmp)
        raise
    if previous != sha:
        for name in sorted(os.listdir(releases)):
            if SHA_RE.match(name) and name not in (sha, previous):
                _rmtree(os.path.join(releases, name))
    print(f"activated {p.id} {sha[:7]} (previous {previous[:7] if previous else 'none'})")
    return 0


def migrate(pid: str) -> int:
    p = _project(pid)
    with _staged() as stage:
        sha = load_request(p, stage)["sha"]
    m = load_manifest(p, sha)
    if not m.migrate:
        print("no migrate")
        return 0
    env = {"PATH": BUILD_PATH, "HOME": "/", "HADEPLOY_SHA": sha}
    print(f"migrating {p.id} {sha[:7]} as {m.service_user}: {' '.join(m.migrate)}", flush=True)
    try:
        r = _run([SU_EXEC, m.service_user, *m.migrate], cwd=_host(release_dir(p, sha)), env=env,
                 stdin=subprocess.DEVNULL, timeout=MIGRATE_TIMEOUT, start_new_session=True)
    except subprocess.TimeoutExpired:
        raise RelError(f"migrate timed out after {MIGRATE_TIMEOUT} s") from None
    if r.returncode != 0:
        raise RelError(f"migrate exited {r.returncode}")
    return 0
