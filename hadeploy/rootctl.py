"""Root-side helper, reached only through doas (bin/ha-deploy-root).

Commands:
    promote <id>   back up the project's SQLite DBs, then install the artifact
                   the deploy user built into /opt/<dest> (recipe mode)
    build <id>     run npm, pip, and test= of a recipe-mode project as its build user
                   (hadeploy/recipebuild.py)
    build <id>, apply-system <id>, snapshot <id>, restore <id>, activate <id>, migrate <id>
                   the release-mode verbs, in hadeploy/rootrel.py (release mode)
    compose-inspect <id>
                   print what a compose project runs, as JSON; reads only (hadeploy/rootcompose.py)
    compose-upgrade <id>, compose-rollback <id>, compose-confirm <id>
                   pull a compose project's images and recreate what changed, put the previous
                   images back, and close an upgrade that is healthy (hadeploy/rootcompose.py)
    sync-doas      regenerate /etc/doas.d/ha-deploy.conf from the registry
                   (run by hand / by install.sh; deploy is NOT allowed to call it)

Trust model: everything under /var/lib/ha-deploy is writable by `deploy`, so
the artifact is treated as hostile input. Files are opened with O_NOFOLLOW,
copied into a root-only staging dir before use, tar members are extracted
with the stdlib 'data' filter (no absolute paths, no .., no links out, no
devices, no setuid), and top-level names must match the registry's files=.
A wheel is unpacked by hadeploy/wheel.py: the venv's own pip and interpreter never run as root.
No code from an app repository is ever executed as root.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

from . import BACKUP_DIR, DEPLOY_USER, DOAS_RULES, RC_SERVICE, ROOT_HELPER, ROOT_TMP, STATE_DIR
from . import dbcopy
from . import registry as reg
from . import wheel

SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
RELEASE_VERBS = ("build", "apply-system", "snapshot", "restore", "activate", "migrate")
COMPOSE_VERBS = ("compose-inspect", "compose-upgrade", "compose-rollback", "compose-confirm")
KEEP_BACKUPS = 5
KEEP_DAYS = 7
MAX_ARTIFACT = 1024 * 1024 * 1024  # 1 GiB


class PromoteError(Exception):
    pass


def _copy_untrusted(src: str, dst: str, limit: int = MAX_ARTIFACT, dir_fd: int | None = None) -> None:
    """Copy a deploy-owned regular file of at most `limit` bytes without following symlinks."""
    fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PromoteError(f"{src} is not a regular file")
        if st.st_size > limit:
            raise PromoteError(f"{src} is too large ({st.st_size} bytes)")
        with os.fdopen(os.dup(fd), "rb") as fin, open(dst, "wb") as fout:
            left = limit                    # deploy can add to the file after the check above
            while chunk := fin.read(min(left + 1, 1024 * 1024)):
                left -= len(chunk)
                if left < 0:
                    raise PromoteError(f"{src} is too large (it grew past {limit} bytes)")
                fout.write(chunk)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _closing(fd: int):
    try:
        yield
    finally:
        os.close(fd)


def _read_manifest(p: reg.Project, stage: str, art_fd: int) -> dict:
    local = os.path.join(stage, "manifest.json")
    _copy_untrusted("manifest.json", local, limit=64 * 1024, dir_fd=art_fd)
    with open(local, encoding="utf-8") as f:
        m = json.load(f)
    if (not isinstance(m, dict) or m.get("id") != p.id or m.get("recipe") != p.recipe
            or not SHA_RE.match(str(m.get("sha")))):
        raise PromoteError(f"manifest does not match project {p.id}")       # never what it says
    return m


def expired(names: list[str], now: dt.datetime) -> list[str]:
    """Which of these backups or snapshots, named by time, to delete: all but the newest KEEP_BACKUPS
    and the first of each of the last KEEP_DAYS days. Whoever can repeat a deploy can push the older
    ones out of the first group, but not the one from before they started."""
    names = sorted(names)
    keep = set(names[-KEEP_BACKUPS:])
    for back in range(KEEP_DAYS):
        day = f"{now - dt.timedelta(days=back):%Y%m%d}-"
        keep.update([n for n in names if n.startswith(day)][:1])
    return [n for n in names if n not in keep]


def backup_dbs(p: reg.Project, sha: str) -> str | None:
    """Copy every database in db_dir, which the app owns, to a new directory under BACKUP_DIR."""
    if not p.db_dir:
        return None
    try:
        dfd = dbcopy.open_dir(p.db_dir)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except dbcopy.DbError as e:
        raise PromoteError(str(e)) from None
    try:
        dbs = dbcopy.databases(dfd)
        if not dbs:
            return None
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        out = os.path.join(BACKUP_DIR, p.id, f"{stamp}-{sha[:7]}")
        os.makedirs(out, mode=0o700)
        try:
            for db in dbs:
                dbcopy.copy(dfd, db, out)
        except BaseException as e:
            shutil.rmtree(out, ignore_errors=True)
            if isinstance(e, dbcopy.DbError):
                raise PromoteError(str(e)) from None
            raise
    finally:
        os.close(dfd)
    for old in expired(os.listdir(os.path.join(BACKUP_DIR, p.id)), dt.datetime.now()):
        shutil.rmtree(os.path.join(BACKUP_DIR, p.id, old), ignore_errors=True)
    print(f"backed up {len(dbs)} database(s) to {out}")
    return out


def _normalise_tree(root: str) -> None:
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                os.lchown(path, 0, 0)
                continue
            st = os.lstat(path)
            mode = stat.S_IMODE(st.st_mode) & 0o755   # drop group/other write, setuid
            if stat.S_ISDIR(st.st_mode):
                mode |= 0o755
            else:
                mode |= 0o644
            os.chown(path, 0, 0)
            os.chmod(path, mode)
    os.chown(root, 0, 0)
    os.chmod(root, 0o755)


def promote_tree(p: reg.Project, tar_path: str, stage: str) -> None:
    allowed = set(p.files) | ({"node_modules"} if p.recipe == "node" else set())
    tree = os.path.join(stage, "tree")
    os.makedirs(tree)
    with tarfile.open(tar_path, "r:") as t:
        tops = set()
        for m in t.getmembers():
            top = m.name.lstrip("./").split("/", 1)[0]
            if not top:
                continue
            if top not in allowed:
                raise PromoteError(f"artifact has unexpected top-level entry {top!r}")
            tops.add(top)
        t.extractall(tree, filter="data")
    missing = set(p.files) - tops
    if missing:
        raise PromoteError(f"artifact is missing {sorted(missing)}")
    _normalise_tree(tree)

    os.makedirs(p.dest, mode=0o755, exist_ok=True)
    # Overlay: replace only the registered top-level entries; everything else
    # in /opt/<dest> (a venv, a run.sh from the installer) is left alone.
    swapped = []
    try:
        for name in sorted(tops):
            new, cur, old = os.path.join(tree, name), os.path.join(p.dest, name), \
                os.path.join(p.dest, f".ha-deploy-old-{name}")
            if os.path.lexists(old):
                _rm(old)
            if os.path.lexists(cur):
                os.rename(cur, old)
            os.rename(new, cur)
            swapped.append((cur, old))
    except OSError:
        for cur, old in reversed(swapped):   # put the previous code back
            _rm(cur)
            if os.path.lexists(old):
                os.rename(old, cur)
        raise
    for _, old in swapped:
        if os.path.lexists(old):
            _rm(old)


def promote_wheel(p: reg.Project, wheel_path: str) -> None:
    pip = os.path.join(p.venv or "", "bin", "pip")
    if not os.path.isfile(pip):
        raise PromoteError(f"{pip} not found; run the repo's installer once first")
    # Never run that pip, or anything else in the venv: see hadeploy/wheel.py.
    try:
        wheel.install(p.venv, wheel_path)
    except wheel.WheelError as e:
        raise PromoteError(str(e)) from None


def _rm(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def promote(pid: str) -> int:
    projects = reg.load()
    if pid not in projects:
        raise PromoteError(f"unknown project {pid!r}")
    p = projects[pid]
    if p.mode != "recipe":
        raise PromoteError(f"project {pid} is in {p.mode} mode; promote is for recipe mode only")
    os.makedirs(ROOT_TMP, mode=0o700, exist_ok=True)
    os.chmod(ROOT_TMP, 0o700)
    art = os.path.join(STATE_DIR, "artifacts", p.id)
    try:
        art_fd = dbcopy.open_dir(art)       # deploy's: a link in it, or in place of it, is refused
    except (OSError, dbcopy.DbError) as e:
        raise PromoteError(f"cannot open {art}: {e}") from None
    with _closing(art_fd), tempfile.TemporaryDirectory(dir=ROOT_TMP) as stage:
        m = _read_manifest(p, stage, art_fd)
        backup_dbs(p, m["sha"])
        if p.recipe in ("copy", "node"):
            local = os.path.join(stage, "artifact.tar")
            _copy_untrusted("artifact.tar", local, dir_fd=art_fd)
            promote_tree(p, local, stage)
        else:
            wheels = [f for f in os.listdir(art_fd) if f.endswith(".whl")]
            if len(wheels) != 1:
                raise PromoteError(f"expected one wheel in {art}, found {len(wheels)}")
            local = os.path.join(stage, wheels[0])
            _copy_untrusted(wheels[0], local, dir_fd=art_fd)
            promote_wheel(p, local)
        with open(os.path.join(p.dest, ".ha-deploy.json"), "w", encoding="utf-8") as f:
            json.dump({"sha": m["sha"], "promoted": dt.datetime.now(dt.timezone.utc).isoformat()}, f)
    print(f"promoted {p.id} {m['sha'][:7]} into {p.dest}")
    return 0


def _verbs(p: reg.Project) -> tuple[str, ...]:
    if p.mode == "compose":
        return COMPOSE_VERBS
    if p.mode == "release":
        return RELEASE_VERBS
    return ("build", "promote") if p.runs_code else ("promote",)


def doas_rules(projects: dict[str, reg.Project]) -> str:
    lines = ["# Generated by `ha-deploy-root sync-doas` from /etc/ha-deploy/projects.conf.",
             "# Do not edit: re-run sync-doas after changing the registry.", ""]
    services = set()
    for p in sorted(projects.values(), key=lambda x: x.id):
        for verb in _verbs(p):
            lines.append(f"permit nopass {DEPLOY_USER} as root cmd {ROOT_HELPER} args {verb} {p.id}")
        services.update(p.services)
    for s in sorted(services):
        lines.append(f"permit nopass {DEPLOY_USER} as root cmd {RC_SERVICE} args {s} restart")
        lines.append(f"permit nopass {DEPLOY_USER} as root cmd {RC_SERVICE} args {s} status")
    return "\n".join(lines) + "\n"


def sync_doas() -> int:
    projects = reg.load()
    for p in projects.values():
        if p.refused:                       # its rule is written all the same: the verb refuses by itself
            print(f"WARNING {p.id}: {p.refused}", file=sys.stderr)
    text = doas_rules(projects)
    tmp = DOAS_RULES + ".new"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o400)
    r = subprocess.run(["doas", "-C", tmp], capture_output=True, text=True)
    if r.returncode != 0:
        os.unlink(tmp)
        print(f"doas rejected the generated rules: {r.stderr.strip()}", file=sys.stderr)
        return 1
    os.replace(tmp, DOAS_RULES)
    print(f"wrote {DOAS_RULES} ({text.count('permit')} rules)")
    return 0


def main(argv: list[str]) -> int:
    if os.geteuid() != 0:
        print("ha-deploy-root must run as root (via doas)", file=sys.stderr)
        return 2
    os.umask(0o022)
    from . import manifest, recipebuild, rootcompose, rootrel     # here, not at the top: they import this module
    try:
        if len(argv) == 2 and argv[0] == "promote" and reg.ID_RE.match(argv[1]):
            return promote(argv[1])
        if len(argv) == 2 and argv[0] in RELEASE_VERBS and reg.ID_RE.match(argv[1]):
            if argv[0] == "build" and (p := rootrel._load_projects().get(argv[1])) and p.mode == "recipe":
                return recipebuild.build(argv[1])
            return getattr(rootrel, argv[0].replace("-", "_"))(argv[1])
        if len(argv) == 2 and argv[0] in COMPOSE_VERBS and reg.ID_RE.match(argv[1]):
            return getattr(rootcompose, argv[0].removeprefix("compose-"))(argv[1])
        if argv == ["sync-doas"]:
            if os.environ.get("DOAS_USER"):
                print("sync-doas may only be run by root directly", file=sys.stderr)
                return 2
            return sync_doas()
    except (PromoteError, rootrel.RelError, manifest.ManifestError, reg.RegistryError, OSError,
            tarfile.TarError) as e:
        print(f"ha-deploy-root: {e}", file=sys.stderr)
        return 1
    print(f"usage: ha-deploy-root promote <id> | {{{'|'.join(RELEASE_VERBS + COMPOSE_VERBS)}}} <id> | sync-doas",
          file=sys.stderr)
    return 2
