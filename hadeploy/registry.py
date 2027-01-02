"""Project registry: /etc/ha-deploy/projects.conf.

One project per line:  <id> key=value key="value with spaces" ...
Blank lines and lines starting with # are ignored.

Required keys: name, src, recipe, service, dest
Optional keys: files (copy/node), health, branch, db_dir, venv (wheel),
               test, ssh_key, guard (extra guarded paths, space separated),
               noship (copy/node: top-level names that are deliberately not
               deployed, space separated; silences the installer guard's
               "not in files=" checks and the `ha-deploy check` registry lint)

Release mode (mode=release; the default is mode=recipe, which is everything above) deploys
every green merge from a per-repo manifest instead of a recipe. The keys below are the pins
the manifest is checked against; only the root-owned registry can widen them.
  Required: name, src, service, dest, repo (owner/name), user (the service user), health
  Optional: data (comma separated directories under /var/lib/, default /var/lib/<basename of
            dest>), checks (comma separated CI check names that must pass, names may contain
            spaces), branch, test, ssh_key, manifest (the manifest's path in the repo, default
            deploy/app.toml)
  Rejected: recipe, files, noship, venv, guard, db_dir (they belong to recipe mode)
A second service of a repository, such as an MCP sidecar, is a project of its own: the same repo= and another
manifest=. `parse` refuses it unless nothing else it pins is another project's (see `must_be_separate`).

Compose mode (mode=compose) watches a Docker Compose installation and reports when a newer image is
available for it (hadeploy/compose.py). Nothing is deployed, so it has no checkout and no destination.
  Required: name, compose (absolute path of the compose file)
  Optional: health (a loopback URL), services (comma separated Compose service names; default all)
  Rejected: every other key
The compose file decides what runs as root in the container engine, so it, its directory, and a .env
beside it must belong to root and be writable by root only. `load` checks that (Project.refused says what
is wrong, and only that project is affected), and the root helper checks it again on every call.

The root helper reads this file too, so every path is checked against the
fixed prefixes below; a registry line can never point root at /etc or /root.
"""
from __future__ import annotations

import os
import re
import shlex
import stat
import urllib.parse
from dataclasses import dataclass, field, replace

from . import REGISTRY

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}\Z")
SVC_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}\Z")
FILE_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._-]*\Z")  # top-level entries only
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,100}\Z")
RECIPES = ("copy", "node", "wheel")
MODES = ("recipe", "release", "compose")
HOLD_MODES = ("release", "compose")       # the ones the poll may change something in by itself
KNOWN_KEYS = {"name", "src", "recipe", "service", "dest", "files", "health",
              "branch", "db_dir", "venv", "test", "ssh_key", "guard", "noship",
              "mode", "repo", "user", "data", "checks", "manifest", "compose", "services", "auto"}
RELEASE_ONLY_KEYS = ("repo", "user", "data", "checks", "manifest")
MANIFEST_PATH = "deploy/app.toml"         # where a release-mode project's manifest is without manifest=
RECIPE_ONLY_KEYS = ("recipe", "files", "noship", "venv", "guard", "db_dir")
COMPOSE_KEYS = ("mode", "name", "compose", "health", "services", "auto")      # all that mode=compose takes
COMPOSE_ONLY_KEYS = ("compose", "services", "auto")
COMPOSE_FILE_RE = re.compile(r"^/[A-Za-z0-9._/-]+\.ya?ml\Z")
COMPOSE_SERVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")
LOOPBACK_RE = re.compile(r"^https?://(?:127(?:\.[0-9]{1,3}){3}|localhost|\[::1\])(?::[0-9]{1,5})?(?:/[^\s]*)?\Z")
ROOT_UID = 0                              # who a compose file must belong to
REPO_RE = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+\Z")
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}\Z")
RESERVED_USERS = ("root", "deploy", "deploy-build", "deploy-fetch")     # and deploy-build-*, see reserved_user
RESERVED_IDS = ("heartbeat", "registry", "self")   # their <id>.json would clash with the status directory's own files
CHECK_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,100}\Z")

