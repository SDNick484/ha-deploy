"""Tell Home Assistant when ha-deploy itself is behind a green `main`. Notify only.

ha-deploy deploys every other app by itself, but it is upgraded by hand: `git pull`, then
`sh install.sh` as root. That stays manual on purpose. Its root helper is the code `doas` trusts,
so a merge to `main` must never become root code on the host without the owner choosing it. Nothing
in this module (or anything it calls) installs, pulls, or fetches ha-deploy; it only reads, and
reports in two places:

    an MQTT `update` entity (update.deploy_self) on the deploy device, with no command topic, so
    Home Assistant shows no Install button
    STATUS_DIR/self.json (schema in hadeploy/status.py)

What is installed comes from /opt/ha-deploy/COMMIT, which install.sh writes as root, three lines:
the full SHA of the checkout it installed from, the checkout's path, and `owner/name` from that
checkout's `origin` URL. install.sh writes no file when the checkout is dirty or not a git
repository (and removes an older one), and a file that is not owned by root, or that the deploy
user could write, is never read, so a missing or untrusted file means "unknown", never a guess.

Once per poll run the poll reads it, asks GitHub for the head of that repository's `main`
(`git ls-remote` on its https URL, read only, never in the checkout), and, when the head is not
what is installed, asks GitHub whether the head is green (every check passed, no required names).
The answer is kept per head SHA in STATE_DIR/poll.json: a green head is never asked about again,
anything else at most once an hour. The states are:

    behind   the head of main is green and is not what is installed
    current  the head of main is what is installed
    unknown  anything else: no COMMIT, the remote or GitHub did not answer, the head is not green

Only `behind` makes `latest_version` differ from `installed_version`. A failure anywhere in here is
logged by the poll and never touches the apps' deploys or the heartbeat.
"""
from __future__ import annotations

import logging
import os
import re
import stat
import subprocess
from dataclasses import dataclass
from typing import Callable

from . import COMMIT_FILE, STATE_DIR, github, status

log = logging.getLogger("hadeploy.selfupdate")

BRANCH = "main"
RECHECK_AFTER = 3600            # a head that was not green (or not known to be) is asked about again after this
TRUSTED_UID = 0                 # who must own COMMIT
MAX_COMMIT_BYTES = 4096
TITLE = "ha-deploy"
SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
STATES = ("behind", "current", "unknown")


@dataclass(frozen=True)
class Installed:
    sha: str
    checkout: str
    repo: str


@dataclass(frozen=True)
class Result:
    state: str                     # one of STATES
    installed: str | None
    latest_green: str | None       # the green head when behind, else None


# ---------------------------------------------------------------- what is installed

def read_commit(path: str | None = None) -> Installed | None:
    """The recorded install, or None when the file is missing, not trusted, or not three valid
    lines. Never raises."""
    path = path or COMMIT_FILE
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if st.st_uid != TRUSTED_UID or st.st_mode & 0o022 or not stat.S_ISREG(st.st_mode):
            log.warning("%s is not a root-owned regular file that only root can write; ignoring it", path)
            return None
        raw = os.read(fd, MAX_COMMIT_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(raw) > MAX_COMMIT_BYTES:
        return None
    try:
        lines = raw.decode("utf-8").split("\n")
    except UnicodeDecodeError:
        return None
    if len(lines) == 4 and lines[3] == "":
        lines = lines[:3]
    if len(lines) != 3:
        return None
    sha, checkout, repo = lines
    if (not SHA_RE.match(sha) or not github.REPO_RE.match(repo) or not checkout.startswith("/")
            or os.path.normpath(checkout) != checkout or any(ord(c) < 32 or ord(c) == 127 for c in checkout)):
        return None
    return Installed(sha, checkout, repo)


def remote_head(repo: str) -> str:
    """The head SHA of `main` of `owner/name` on GitHub (a read-only `git ls-remote`). Raises when unknown.
    Git never runs in the checkout COMMIT names: root chose that path once, but whoever owns it now
    owns its git config, and git runs the programs a config names. It runs in `/`, by URL."""
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": STATE_DIR,
           "GIT_TERMINAL_PROMPT": "0", "LANG": "C.UTF-8"}
    r = subprocess.run(["git", "ls-remote", f"https://github.com/{repo}", f"refs/heads/{BRANCH}"],
                       cwd="/", env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"git ls-remote exited {r.returncode}")
    for line in r.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        if ref == f"refs/heads/{BRANCH}" and SHA_RE.match(sha):
            return sha
    raise RuntimeError(f"{repo} has no branch {BRANCH}")


class Probe:
    """The reads the check makes outside GitHub. Tests pass a fake with the same two methods."""

    def commit(self) -> Installed | None:
        return read_commit()

    def remote_head(self, repo: str) -> str:
        return remote_head(repo)


# ---------------------------------------------------------------- the check

def check(probe, token: str | None, fetch: github.Fetch, now: Callable[[], float],
          cache: dict) -> Result:
    """One look. `cache` is this module's slice of poll.json, {"head", "at", "green"}, and is updated
    in place. Raises nothing the poll needs to care about: the caller still wraps it."""
    inst = probe.commit()
    if inst is None:
        return Result("unknown", None, None)
    try:
        head = probe.remote_head(inst.repo)
        if not isinstance(head, str) or not SHA_RE.match(head):
            raise ValueError("not a commit")
    except Exception as e:  # noqa: BLE001 - whatever failed, the remote gave no answer
        log.info("self update: the remote gave no head commit (%s)", type(e).__name__)
        return Result("unknown", inst.sha, None)
    if head == inst.sha:
        return Result("current", inst.sha, None)

    t = now()
    at = cache.get("at")
    same = cache.get("head") == head
    if same and cache.get("green") is True:
        green = True                                  # a green head stays green: never ask again
    elif same and type(at) in (int, float) and 0 <= t - at < RECHECK_AFTER:
        green = False                                 # asked within the hour and it was not green
    else:
        ci, detail = github.ci_state(inst.repo, head, (), token, fetch)
        log.info("self update: CI on %s is %s (%s)", head[:7], ci, detail)
        green = ci == "green"
        cache.clear()
        cache.update({"head": head, "at": t, "green": green})
    return Result("behind", inst.sha, head) if green else Result("unknown", inst.sha, None)


# ---------------------------------------------------------------- what Home Assistant is told

def state(inst: Installed | None = None, recorded: dict | None = None) -> dict:
    """The JSON of the update entity, from what is installed now (COMMIT) and what the poll last
    recorded (self.json). The recorded answer is used only when it was made about this install:
    after an upgrade, until the next poll run, the entity says "current". Keys: installed_version,
    latest_version (short SHAs), title, release_url (the compare view when behind, else the installed
    commit), in_progress. The link is never null while an install is recorded: Home Assistant rejects
    the whole message then, and goes on offering an update that is already installed."""
    inst = inst if inst is not None else read_commit()
    rec = recorded if recorded is not None else status.read_self()
    installed = inst.sha if inst else None
    latest = installed
    url = f"https://github.com/{inst.repo}/commit/{inst.sha}" if inst else None
    green = rec["latest_green"]
    if inst and rec["installed"] == installed and green and green != installed:
        latest = green
        url = f"https://github.com/{inst.repo}/compare/{installed[:7]}...{green[:7]}"
    return {"installed_version": installed[:7] if installed else None,
            "latest_version": latest[:7] if latest else None,
            "title": TITLE, "release_url": url, "in_progress": False}
