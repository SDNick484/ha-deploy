"""Root's own copy of a release-mode project's repository, for the `build` verb.

What a release is made of must not come from `deploy`: its init scripts run as root, and its manifest
names packages to install. `deploy` only names a commit. Root gets that commit itself, from the
repository and the branch that the root-owned registry pins, and refuses one that is not on that
branch. So a release holds what someone with write access to the repository merged, and nothing else.

Root does not run git. FETCH_USER does, which runs nothing else and owns FETCH_DIR/<id>.git; neither
`deploy` nor a repo's build (BUILD_USER) can write there. The pinned repository is asked over https,
or over ssh when the registry names an ssh_key. `deploy` owns that key file, which is harmless: a key
decides whether GitHub answers, not what the repository holds. The host keys come from this file,
not from the known_hosts `deploy` keeps.

git reads the system configuration (/etc/gitconfig, root's), so a proxy can be set there.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time

from . import FETCH_DIR, FETCH_USER, SU_EXEC, rootctl

GIT = "/usr/bin/git"
GIT_PATH = "/usr/local/bin:/usr/bin:/bin"
REF = "refs/deploy/head"           # the pinned branch, under one name whatever it is called
ATTEMPTS = 3
RETRY_PAUSE = 5                    # seconds; also covers a GitHub replica that is a moment behind
FETCH_TIMEOUT = 300
GIT_TIMEOUT = 120
MAX_KEY = 64 * 1024
# https://api.github.com/meta, "ssh_keys". When GitHub changes one, change it here.
GITHUB_HOST_KEYS = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl",
    "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBEmKSENjQEezOmxkZMy7opKgwFB9nkt5YRrYMjNu"
    "G5N87uRgg6CLrbo5wAdT/y6v0mKV0U2w0WZ2YB/++Tpockg=",
    "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQCj7ndNxQowgcQnjshcLrqPEiiphnt+VTTvDP6mHBL9j1aNUkY4Ue1gvwnGLVlOhGeYrnZaMgRK6"
    "+PKCUXaDbC7qtbW8gIkhL7aGCsOr/C56SJMy/BCZfxd1nWzAOxSDPgVsmerOBYfNqltV9/hWCqBywINIR+5dIg6JTJ72pcEpEjcYgXkE2YEFXV1JH"
    "nsKgbLWNlhScqb2UmyRkQyytRLtL+38TGxkxCflmO+5Z8CSSNY7GidjMIZ7Q4zMjA2n1nGrlTDkzwDCsw+wqFPGQA179cnfGWOWRVruj16z6Xyvxv"
    "jJwbz0wQZ75XK5tKSb7FNyeIEs4TT4jk+S4dhPeAUC5y+bDYirYgM4GC7uEnztnZyaVWQ7B381AK4Qdrwt51ZqExKbQpTUNn+EjqoTwvqNj4kqx5Q"
    "UCI0ThS/YkOxJCXmPUWZbhjpCg56i+2aB6CmK2JGhn57K5mj0MNdBXA4/WnwH6XoPWJzK5Nyu2zB3nAZp+S5hpQs+p1vN1/wsjk=",
)


class MirrorError(Exception):
    pass


def known_hosts() -> str:
    return "".join(f"github.com {key}\n" for key in GITHUB_HOST_KEYS)


def export(p, sha: str, tar: str, *, run, ids) -> None:
    """Write the tree of commit `sha` of project `p` to the new file `tar`, as `git archive` does.

    `run` is rootrel._run and `ids` is rootrel._ids. `sha` is hostile, but 40 hex characters."""
    try:
        uid, gid = ids(FETCH_USER)
    except KeyError:
        raise MirrorError(f"there is no user {FETCH_USER}: run ha-deploy's install.sh again") from None
    repo, auth = os.path.join(FETCH_DIR, f"{p.id}.git"), os.path.join(FETCH_DIR, f"{p.id}.auth")
    env = {"PATH": GIT_PATH, "HOME": repo, "LANG": "C.UTF-8", "GIT_TERMINAL_PROMPT": "0",
           "GIT_CONFIG_GLOBAL": "/dev/null"}

    def git(*args: str, timeout: int = GIT_TIMEOUT, **kw) -> int:
        argv = [SU_EXEC, FETCH_USER, GIT, *args]
        try:
            return run(argv, cwd="/", env=env, stdin=subprocess.DEVNULL, timeout=timeout,
                       start_new_session=True, **kw).returncode
        except subprocess.TimeoutExpired:
            raise MirrorError(f"git {args[0] if args[0] != '-C' else args[2]} timed out after {timeout} s") from None

    if not os.path.lexists(repo):               # FETCH_DIR is root's, so nobody else can have made it
        os.mkdir(repo, 0o700)
        os.chown(repo, uid, gid)
    if git("init", "-q", "--bare", "-b", "main", repo) != 0:        # also finishes one that was cut short
        raise MirrorError(f"git init failed in {repo}")

    url = f"https://github.com/{p.repo}.git"
    shutil.rmtree(auth, ignore_errors=True)     # left by a run that was killed
    try:
        if p.ssh_key:
            url = f"ssh://git@github.com/{p.repo}.git"
            _write_auth(p.ssh_key, auth, uid, gid)
            env["GIT_SSH_COMMAND"] = (f"ssh -F /dev/null -i {auth}/key -o IdentitiesOnly=yes -o BatchMode=yes "
                                      f"-o StrictHostKeyChecking=yes -o UserKnownHostsFile={auth}/known_hosts "
                                      "-o GlobalKnownHostsFile=/dev/null")
        why = ""
        for attempt in range(ATTEMPTS):
            if attempt:
                time.sleep(RETRY_PAUSE)
            if git("-C", repo, "fetch", "-q", "--no-tags", "--no-write-fetch-head", url,
                   f"+refs/heads/{p.branch}:{REF}", timeout=FETCH_TIMEOUT) != 0:
                why = (f"cannot fetch {p.branch} of {p.repo} from GitHub"
                       + ("" if p.ssh_key else " (a private repository needs ssh_key= in the registry)"))
            elif git("-C", repo, "merge-base", "--is-ancestor", sha, REF, stderr=subprocess.DEVNULL) != 0:
                why = f"commit {sha[:7]} is not on {p.branch} of {p.repo}"
            else:
                break
        else:
            raise MirrorError(why)
    finally:
        shutil.rmtree(auth, ignore_errors=True)

    with open(tar, "xb") as f:
        if git("-C", repo, "archive", "--format=tar", sha, timeout=FETCH_TIMEOUT, stdout=f) != 0:
            raise MirrorError(f"git archive of {sha[:7]} failed")


def _write_auth(key: str, auth: str, uid: int, gid: int) -> None:
    """A directory with a copy of the key and GitHub's host keys, for the fetch user alone."""
    os.mkdir(auth, 0o700)
    path = os.path.join(auth, "key")
    try:
        rootctl._copy_untrusted(key, path, limit=MAX_KEY)
    except (OSError, rootctl.PromoteError) as e:
        raise MirrorError(f"cannot read the ssh_key: {e}") from None
    os.chmod(path, 0o600)
    with open(os.path.join(auth, "known_hosts"), "x", encoding="utf-8") as f:
        f.write(known_hosts())
    for name in ("key", "known_hosts", ""):     # the directory last: until then it is root's
        os.chown(os.path.join(auth, name), uid, gid)
