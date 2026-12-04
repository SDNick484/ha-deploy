"""The per-app deploy hold: a record that tells the poll not to deploy that app.

A hold is STATE_DIR/<id>/hold.json, mirrored into the state file's `hold` field so Workbench and
the Home Assistant sensors can show it:

    {"reason": "one line, at most 200 characters", "by": "ha | cli | label",
     "at": "2026-12-03T10:00:00Z", "pr": 12 or null}

Setting a hold that exists keeps its original `at`, so "held for 3 days" counts from the first
time. A hold is only ever cleared by `clear` (`ha-deploy release`, or the Home Assistant switch):
nothing clears one because a label went away or a newer commit arrived.

`get` fails closed: a hold file that exists but cannot be read or checked still holds, with a
reason that says so, because "unknown" must never mean "deploy".
"""
from __future__ import annotations

import datetime as dt
import json
import os

from . import jobs, status
from .registry import Project

MAX_REASON = 200
_KEYS = frozenset({"reason", "by", "at", "pr"})


def utcnow() -> str:
    return status.utcnow()


def _path(p: Project) -> str:
    return os.path.join(jobs.project_dir(p), "hold.json")


def _valid(rec) -> bool:
    return (isinstance(rec, dict) and frozenset(rec) == _KEYS
            and status._line(rec["reason"], MAX_REASON) and rec["by"] in status.HOLD_BY
            and status._time(rec["at"])
            and (rec["pr"] is None or (type(rec["pr"]) is int and rec["pr"] > 0)))


def get(p: Project) -> dict | None:
    """The project's hold, or None when it has none."""
    path = _path(p)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        st = None
    try:
        with open(path, encoding="utf-8") as f:
            rec = json.load(f)
        if _valid(rec):
            return rec
    except (OSError, ValueError):
        pass
    at = status.utcnow()
    if st is not None:
        at = dt.datetime.fromtimestamp(st.st_mtime, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"reason": "unreadable hold file; run ha-deploy release to clear it", "by": "cli",
            "at": at, "pr": None}


def set(p: Project, reason: str, by: str, pr: int | None = None, now=utcnow) -> dict:  # noqa: A001
    """Hold `p`. Raises ValueError, changing nothing, for a bad reason, `by`, or `pr`."""
    if not status._line(reason, MAX_REASON) or not reason.strip():
        raise ValueError(f"a hold reason is one line of 1 to {MAX_REASON} characters")
    if by not in status.HOLD_BY:
        raise ValueError(f"a hold is set by one of {', '.join(status.HOLD_BY)}")
    if pr is not None and (type(pr) is not int or pr <= 0):
        raise ValueError("a hold's pr is a positive integer or None")
    old = get(p)
    rec = {"reason": reason, "by": by, "at": old["at"] if old else now(), "pr": pr}
    d = os.path.dirname(_path(p))
    os.makedirs(d, exist_ok=True)
    tmp = f"{_path(p)}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o640)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(rec, f)
            f.write("\n")
        os.replace(tmp, _path(p))
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    status.write(p, hold=rec)
    return rec


def clear(p: Project) -> bool:
    """Release `p`. True when there was a hold to clear."""
    existed = True
    try:
        os.unlink(_path(p))
    except FileNotFoundError:
        existed = False
    if existed or status.read(p)["hold"] is not None:
        status.write(p, hold=None)
    return existed