SRC_PREFIXES = ("/srv/apps/", "/srv/mcp/", "/srv/steam/", "/srv/ops/")
DEST_PREFIX = "/opt/"
DB_PREFIX = "/var/lib/"
KEY_PREFIX = "/etc/ha-deploy/keys/"


class RegistryError(ValueError):
    pass


@dataclass(frozen=True)
class Project:
    id: str
    name: str
    src: str
    recipe: str
    services: tuple[str, ...]
    dest: str
    files: tuple[str, ...] = ()
    health: str | None = None
    branch: str = "main"
    db_dir: str | None = None
    venv: str | None = None
    test: tuple[str, ...] = ()
    ssh_key: str | None = None
    guard: tuple[str, ...] = field(default_factory=tuple)
    noship: tuple[str, ...] = field(default_factory=tuple)
    mode: str = "recipe"                      # "recipe" (default) or "release"
    repo: str | None = None                   # release mode: owner/name on GitHub
    user: str | None = None                   # release mode: the service user the manifest must name
    data: tuple[str, ...] = ()                # release mode: data directories under /var/lib/
    checks: tuple[str, ...] = ()              # release mode: CI check names that must have passed
    manifest: str = ""                        # release mode: the manifest's path in the repo
    compose: str = ""                         # compose mode: the compose file (recipe, src, and dest mean nothing there)
    compose_services: tuple[str, ...] = ()    # compose mode: the services to look at, () for every one
    auto: bool = False                        # compose mode: the poll installs a newer image by itself
    refused: str | None = None                # compose mode: why the compose file is not trusted (set by load)

    @property
    def oid(self) -> str:
        """Entity-id-safe form of the id (dinner-log -> dinner_log)."""
        return self.id.replace("-", "_")

    @property
    def runs_code(self) -> bool:
        """Recipe mode: whether a build runs anything the repository brings (see recipebuild.py)."""
        return self.recipe in ("node", "wheel") or bool(self.test)


def _clean_path(value: str, prefixes: tuple[str, ...], key: str, lineno: int) -> str:
    if not value.startswith("/"):
        raise RegistryError(f"line {lineno}: {key} must be an absolute path")
    norm = os.path.normpath(value)
    if norm != value.rstrip("/") or ".." in value.split("/"):
        raise RegistryError(f"line {lineno}: {key} must be a normalised path")
    if not any(norm.startswith(p) and len(norm) > len(p) for p in prefixes):
        raise RegistryError(f"line {lineno}: {key}={value} must be under {' or '.join(prefixes)}")
    return norm


def repo_path(value, key: str) -> str:
    """A path inside a repo: relative, normalised, no '..'. Returned unchanged, or a ValueError."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{key} must be a non-empty repo path")
    if value.startswith("/") or "\0" in value:
        raise ValueError(f"{key} path {value!r} must be relative to the repo")
    if ".." in value.split("/") or value == "." or os.path.normpath(value) != value:
        raise ValueError(f"{key} path {value!r} must be normalised and stay inside the repo")
    return value


def reserved_user(user: str) -> bool:
    """True for a user no app may run as: ha-deploy's own, and the build users it creates."""
    return user in RESERVED_USERS or user.startswith("deploy-build-")


