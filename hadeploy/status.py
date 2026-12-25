"""The public per-app state file, the heartbeat, and the "deploying" marker.

STATUS_DIR/<id>.json is read by Workbench and logwatch, so its schema is a contract:

    {"schema": 1, "id": "sample", "repo": "example/app",
     "running": "<40 hex or null>", "previous": "<40 hex or null>", "target": "<40 hex or null>",
     "result": "deployed | rolled_back | rollback_failed | failed_before_switch | current | adopted",
     "result_at": "2026-12-03T10:00:00Z", "failed_sha": null, "failed_step": null,
     "bad": ["<40 hex>"], "waiting": null, "hold": null,
     "system_changed": [], "commits": 0, "log": "/var/log/ha-deploy/sample/<time>-deploy.log"}

`result` is null until the project is adopted. `waiting` is null or {"reason", "since"};
`hold` is null or {"reason", "by", "at", "pr"}. `bad` keeps the last 20 SHAs.

STATUS_DIR/registry.json summarises the registry so a reader can tell which projects are still
in recipe mode without reading /etc/ha-deploy/projects.conf:

    {"schema": 1, "projects": [{"id": "sample", "name": "Sample", "mode": "recipe | release",
      "recipe": "copy | node | wheel | release", "repo": "owner/name or null",
      "src": "/srv/apps/app", "adopted": "true | false (release mode), null (recipe mode)"}]}

It never carries health URLs, destinations, keys, or services.

STATUS_DIR/self.json says whether ha-deploy itself is behind a green `main` (see
hadeploy/selfupdate.py). It is notify only: nothing ever installs ha-deploy from it.

    {"schema": 1, "installed": "<40 hex or null>", "latest_green": "<40 hex or null>",
     "checked_at": "2026-12-03T10:00:00Z"}

`installed` is the commit install.sh recorded (null when it recorded none), `latest_green` is the
head of `main` when it is green and not what is installed (null otherwise: up to date, or not
known), and `checked_at` is when the poll last looked.

Every value is checked before it is written and an unknown field is a TypeError, so nothing
else (a config value, a token, a health response) can reach the file by accident. Files are
replaced atomically and are mode 0644: the directory is public on purpose.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import threading

from . import STATE_DIR, STATUS_DIR
from .registry import Project

SCHEMA = 1
KEEP_BAD = 20
RESULTS = ("deployed", "rolled_back", "rollback_failed", "failed_before_switch", "current", "adopted")
WAIT_REASONS = ("ci_pending", "ci_missing", "ci_failed", "needs_registry_edit", "github_unreachable", "token_rejected")
HOLD_BY = ("ha", "cli", "label")
SYSTEM_PARTS = ("user", "packages", "init_script", "cron", "dirs")
SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
STEP_RE = re.compile(r"^[a-z_]{1,40}\Z")
TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")
FIELDS = ("running", "previous", "target", "result", "result_at", "failed_sha", "failed_step",
          "bad", "waiting", "hold", "system_changed", "commits", "log")


def utcnow() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _defaults(p: Project) -> dict:
    return {"schema": SCHEMA, "id": p.id, "repo": p.repo, "running": None, "previous": None,
            "target": None, "result": None, "result_at": None, "failed_sha": None,
            "failed_step": None, "bad": [], "waiting": None, "hold": None,
            "system_changed": [], "commits": 0, "log": None}


def _path(p: Project) -> str:
    return os.path.join(STATUS_DIR, f"{p.id}.json")


def _sha(v) -> bool:
    return isinstance(v, str) and bool(SHA_RE.match(v))


def _time(v) -> bool:
    return isinstance(v, str) and bool(TIME_RE.match(v))


def _line(v, limit: int = 200) -> bool:
    return isinstance(v, str) and 0 < len(v) <= limit and "\n" not in v and "\r" not in v


def _check(field: str, v) -> None:
    ok = {
        "running": lambda: v is None or _sha(v),
        "previous": lambda: v is None or _sha(v),
        "target": lambda: v is None or _sha(v),
        "failed_sha": lambda: v is None or _sha(v),
        "result": lambda: v is None or v in RESULTS,
        "result_at": lambda: v is None or _time(v),
        "failed_step": lambda: v is None or (isinstance(v, str) and bool(STEP_RE.match(v))),
        "bad": lambda: isinstance(v, list) and all(_sha(s) for s in v),
        "waiting": lambda: v is None or (isinstance(v, dict) and set(v) == {"reason", "since"}
                                         and v["reason"] in WAIT_REASONS and _time(v["since"])),
        "hold": lambda: v is None or (isinstance(v, dict) and set(v) == {"reason", "by", "at", "pr"}
                                      and _line(v["reason"]) and v["by"] in HOLD_BY and _time(v["at"])
                                      and (v["pr"] is None or (type(v["pr"]) is int and v["pr"] > 0))),
        "system_changed": lambda: isinstance(v, list) and all(s in SYSTEM_PARTS for s in v),
        "commits": lambda: type(v) is int and v >= 0,
        "log": lambda: v is None or (_line(v, 4096) and v.startswith("/")),
    }[field]()
    if not ok:
        raise ValueError(f"state file field {field} has an invalid value")


def read(p: Project) -> dict:
    """The project's state, with every field present (the defaults when there is no file)."""
    out = _defaults(p)
    try:
        with open(_path(p), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return out
    if isinstance(data, dict):
        for k in FIELDS:
            if k in data:
                try:
                    _check(k, data[k])
                except ValueError:
                    continue
                out[k] = data[k]
    return out


@contextlib.contextmanager
def locked(lock: str):
    """Hold the lock file `lock` while changing a state file: the listener's threads, a job, and the
    poll each read the whole file, change their own fields, and write it back. It is private (0600),
    because whoever can open it can hold the lock."""
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), 0o644)
            json.dump(data, f, indent=1, sort_keys=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def write(p: Project, **fields) -> dict:
    """Merge `fields` into the project's state file and return the whole state."""
    for k, v in fields.items():
        if k not in FIELDS:
            raise TypeError(f"unknown state file field {k!r}")
        _check(k, v)
    if "bad" in fields:
        fields["bad"] = list(fields["bad"])[-KEEP_BAD:]
    if fields.get("result") is not None and "result_at" not in fields:
        fields["result_at"] = utcnow()
    with locked(os.path.join(STATE_DIR, p.id, "status.lock")):
        data = read(p)
        data.update(fields)
        _write_json(_path(p), data)
    return data


def heartbeat(ok: bool, problems: list[str]) -> None:
    """Record a completed run: Workbench flags the deployer when this is more than 30 minutes old."""
    if not all(_line(s, 100) for s in problems):
        raise ValueError("heartbeat problems are short one-line names")
    _write_json(os.path.join(STATUS_DIR, "heartbeat.json"),
                {"schema": SCHEMA, "at": utcnow(), "ok": bool(ok), "problems": list(problems)})


def registry_summary(projects) -> dict:
    """Write STATUS_DIR/registry.json: one entry per registered project, in registry order."""
    entries = []
    for p in (projects.values() if hasattr(projects, "values") else projects):
        if not _line(p.name, 100):
            raise ValueError(f"project {p.id}: name must be one short line")
        release = p.mode == "release"
        entries.append({"id": p.id, "name": p.name, "mode": p.mode, "recipe": p.recipe,
                        "repo": p.repo if release else None, "src": p.src,
                        "adopted": (read(p)["result"] is not None) if release else None})
    out = {"schema": SCHEMA, "projects": entries}
    _write_json(os.path.join(STATUS_DIR, "registry.json"), out)
    return out


SELF_FIELDS = ("installed", "latest_green", "checked_at")


def _self_defaults() -> dict:
    return {"schema": SCHEMA, "installed": None, "latest_green": None, "checked_at": None}


def _check_self(field: str, v) -> None:
    if not (v is None or (_time(v) if field == "checked_at" else _sha(v))):
        raise ValueError(f"self.json field {field} has an invalid value")


def read_self() -> dict:
    """STATUS_DIR/self.json with every field present; a missing or damaged file reads as all null."""
    out = _self_defaults()
    try:
        with open(os.path.join(STATUS_DIR, "self.json"), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return out
    if isinstance(data, dict):
        for k in SELF_FIELDS:
            try:
                _check_self(k, data.get(k))
            except ValueError:
                continue
            out[k] = data.get(k)
    return out


def write_self(**fields) -> dict:
    """Replace STATUS_DIR/self.json with `fields` (the others null); `checked_at` defaults to now.
    An unknown field is a TypeError and an invalid value a ValueError, before anything is written."""
    for k, v in fields.items():
        if k not in SELF_FIELDS:
            raise TypeError(f"unknown self.json field {k!r}")
        _check_self(k, v)
    data = _self_defaults()
    data["checked_at"] = utcnow()
    data.update(fields)
    _write_json(os.path.join(STATUS_DIR, "self.json"), data)
    return data


def deploying(p: Project, on: bool) -> None:
    """Create or remove STATUS_DIR/<id>.deploying, which logwatch reads to excuse restarts."""
    path = os.path.join(STATUS_DIR, f"{p.id}.deploying")
    if not on:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        return
    os.makedirs(STATUS_DIR, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        os.fchmod(f.fileno(), 0o644)
        f.write(utcnow() + "\n")
