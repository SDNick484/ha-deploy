"""The root verbs of a compose project: what it runs, a newer image for it, and the way back.

`deploy` is not in the `docker` group and never talks to the Docker socket, because either is root on this
host. It asks these verbs instead. Each takes a registered id and nothing else, and runs fixed `docker`
commands without a shell, each with a time limit.

compose-inspect <id>   reads only: nothing is pulled, started, stopped, or written. Prints

    {"schema": 1, "id": "sample", "blocked": null, "upgrade": null, "services": [
      {"name": "app", "image": "ghcr.io/example/app:latest", "edited": false,
       "container": {"state": "running", "health": "healthy", "restarts": 0},
       "installed": {"id": "sha256:...", "digests": ["sha256:..."], "manifest": "sha256:...",
                     "platform": "linux/amd64"},
       "local": {the same keys}}]}

`image` is the reference in the compose file, null for a service that is only built on this host.
`installed` is the image the container was created from, and `local` is what the reference points at on this
host now: they differ after a pull without a recreate. Both are null when there is no such image, and
`container` is null when the service has none. `health` is null when the image has no health check, and
`restarts` counts what its restart policy did. In an image:

    id        Docker's own id: the digest of the image's config, or, with the containerd image store,
              of what the tag pointed at when it was pulled
    digests   what the tag pointed at in the registry when this image was pulled (`docker pull` prints it);
              empty for an image that was built or loaded here
    manifest  the digest of this platform's own manifest, where the engine says (else null)
    platform  os/architecture[/variant]

`edited` is true when the compose file says something else about the service than when its container was
created (null when Compose cannot tell). `blocked` is one line on why compose-upgrade would refuse, or null.
`upgrade` is {"open": null | "upgrade" | "rollback", "services": {"app": {"image", "previous", "new"}}}:
the last upgrade, which is `open` until it was confirmed or rolled back.

compose-upgrade <id>   pulls the image of every registered service that runs one with a tag, and recreates the
                       services whose image changed. Prints one line of JSON per service
compose-rollback <id>  recreates what the last upgrade changed from the images that ran before it
compose-confirm <id>   the upgrade is healthy: removes the images that are not needed any more

The compose file is never written. What compose-rollback puts back is pinned by digest in an override file,
override.yaml in STATE_DIR/<id>, and the containers are recreated from both files. That directory (root, 0700)
also holds state.json and last.log, what the docker commands of the last upgrade and the containers it
replaced printed, which can hold secrets.

The image that runs now gets a second tag in its own repository, ha-deploy-<id>-<12 digits of its digest>,
before anything is pulled. Without it, an engine with the containerd image store does not find the image by its
digest once the tag has moved, and `docker image prune` would delete it. Only images that were pulled or
replaced here are ever removed, one by one and without force, so the engine keeps what a container uses.

What the compose file says beyond images (environment, volumes, commands) can hold secrets, so it stays in this
process: a command that fails is named without its output. The file decides what the engine runs as root, so it
has to pass registry.compose_problem on every call, whatever the check at load time said.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field

from . import COMPOSE_DIR, DOCKER, imageref, rootrel
from . import registry as reg
from .rootrel import RelError

SCHEMA = 1
COMMAND_TIMEOUT = 20.0              # seconds for one docker command
TOTAL_TIMEOUT = 60.0                # and for all that read; compose.INSPECT_TIMEOUT is longer
PULL_TIMEOUT = 900.0                # for all the pulls of one call; upgrade.VERB_TIMEOUT is longer than all of these
RECREATE_TIMEOUT = 600.0            # for all the recreates of one call
REMOVE_TIMEOUT = 120.0              # for one image
LOCK_WAIT = 60.0                    # for another verb of the same project
# A pull needs room for the compressed layers and for the unpacked image, which together are less than twice the
# size of the image. Nothing tells the size of the new one beforehand, so the running one stands in for it. The
# rest of the host lives on the same disk, so FREE_AFTER has to be left over, and a pull that turns out larger is
# stopped at FREE_MIN.
SIZE_FACTOR = 2
FREE_AFTER = 512 * 1024**2
FREE_MIN = 256 * 1024**2
CONTAINERD_DIR = "/var/lib/containerd"      # where the images are when the engine uses the host's containerd
MAX_FILE = 1024 * 1024              # bytes of the compose file and of state.json
MAX_LOG = 256 * 1024                # bytes of one command's output kept in last.log
LOG_LINES = "200"                   # lines of a replaced container's log kept there
MAX_READ = 8 * 1024 * 1024          # bytes read from one docker command
MAX_DOCUMENT = 64 * 1024            # bytes printed
MAX_SERVICES = 50
MAX_CONTAINERS = 200
MAX_DIGESTS = 20
ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": "/root", "LANG": "C.UTF-8"}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*\Z")
CONTAINER_RE = re.compile(r"^[0-9a-f]{64}\Z")
PLATFORM_RE = re.compile(r"^[a-z0-9]+/[a-z0-9_]+(?:/[a-z0-9.]+)?\Z")
STATES = ("created", "running", "paused", "restarting", "removing", "exited", "dead")
HEALTHS = ("starting", "healthy", "unhealthy")
LABEL = "com.docker.compose."
HASH_RE = re.compile(r"^(\S+) ([0-9a-f]{64})\Z")
SHARED = ("network_mode", "pid", "ipc")     # `service:<name>` in one of them ties a container to another one
INCLUDE_RE = re.compile(r"""^["']?include["']?\s*:""")
EXTENDS_RE = re.compile(r"""(?:^|[\s{,])["']?extends["']?\s*:""")


class _Docker:
    """The docker commands of one call, which share one time limit."""

    def __init__(self, cwd: str, log: str | None = None):
        self.cwd, self.log = cwd, log
        self.deadline = time.monotonic() + TOTAL_TIMEOUT
        self.images: dict[str, dict | None] = {}

    def run(self, what: str, *args: str) -> tuple[int, bytes]:
        limit = min(COMMAND_TIMEOUT, self.deadline - time.monotonic())
        if limit <= 0:
            raise RelError(f"the container engine did not answer within {TOTAL_TIMEOUT:.0f} s")
        return self._run(what, args, limit, subprocess.DEVNULL)

    def act(self, what: str, limit: float, *args: str, watch=None) -> int:
        """A command that changes something, with a limit of its own, which TOTAL_TIMEOUT does not count. What it
        prints goes to last.log. `watch()` is asked every second for a reason to stop it."""
        start = time.monotonic()
        try:
            rc, out = self._run(what, args, max(limit, 0.01), subprocess.STDOUT, watch)
        finally:
            self.deadline += time.monotonic() - start
        self.note(f"{what}: exit {rc}", out)
        return rc

    def note(self, title: str, out: bytes) -> None:
        if self.log:
            fd = os.open(self.log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(f"== {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {title}\n".encode())
                f.write(out[-MAX_LOG:].rstrip(b"\n") + b"\n")

    def _run(self, what: str, args, limit: float, stderr: int, watch=None) -> tuple[int, bytes]:
        try:
            proc = subprocess.Popen([DOCKER, *args], cwd=self.cwd, env=ENV, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=stderr, start_new_session=True)
        except OSError as e:
            raise RelError(f"cannot run {DOCKER}: {e.strerror or e}") from None
        done, why, end = threading.Event(), [], time.monotonic() + limit

        def guard() -> None:
            while not done.wait(min(1.0, max(0.0, end - time.monotonic()))):
                if time.monotonic() >= end:
                    why.append(f"{what} did not finish within {limit:.0f} s")
                elif watch and (reason := watch()):
                    why.append(f"{what} was stopped: {reason}")
                if why:
                    return _kill(proc)
        thread = threading.Thread(target=guard, daemon=True)
        thread.start()
        try:
            out = proc.stdout.read(MAX_READ + 1)
            if len(out) > MAX_READ:
                raise RelError(f"{what} printed more than {MAX_READ} bytes")
            rc = proc.wait()
        finally:
            done.set()
            thread.join()
            if proc.returncode is None:
                _kill(proc)
            proc.stdout.close()
            proc.wait()
        if why:
            raise RelError(why[0])
        return rc, out

    def json(self, what: str, *args: str):
        rc, out = self.run(what, *args)
        if rc != 0:
            raise RelError(f"{what} exited {rc}; run it by hand as root to see why")
        return _parse(what, out)

    def image(self, name: str | None) -> dict | None:
        """`docker image inspect` of one image, or None when this host does not have it."""
        if name is None:
            return None
        if name not in self.images:
            rc, out = self.run("docker image inspect", "image", "inspect", name)
            found = _parse("docker image inspect", out) if rc == 0 else None
            self.images[name] = found[0] if isinstance(found, list) and found and isinstance(found[0], dict) else None
        return self.images[name]


def _kill(proc: subprocess.Popen) -> None:
    """Stop the command and what it started: `docker compose` is a program of its own, in the same group."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _parse(what: str, out: bytes):
    try:
        return json.loads(out)
    except ValueError:
        raise RelError(f"{what} did not print JSON") from None


def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _digest(v) -> str | None:
    return v if isinstance(v, str) and imageref.DIGEST_RE.match(v) else None


def _image(info: dict | None, ref: imageref.Ref | None, image_id=None, manifest=None) -> dict | None:
    """The document's view of an image. `info` is None when the image itself is gone from this host, which
    leaves only what the container says about it."""
    info = _dict(info)
    image_id = _digest(info.get("Id")) or _digest(image_id)
    if image_id is None:
        return None
    digests = []
    for text in info.get("RepoDigests") or []:
        got = imageref.parse(text)
        if got and ref and got.digest and (got.registry, got.repo) == (ref.registry, ref.repo):
            digests.append(got.digest)
    platform = "/".join(str(info[k]) for k in ("Os", "Architecture", "Variant") if info.get(k))
    return {"id": image_id, "digests": sorted(set(digests))[:MAX_DIGESTS], "manifest": _digest(manifest),
            "platform": platform if PLATFORM_RE.match(platform) else None}


def _state(c: dict) -> dict:
    st = _dict(c.get("State"))
    state, health = st.get("Status"), _dict(st.get("Health")).get("Status")
    restarts = c.get("RestartCount")
    return {"state": state if state in STATES else "dead", "health": health if health in HEALTHS else None,
            "restarts": restarts if type(restarts) is int and restarts >= 0 else 0}


def _trouble(c: dict) -> int:
    """Orders the containers of a service that runs several: the one in the worst state speaks for it."""
    s = _state(c)
    if s["state"] != "running":
        return 0 if s["state"] != "restarting" else 1
    return {"unhealthy": 2, "starting": 3}.get(s["health"], 4)


@dataclass
class _Look:
    """A project as the engine and its compose file have it now."""
    services: dict                                  # of the compose file, every active one
    names: tuple[str, ...]                          # the ones the registry line is about
    containers: dict[str, list[dict]]               # by service name
    hashes: dict[tuple, dict[str, str]] = field(default_factory=dict)       # by compose files, then service

    def container(self, name: str) -> dict | None:
        return min(self.containers.get(name, []), key=_trouble, default=None)

    def running(self) -> set[str | None]:
        """The ids of the images the project's containers were created from."""
        return {_digest(c.get("Image")) for cs in self.containers.values() for c in cs}


def _compose(files, *args: str) -> list[str]:
    return ["compose", *(a for f in files for a in ("-f", f)), *args]


def _look(p: reg.Project, docker: _Docker) -> _Look:
    if why := reg.compose_problem(p.compose, strict=True):
        raise RelError(why)
    config = _dict(docker.json("docker compose config", *_compose([p.compose], "config", "--format", "json")))
    project, services = config.get("name"), _dict(config.get("services"))
    if not isinstance(project, str) or not NAME_RE.match(project):
        raise RelError("docker compose config gave no usable project name")
    names = p.compose_services or tuple(sorted(services))
    if missing := [n for n in names if n not in services]:
        raise RelError(f"services= names {missing[0]!r}, which is not an active service of {p.compose}")
    if not names or len(names) > MAX_SERVICES or not all(reg.COMPOSE_SERVICE_RE.match(n) for n in names):
        raise RelError(f"{p.compose} must have 1 to {MAX_SERVICES} services with plain names")

    rc, out = docker.run("docker ps", "ps", "-a", "-q", "--no-trunc", "--filter", f"label={LABEL}project={project}",
                         "--filter", f"label={LABEL}oneoff=False")
    ids = out.decode("ascii", "replace").split()
    if rc != 0 or not all(CONTAINER_RE.match(i) for i in ids):
        raise RelError(f"docker ps exited {rc}; is the container engine running?")
    if len(ids) > MAX_CONTAINERS:
        raise RelError(f"the project has more than {MAX_CONTAINERS} containers")
    by_service: dict[str, list[dict]] = {}
    for c in docker.json("docker inspect", "inspect", "--type", "container", *ids) if ids else []:
        by_service.setdefault(_label(c, "service"), []).append(c)
    return _Look(services, names, by_service)


def _label(c: dict, name: str) -> str | None:
    v = _dict(_dict(_dict(c).get("Config")).get("Labels")).get(LABEL + name)
    return v if isinstance(v, str) else None


def _files(c: dict) -> list[str]:
    """The compose files a container was created from."""
    return [f for f in (_label(c, "project.config_files") or "").split(",") if f]


def _ref(look: _Look, name: str) -> tuple[str | None, imageref.Ref | None]:
    image = _dict(look.services[name]).get("image")
    ref = imageref.parse(image)
    if image is not None and ref is None:
        raise RelError(f"service {name}: its image is not a valid reference")
    return image, ref


def _edited(p: reg.Project, look: _Look, docker: _Docker, c: dict, name: str) -> bool | None:
    """Whether the compose file changed for this service since its container was created: Compose labels a
    container with a hash of the service's configuration."""
    files, was = tuple(_files(c)), _label(c, "config-hash")
    if was is None or files not in ((p.compose,), (p.compose, _path(p, "override.yaml"))) or \
            not all(os.path.isfile(f) for f in files):
        return None
    if files not in look.hashes:
        rc, out = docker.run("docker compose config", *_compose(files, "config", "--hash", "*"))
        found = [HASH_RE.match(ln) for ln in out.decode("utf-8", "replace").splitlines()] if rc == 0 else []
        look.hashes[files] = {m[1]: m[2] for m in found if m}
    now = look.hashes[files].get(name)
    return None if now is None else now != was


# ---------------------------------------------------------------- what an upgrade refuses

def _pulls_in_files(text: str) -> str | None:
    """`include` or `extends` when the compose file uses it, by its text: `docker compose config` prints the
    result, without where it came from. Python has no YAML parser of its own, so this reads lines, and takes a
    key that looks like one of the two for one."""
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith(("#", "---", "%"))]
    margin = len(lines[0]) - len(lines[0].lstrip()) if lines else 0
    for ln in lines:
        if INCLUDE_RE.match(ln[margin:]) or (ln.lstrip().startswith("{") and "include" in ln):
            return "include"
        if EXTENDS_RE.search(ln):
            return "extends"
    return None


def _blocked(p: reg.Project, look: _Look) -> str | None:
    """Why this project's containers must not be recreated from the registered compose file, or None."""
    own = _path(p, "override.yaml")
    for name in look.names:
        for c in look.containers.get(name, []):
            files, folder = _files(c), _label(c, "project.working_dir")
            if [f for f in files if f != own] != [p.compose]:
                said = " and ".join(_printable(f) for f in files[:4]) or "files it does not name"
                return (f"the container of {name} was created from {said}, not from {p.compose} alone, so recreating "
                        "it would change its configuration; merge them into that file and, by hand, run "
                        f"docker compose -f {p.compose} up -d")
            if folder != os.path.dirname(p.compose):
                return (f"the container of {name} was created with another project directory, so relative paths would "
                        f"change; by hand, run docker compose -f {p.compose} up -d")
    with open(p.compose, encoding="utf-8", errors="replace") as f:
        text = f.read(MAX_FILE + 1)
    if len(text) > MAX_FILE:
        return f"{p.compose} is larger than {MAX_FILE} bytes"
    if key := _pulls_in_files(text):
        return (f"{p.compose} uses {key}:, and who can write the files that pulls in is not checked; put their content "
                "in the file itself")
    for name, svc in look.services.items():
        for key in SHARED:
            other = str(_dict(svc).get(key) or "").removeprefix("service:")
            if other != name and other in look.names and _dict(svc).get(key) == f"service:{other}":
                return f"{name} uses {key}: service:{other}, and would lose it when {other} is recreated; upgrade it by hand"
    return None


def _printable(text: str) -> str:
    return "".join(ch if ch.isprintable() else "?" for ch in text)[:200]


# ---------------------------------------------------------------- compose-inspect

def document(p: reg.Project) -> dict:
    docker = _Docker(os.path.dirname(p.compose))
    look = _look(p, docker)
    entries = []
    for name in look.names:
        image, ref = _ref(look, name)
        c = look.container(name)
        installed = None
        if c is not None:
            image_id = _digest(c.get("Image"))
            installed = _image(docker.image(image_id), ref, image_id,
                               _dict(c.get("ImageManifestDescriptor")).get("digest"))
        entries.append({"name": name, "image": image, "edited": _edited(p, look, docker, c, name) if c else None,
                        "container": _state(c) if c is not None else None,
                        "installed": installed, "local": _image(docker.image(image), ref)})
    st = _load(p)
    last = {n: {"image": e["image"], "previous": e["previous"].partition("@")[2], "new": e["new"]}
            for n, e in st["last"].items()}
    return {"schema": SCHEMA, "id": p.id, "blocked": _blocked(p, look),
            "upgrade": {"open": st["open"], "services": last} if last else None, "services": entries}


def _project(pid: str) -> reg.Project:
    p = rootrel._load_projects().get(pid)
    if p is None or p.mode != "compose":
        raise RelError(f"project {pid!r} is not a registered compose project (mode=compose)")
    return p


def inspect(pid: str) -> int:
    text = json.dumps(document(_project(pid)), separators=(",", ":"))
    if len(text) > MAX_DOCUMENT:
        raise RelError(f"the answer is larger than {MAX_DOCUMENT} bytes")
    print(text)
    return 0


# ---------------------------------------------------------------- root's own record

def _path(p: reg.Project, name: str = "") -> str:
    return os.path.join(COMPOSE_DIR, p.id, name) if name else os.path.join(COMPOSE_DIR, p.id)


def _load(p: reg.Project) -> dict:
    """state.json:
        open     "upgrade" from just before the first container is recreated until the upgrade was confirmed or
                 rolled back, "rollback" while one is going on, else null
        last     what the last upgrade changed, by service: `image` (the reference), `previous` (what ran before,
                 repository@digest), `previous_id`, `kept` (the tag that holds it), `new` (digest), and `new_id`
        earlier  the same of the upgrade before, until the last one is confirmed
        kept     every tag made here and not removed yet
        pulled   [{"image", "id"}], every image pulled here and not removed yet"""
    st = {"schema": SCHEMA, "open": None, "last": {}, "earlier": {}, "kept": [], "pulled": []}
    path = _path(p, "state.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.loads(f.read(MAX_FILE))
    except FileNotFoundError:
        return st
    except ValueError:
        data = None
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or \
            not all(type(data.get(k)) is type(v) for k, v in st.items() if v is not None):
        raise RelError(f"{path} is damaged; see docs/runbook.md")
    return {**st, **data}


def _write(p: reg.Project, name: str, text: str) -> None:
    tmp = _path(p, name + ".new")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, _path(p, name))


def _save(p: reg.Project, st: dict) -> None:
    _write(p, "state.json", json.dumps(st, indent=1) + "\n")


@contextlib.contextmanager
def _locked(p: reg.Project):
    """One verb at a time for a project: a job that gave up leaves its verb running."""
    for d in (COMPOSE_DIR, _path(p)):
        os.makedirs(d, mode=0o700, exist_ok=True)
    fd = os.open(_path(p, "lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        end = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise RelError(f"another upgrade or rollback of {p.id} is still running") from None
                time.sleep(0.5)
        yield
    finally:
        os.close(fd)


# ---------------------------------------------------------------- images

def _names(ref: imageref.Ref) -> str:
    return f"{ref.registry}/{ref.repo}"


def _fresh(docker: _Docker, name: str) -> dict | None:
    docker.images.pop(name, None)
    return docker.image(name)


def _id(info: dict | None) -> str | None:
    return _digest(_dict(info).get("Id"))


def _tidy(p: reg.Project, st: dict, docker: _Docker, running: set) -> None:
    """Remove the images that were pulled or replaced here and are not needed: not the one a container runs, nor
    one there is a way back to. Never by force, and what cannot be removed now is tried again next time."""
    back = [e for part in ("last", "earlier") for e in st[part].values()]

    def remove(name: str) -> bool:
        try:
            docker.act("docker image rm", REMOVE_TIMEOUT, "image", "rm", name)
        except RelError as e:
            print(f"cannot remove {name}: {e}")
        return _fresh(docker, name) is None
    kept = []
    for tag in st["kept"]:
        info = _fresh(docker, tag)
        only_name = _id(info) in running and info.get("RepoTags") == [_familiar(tag)]
        if info and (any(e["kept"] == tag for e in back) or only_name or not remove(tag)):
            kept.append(tag)
    pulled = []
    for e in st["pulled"]:
        info = _fresh(docker, e["id"])
        if info is None:
            continue
        if e["id"] in running or any(b["previous_id"] == e["id"] for b in back):
            pulled.append(e)
        elif _id(_fresh(docker, e["image"])) == e["id"]:
            if not remove(e["image"]):
                pulled.append(e)
        elif not info.get("RepoTags") and not remove(e["id"]):          # with a tag, it is somebody else's now
            pulled.append(e)
    st["kept"], st["pulled"] = kept, pulled
    _save(p, st)


def _familiar(tag: str) -> str:
    """A full name as the engine shows it in RepoTags."""
    return tag.removeprefix("docker.io/").removeprefix("library/") if tag.startswith("docker.io/") else tag


def _places(docker: _Docker) -> list[str]:
    """The directories the engine keeps its images in."""
    root = _dict(docker.json("docker info", "info", "--format", "{{json .}}")).get("DockerRootDir")
    if not isinstance(root, str) or not os.path.isabs(root) or not os.path.isdir(root):
        raise RelError("the container engine does not say where it keeps its images")
    return [root, *([CONTAINERD_DIR] if os.path.isdir(CONTAINERD_DIR) else [])]


def _pull(p: reg.Project, docker: _Docker, name: str, size: int, places: list[str], end: float, *args: str) -> None:
    free = min(rootrel._free_bytes(d) for d in places)
    need = SIZE_FACTOR * size + FREE_AFTER
    if free < need:
        raise RelError(f"not enough free space to pull the image of {name}: {free >> 20} MiB free on "
                       f"{' and '.join(places)}, {need >> 20} MiB needed")

    def watch() -> str | None:
        left = min(rootrel._free_bytes(d) for d in places)
        return f"only {left >> 20} MiB of disk space left" if left < FREE_MIN else None
    rc = docker.act("docker pull", end - time.monotonic(), *args, watch=watch)
    if rc != 0:
        raise RelError(f"the pull of the image of {name} exited {rc}; {_path(p, 'last.log')} says why (root only)")


def _up(p: reg.Project, docker: _Docker, files: list[str], name: str, end: float) -> None:
    """Recreate one service from an image that is on this host. It never pulls, builds, or touches another one."""
    rc = docker.act("docker compose up", end - time.monotonic(), *_compose(files, "up", "-d", "--no-deps", "--no-build",
                                                                           "--pull", "never", name))
    if rc != 0:
        raise RelError(f"docker compose up of {name} exited {rc}; {_path(p, 'last.log')} says why (root only)")


def _say(name: str, result: str, reason: str | None = None, **digests) -> None:
    print(json.dumps({"service": name, "result": result, "reason": reason, **digests}), flush=True)


# ---------------------------------------------------------------- compose-upgrade

def _why_not(look: _Look, name: str, image: str | None, ref: imageref.Ref | None) -> str | None:
    """Why a service is left alone, or None."""
    if ref is None or _dict(look.services[name]).get("build") is not None:
        return "its image is built on this host"
    if ref.digest:
        return "its image is pinned to a digest in the compose file"
    c = look.container(name)
    if c is None:
        return "it has no container"
    state = _state(c)["state"]
    return None if state in ("running", "restarting") else f"its container is {state}, and an upgrade would start it"


def upgrade(pid: str) -> int:
    p = _project(pid)
    if why := reg.compose_problem(p.compose, strict=True):
        raise RelError(why)
    with _locked(p):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(_path(p, "last.log"))
        docker = _Docker(os.path.dirname(p.compose), _path(p, "last.log"))
        look = _look(p, docker)
        if why := _blocked(p, look):
            raise RelError(why)
        st = _load(p)
        if st["open"]:
            raise RelError(f"the last {st['open']} of {p.id} was not finished; `ha-deploy run {p.id} upgrade` finishes it")
        _tidy(p, st, docker, look.running())
        todo, skipped = {}, {}
        for name in look.names:
            image, ref = _ref(look, name)
            if why := _why_not(look, name, image, ref):
                skipped[name] = why
                continue
            now = _image(docker.image(_digest(look.container(name).get("Image"))), ref)
            if not now or not now["digests"]:
                raise RelError(f"the image {name} runs has no digest from its registry on this host, so it could not be "
                               "put back; recreate it once by hand")
            todo[name] = (image, ref, now)
        if not todo:
            raise RelError("there is nothing to upgrade: " + "; ".join(f"{n}: {w}" for n, w in skipped.items())[:400])
        try:
            new = _fetch(p, st, docker, todo)
        except RelError:
            _tidy(p, st, docker, look.running())
            raise
        changed = {n: {"image": todo[n][0], "previous": f"{_names(todo[n][1])}@{todo[n][2]['digests'][0]}",
                       "previous_id": todo[n][2]["id"], "kept": _tag(p, todo[n]), "new": new[n]["digests"][0],
                       "new_id": new[n]["id"]}
                   for n in todo if any(_digest(c.get("Image")) != new[n]["id"] for c in look.containers[n])}
        for name in look.names:
            if name not in changed:
                _say(name, "skipped" if name in skipped else "unchanged", skipped.get(name))
        if not changed:
            _tidy(p, st, docker, look.running())
            return 0
        for name, e in changed.items():             # the way back has to be there before anything is replaced
            if _id(_fresh(docker, e["previous"])) != e["previous_id"]:
                raise RelError(f"the image {name} runs is not on this host as {e['previous']}, so it could not be put back")
        st.update(open="upgrade", earlier=st["last"], last=changed)
        _save(p, st)
        end = time.monotonic() + RECREATE_TIMEOUT
        for name, e in changed.items():
            if _edited(p, look, docker, look.container(name), name):
                print(f"{name}: {p.compose} was edited since its container was created; the edit takes effect now", flush=True)
            _up(p, docker, [p.compose], name, end)
            _say(name, "recreated", previous=e["previous"].partition("@")[2], new=e["new"])
        _expect(p, docker, {n: e["new_id"] for n, e in changed.items()})
    return 0


def _tag(p: reg.Project, item: tuple) -> str:
    _, ref, now = item
    return f"{_names(ref)}:ha-deploy-{p.id}-{now['digests'][0][7:19]}"


def _fetch(p: reg.Project, st: dict, docker: _Docker, todo: dict) -> dict[str, dict]:
    """Keep a hold of every image that runs, then pull. The new image by service."""
    for name, item in todo.items():
        tag = _tag(p, item)
        if tag not in st["kept"]:
            st["kept"].append(tag)
            _save(p, st)
        if docker.act("docker image tag", COMMAND_TIMEOUT, "image", "tag", item[2]["id"], tag) != 0:
            raise RelError(f"cannot tag the image {name} runs, to keep it")
    places, end, out = _places(docker), time.monotonic() + PULL_TIMEOUT, {}
    for name, (image, ref, now) in todo.items():
        before = _id(docker.image(image))
        size = _dict(docker.image(now["id"])).get("Size")
        _pull(p, docker, name, size if type(size) is int else 0, places, end,
              *_compose([p.compose], "pull", "--quiet", name))
        got = _image(_fresh(docker, image), ref)
        if not got or not got["digests"]:
            raise RelError(f"the pull of the image of {name} left no image with a digest")
        if got["id"] not in (before, now["id"]):
            st["pulled"].append({"image": image, "id": got["id"]})
            _save(p, st)
        out[name] = got
    return out


def _expect(p: reg.Project, docker: _Docker, want: dict[str, str]) -> _Look:
    look = _look(p, docker)
    for name, image_id in want.items():
        got = {_digest(c.get("Image")) for c in look.containers.get(name, [])}
        if got != {image_id}:
            raise RelError(f"{name} does not run the image it was recreated from")
    return look


# ---------------------------------------------------------------- compose-rollback

def rollback(pid: str) -> int:
    p = _project(pid)
    if why := reg.compose_problem(p.compose, strict=True):
        raise RelError(why)
    with _locked(p):
        docker = _Docker(os.path.dirname(p.compose), _path(p, "last.log"))
        look, st = _look(p, docker), _load(p)
        if why := _blocked(p, look):
            raise RelError(why)
        last = st["last"]
        if not last:
            raise RelError(f"no upgrade of {p.id} is recorded, so there is nothing to go back to")
        if gone := [n for n in last if n not in look.services]:
            raise RelError(f"{gone[0]} is not in {p.compose} any more")
        end = time.monotonic() + PULL_TIMEOUT
        for name, e in last.items():
            if _id(_fresh(docker, e["previous"])) is None:      # someone removed it, so this needs the network
                _pull(p, docker, name, 0, _places(docker), end, "pull", "--quiet", e["previous"])
        st["open"] = "rollback"
        _save(p, st)
        # A service that runs the previous image already stays up: the upgrade stopped before it, or an earlier
        # attempt at this rollback put it back.
        todo = {n: e for n, e in last.items() if not look.containers.get(n) or any(
            _digest(c.get("Image")) != e["previous_id"] or _state(c)["state"] != "running" for c in look.containers[n])}
        for name in todo:                           # they go away now, and with them the reason
            for c in look.containers.get(name, []):
                docker.act(f"docker logs of {name}, before it was rolled back", COMMAND_TIMEOUT,
                           "logs", "--tail", LOG_LINES, c["Id"])
        _write(p, "override.yaml", "# Written by ha-deploy: the images compose-rollback put back. See docs/runbook.md.\n"
               "services:\n" + "".join(f"  {json.dumps(n)}:\n    image: {json.dumps(e['previous'])}\n" for n, e in last.items()))
        end, failed = time.monotonic() + RECREATE_TIMEOUT, []
        for name, e in last.items():
            if name not in todo:
                _say(name, "unchanged")
                continue
            try:
                _up(p, docker, [p.compose, _path(p, "override.yaml")], name, end)
                _say(name, "recreated", previous=e["new"], new=e["previous"].partition("@")[2])
            except RelError as err:                 # the others still have to come back
                failed.append(str(err))
                _say(name, "failed", str(err))
        if failed:
            raise RelError(failed[0])
        look = _expect(p, docker, {n: _id(_fresh(docker, e["previous"])) for n, e in last.items()})
        st.update(open=None, last=st["earlier"], earlier={})
        _tidy(p, st, docker, look.running())
    return 0


# ---------------------------------------------------------------- compose-confirm

def confirm(pid: str) -> int:
    """Close the last upgrade, or a rollback that did not end: what runs now is what is wanted. There is a way
    back to the images before it, and no further."""
    p = _project(pid)
    with _locked(p):
        docker = _Docker(os.path.dirname(p.compose), _path(p, "last.log"))
        look, st = _look(p, docker), _load(p)
        runs = {n: {_digest(c.get("Image")) for c in look.containers.get(n, [])} for n in st["last"]}
        back = bool(runs) and all(runs[n] == {e["previous_id"]} for n, e in st["last"].items())
        if back and st["open"]:                     # somebody put the previous images back by hand
            st["last"] = st["earlier"]
        if not any(_path(p, "override.yaml") in _files(c) for cs in look.containers.values() for c in cs):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(_path(p, "override.yaml"))
        st.update(open=None, earlier={})
        _tidy(p, st, docker, look.running())
        print(json.dumps({"id": p.id, "runs": "previous" if back else "new"}))
    return 0