def compose_problem(path: str, *, strict: bool = False) -> str | None:
    """Why the compose file at `path` must not be used, or None. It, its directory, and a .env beside it
    must belong to root and be writable by root only, and nobody else may be able to swap a directory above
    them. With `strict` (the root helper), what cannot be looked at is refused; otherwise it is left to the
    root helper, because the directory may be closed to `deploy`."""
    directory = os.path.dirname(path)
    above, d = [], directory
    while d != "/":
        d = os.path.dirname(d)
        above.append(d)
    for item in [*reversed(above), directory, path, os.path.join(directory, ".env")]:
        try:
            st = os.lstat(item)
        except FileNotFoundError:
            if item != path and os.path.dirname(item) == directory:
                continue                        # there is no .env
            return f"{item} does not exist"
        except OSError as e:
            return f"cannot look at {item}: {e.strerror or e}" if strict else None
        folder = item in above or item == directory
        if not (stat.S_ISDIR if folder else stat.S_ISREG)(st.st_mode):
            return f"{item} is not a {'directory' if folder else 'regular file'} (a link is refused too)"
        # In a sticky directory, such as /tmp, only its owner can rename or remove what root made.
        writable = st.st_mode & 0o022 and not (item in above and st.st_mode & stat.S_ISVTX)
        if st.st_uid not in (0, ROOT_UID) or writable:
            return (f"{item} is owned by uid {st.st_uid} with mode {stat.S_IMODE(st.st_mode):04o}; it must belong "
                    "to root and not be writable by its group or by others")
    return None


def _parse_compose(pid: str, kv: dict[str, str], lineno: int) -> Project:
    where = f"line {lineno} ({pid})"
    for k in kv:
        if k not in COMPOSE_KEYS:
            raise RegistryError(f"{where}: {k}= is not allowed with mode=compose")
    for k in ("name", "compose"):
        if not kv.get(k):
            raise RegistryError(f"{where}: missing {k}=")
    path = kv["compose"]
    if not COMPOSE_FILE_RE.match(path) or os.path.normpath(path) != path:
        raise RegistryError(f"{where}: compose must be the absolute, normalised path of a .yml or .yaml file")
    health = kv.get("health") or None
    if health and not LOOPBACK_RE.match(health):
        raise RegistryError(f"{where}: health must be a loopback URL, such as http://127.0.0.1:8900/healthz")
    services = tuple(kv["services"].split(",")) if "services" in kv else ()
    for s in services:
        if not COMPOSE_SERVICE_RE.match(s):
            raise RegistryError(f"{where}: bad service name {s!r} in services=")
    if len(set(services)) != len(services):
        raise RegistryError(f"{where}: services= names a service twice")
    if kv.get("auto", "no") not in ("yes", "no"):
        raise RegistryError(f"{where}: auto must be yes or no")
    return Project(id=pid, name=kv["name"], src="", recipe="compose", services=(), dest="", health=health,
                   mode="compose", compose=path, compose_services=services, auto=kv.get("auto") == "yes")


