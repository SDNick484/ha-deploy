"""Root verb `build <id>` for a recipe-mode project: run what the repository brings as a user of its own.

`npm ci` runs the install scripts of every dependency, `pip wheel` runs the project's build backend, and
`test=` runs the repository itself. `deploy` holds the broker password, the GitHub token, the deploy keys,
and doas rules for every project, so none of that may run as `deploy`. It runs as the project's build user
(deploy-build-<id>, as in release mode), in a scratch directory, with an environment that holds nothing.

`deploy` writes the commit to artifacts/<id>/source.tar and gets the result back beside it as built.tar:
the node_modules directory, or the wheel. A test alone gives nothing back. Both directions are data to
root: it opens the files without following a link and limits their size, and the build user unpacks the
one and packs the other. What `promote` installs is still checked there.
"""
from __future__ import annotations

import os
import resource
import shutil
import stat
import subprocess
import time

from . import DEPLOY_USER, registry, rootctl, rootrel
from .rootrel import RelError

STEP_TIMEOUT = 900                  # seconds for one command
TOTAL_TIMEOUT = 1800                # and for all of them; jobs.RECIPE_BUILD_TIMEOUT is longer
MAX_OUTPUT = rootctl.MAX_ARTIFACT   # bytes of built.tar

UNPACK = """\
import sys, tarfile
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as t:
    t.extractall(sys.argv[1], filter="data")
"""
PACK = """\
import os, sys, tarfile
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as t:
    for name in sys.argv[2:] or sorted(os.listdir(sys.argv[1])):
        t.add(os.path.join(sys.argv[1], name), arcname=name)
"""


def commands(p: registry.Project, src: str, out: str) -> list[list[str]]:
    """What runs in the unpacked commit, in order."""
    test = [list(p.test)] if p.test else []
    if p.recipe == "node":
        return [["npm", "ci", "--omit=dev", "--no-audit", "--no-fund"], *test]
    if p.recipe == "wheel":
        return [*test, ["python3", "-m", "pip", "wheel", "--no-deps", "--no-cache-dir", "-w", out, src]]
    return test


def _limit_output() -> None:
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_OUTPUT, MAX_OUTPUT))


def build(pid: str) -> int:
    p = rootrel._load_projects().get(pid)
    if p is None or p.mode != "recipe" or not p.runs_code:
        raise RelError(f"project {pid!r} has nothing to run in a build")
    user = rootrel.build_user(p.id)
    uid, gid = rootrel._ensure_build_user(user)
    scratch = os.path.join(rootrel.BUILD_DIR, p.id)
    src, out, home = (os.path.join(scratch, d) for d in ("src", "out", "home"))
    env = {"PATH": rootrel.BUILD_PATH, "HOME": home, "LANG": "C.UTF-8", "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
    deadline = time.monotonic() + TOTAL_TIMEOUT

    def run(argv: list[str], what: str | None = None, **kw) -> None:
        what = what or os.path.basename(argv[0])
        limit = max(0.01, min(STEP_TIMEOUT, deadline - time.monotonic()))
        try:
            rc = rootrel.run_as_build_user(user, uid, argv, env=env, timeout=limit, **kw).returncode
        except subprocess.TimeoutExpired:
            raise RelError(f"{what} timed out after {limit:.0f} s") from None
        if rc != 0:
            raise RelError(f"{what} exited {rc}")

    art_fd = rootrel._open_dir(os.path.join(rootrel.STATE_DIR, "artifacts", p.id))
    try:
        with rootrel._staged() as stage:
            source, built = os.path.join(stage, "source.tar"), os.path.join(stage, "built.tar")
            rootctl._copy_untrusted("source.tar", source, dir_fd=art_fd)
            try:
                rootrel._rmtree(scratch)
                os.mkdir(scratch, 0o750)
                os.chown(scratch, 0, gid)
                os.chmod(scratch, 0o750)
                for d in (src, out, home):
                    os.mkdir(d, 0o700)
                    os.chown(d, uid, gid)
                with open(source, "rb") as f:
                    run([rootrel.PYTHON, "-I", "-c", UNPACK, src], "unpacking the source", cwd="/", stdin=f)
                for argv in commands(p, src, out):
                    print(f"running as {user}: {' '.join(argv)}", flush=True)
                    run(argv, cwd=src)
                what = _result(p, src, out)
                if what:
                    with open(built, "xb") as f:
                        run([rootrel.PYTHON, "-I", "-c", PACK, *what], "collecting the output", cwd="/",
                            stdout=f, preexec_fn=_limit_output)
            finally:
                rootrel._rmtree(scratch)
            if what:
                _hand_over(built, art_fd)
    finally:
        os.close(art_fd)
    print(f"built {p.id}")
    return 0


def _result(p: registry.Project, src: str, out: str) -> list[str]:
    """The arguments of PACK, a directory and the names in it to take (none: all); [] for nothing."""
    if p.recipe == "wheel":
        return [out]
    if p.recipe == "node" and "node_modules" not in p.files:        # else the commit itself has it
        try:
            is_dir = stat.S_ISDIR(os.lstat(os.path.join(src, "node_modules")).st_mode)
        except FileNotFoundError:
            is_dir = False
        if not is_dir:
            raise RelError("npm ci produced no node_modules")
        return [src, "node_modules"]
    return []


def _hand_over(built: str, art_fd: int) -> None:
    """Put `built` in deploy's artifact directory as a new file of deploy's."""
    uid, gid = rootrel._ids(DEPLOY_USER)
    try:
        os.unlink("built.tar", dir_fd=art_fd)
    except FileNotFoundError:
        pass
    fd = os.open("built.tar", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                 dir_fd=art_fd)
    with open(built, "rb") as fin, os.fdopen(fd, "wb") as fout:
        shutil.copyfileobj(fin, fout, 1024 * 1024)
        os.fchown(fout.fileno(), uid, gid)