def parse_line(line: str, lineno: int) -> Project:
    try:
        tokens = shlex.split(line, comments=True)
    except ValueError as e:
        raise RegistryError(f"line {lineno}: {e}") from None
    pid, kv = tokens[0], {}
    if not ID_RE.match(pid):
        raise RegistryError(f"line {lineno}: bad project id {pid!r}")
    if pid in RESERVED_IDS:
        raise RegistryError(f"line {lineno}: project id {pid!r} is reserved")
    for tok in tokens[1:]:
        if "=" not in tok:
            raise RegistryError(f"line {lineno}: expected key=value, got {tok!r}")
        k, v = tok.split("=", 1)
        if k not in KNOWN_KEYS:
            raise RegistryError(f"line {lineno}: unknown key {k!r}")
        if k in kv:
            raise RegistryError(f"line {lineno}: duplicate key {k!r}")
        kv[k] = v
    mode = kv.get("mode", "recipe")
    if mode not in MODES:
        raise RegistryError(f"line {lineno} ({pid}): mode must be one of {MODES}")
    if mode == "compose":
        return _parse_compose(pid, kv, lineno)
    for k in COMPOSE_ONLY_KEYS:
        if k in kv:
            raise RegistryError(f"line {lineno} ({pid}): {k}= is only allowed with mode=compose")
    release = mode == "release"
    if release:
        required = ("name", "src", "service", "dest", "repo", "user", "health")
        for k in RECIPE_ONLY_KEYS:
            if k in kv:
                raise RegistryError(f"line {lineno} ({pid}): {k}= is not allowed with mode=release")
    else:
        required = ("name", "src", "recipe", "service", "dest")
        for k in RELEASE_ONLY_KEYS:
            if k in kv:
                raise RegistryError(f"line {lineno} ({pid}): {k}= is only allowed with mode=release")
    for req in required:
        if not kv.get(req):
            raise RegistryError(f"line {lineno} ({pid}): missing {req}=")

    recipe = "release" if release else kv["recipe"]
    if not release and recipe not in RECIPES:
        raise RegistryError(f"line {lineno} ({pid}): recipe must be one of {RECIPES}")
    services = tuple(s for s in kv["service"].split(",") if s)
    for s in services:
        if not SVC_RE.match(s):
            raise RegistryError(f"line {lineno} ({pid}): bad service name {s!r}")
    files = tuple(kv.get("files", "").split())
    for f in files:
        if not FILE_RE.match(f) or f in (".", ".."):
            raise RegistryError(f"line {lineno} ({pid}): files entries must be top-level names, got {f!r}")
    if recipe in ("copy", "node") and not files:
        raise RegistryError(f"line {lineno} ({pid}): recipe {recipe} needs files=")
    noship = tuple(kv.get("noship", "").split())
    for n in noship:
        if not FILE_RE.match(n) or n in (".", ".."):
            raise RegistryError(f"line {lineno} ({pid}): noship entries must be top-level names, got {n!r}")
    if both := sorted(set(files) & set(noship)):
        raise RegistryError(f"line {lineno} ({pid}): {both} listed in both files= and noship=")
    branch = kv.get("branch", "main")
    if not BRANCH_RE.match(branch) or branch.startswith("-") or ".." in branch:
        raise RegistryError(f"line {lineno} ({pid}): bad branch {branch!r}")
    health = kv.get("health") or None
    if health and not re.match(r"^https?://[A-Za-z0-9.:\[\]-]+(/[^\s]*)?\Z", health):
        raise RegistryError(f"line {lineno} ({pid}): bad health URL")

    dest = _clean_path(kv["dest"], (DEST_PREFIX,), "dest", lineno)
    if dest.count("/") != 2:
        raise RegistryError(f"line {lineno} ({pid}): dest must be /opt/<name>")
    venv = None
    if recipe == "wheel":
        venv = _clean_path(kv.get("venv", f"{dest}/venv"), (dest + "/",), "venv", lineno)
    db_dir = _clean_path(kv["db_dir"], (DB_PREFIX,), "db_dir", lineno) if kv.get("db_dir") else None
    ssh_key = _clean_path(kv["ssh_key"], (KEY_PREFIX,), "ssh_key", lineno) if kv.get("ssh_key") else None
    extra: dict = {}
    if release:
        repo, user = kv["repo"], kv["user"]
        if not REPO_RE.match(repo):
            raise RegistryError(f"line {lineno} ({pid}): repo must be owner/name, got {repo!r}")
        if not USER_RE.match(user) or reserved_user(user):
            raise RegistryError(f"line {lineno} ({pid}): user={user!r} must match {USER_RE.pattern} "
                                f"and not be one of {', '.join(RESERVED_USERS)}, or deploy-build-*")
        data = tuple(_clean_path(d, (DB_PREFIX,), "data", lineno)
                     for d in (kv["data"].split(",") if kv.get("data") else [f"{DB_PREFIX}{os.path.basename(dest)}"]))
        checks = tuple(c.strip() for c in kv.get("checks", "").split(",") if c.strip())
        for c in checks:
            if not CHECK_RE.match(c):
                raise RegistryError(f"line {lineno} ({pid}): bad check name {c!r}")
        try:
            manifest = repo_path(kv.get("manifest", MANIFEST_PATH), "manifest")
        except ValueError as e:
            raise RegistryError(f"line {lineno} ({pid}): {e}") from None
        extra = dict(repo=repo, user=user, data=data, checks=checks, manifest=manifest)
    return Project(
        id=pid, name=kv["name"], recipe=recipe, services=services,
        src=_clean_path(kv["src"], SRC_PREFIXES, "src", lineno),
        dest=dest, files=files, health=health, branch=branch, db_dir=db_dir,
        venv=venv, test=tuple(shlex.split(kv.get("test", ""))), ssh_key=ssh_key,
        guard=tuple(kv.get("guard", "").split()), noship=noship, mode=mode, **extra,
    )


def must_be_separate(a: Project, b: Project) -> bool:
    """Whether two projects may have nothing pinned in common. So it is for two projects of one repository, and for
    one that names its own manifest and any other project. Everybody else is left alone: registries from before
    manifest= may share, say, a user between two apps on purpose."""
    own = any(p.mode == "release" and p.manifest != MANIFEST_PATH for p in (a, b))
    return own or (a.repo is not None and b.repo is not None and _repo_key(a.repo) == _repo_key(b.repo))


def _repo_key(repo: str) -> str:
    """GitHub ignores case in owner/name, and a .git at the end."""
    return repo.lower().removesuffix(".git")


def _health_key(url: str) -> tuple:
    try:
        u = urllib.parse.urlsplit(url)
        return ("loopback" if u.hostname in ("localhost", "127.0.0.1", "::1") else u.hostname,
                u.port or {"http": 80, "https": 443}[u.scheme], u.path or "/", u.query)
    except ValueError:                          # a port that is no port: it never answers
        return (url,)


def shared_pins(a: Project, b: Project) -> list[str]:
    """What `a` pins that `b` pins too, one line each. Paths were normalised when they were read, and the registry
    never looks at the disk: the root helper refuses a dest or a data directory that is a link."""
    found = []
    for key, mine, theirs in (("dest", (a.dest,), (b.dest,)), ("src", (a.src,), (b.src,)),
                              ("data", a.data or (a.db_dir,), b.data or (b.db_dir,))):
        for x in filter(None, mine):
            for y in filter(None, theirs):
                if x == y:
                    found.append(f"{key} {x}")
                elif x.startswith(y + "/") or y.startswith(x + "/"):
                    found.append(f"{key} {x} and {y}, one inside the other")
    if a.user and a.user == b.user:
        found.append(f"user {a.user}")
    for x in a.services:
        for y in b.services:
            if x == y:
                found.append(f"service {x}")
            elif (base := x.split(".")[0]) == y.split(".")[0]:      # openrc-run.sh: net.eth0 loads conf.d/net too
                found.append(f"service {x} and {y}, which both read /etc/conf.d/{base}")
    if a.health and b.health and _health_key(a.health) == _health_key(b.health):
        found.append(f"health {a.health}" + (f" and {b.health}" if a.health != b.health else ""))
    return found


def parse(text: str) -> dict[str, Project]:
    projects: dict[str, Project] = {}
    dests: dict[str, str] = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        p = parse_line(line, lineno)
        if p.id in projects:
            raise RegistryError(f"line {lineno}: duplicate project {p.id}")
        for other in projects.values():
            if must_be_separate(p, other) and (shared := shared_pins(p, other)):
                raise RegistryError(f"line {lineno}: {p.id} and {other.id} must be separate projects, but share "
                                    + "; ".join(shared))
        place = p.compose or p.dest
        if place in dests:
            raise RegistryError(f"line {lineno}: {'compose' if p.compose else 'dest'} {place} already used by {dests[place]}")
        projects[p.id], dests[place] = p, p.id
    return projects


def load(path: str = REGISTRY) -> dict[str, Project]:
    with open(path, encoding="utf-8") as f:
        projects = parse(f.read())
    for p in list(projects.values()):
        if p.mode == "compose" and (why := compose_problem(p.compose)):
            projects[p.id] = replace(p, refused=why)      # one unsafe file never stops the other projects
    return projects
