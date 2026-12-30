"""Root verb `compose-inspect <id>`: what a registered compose project runs, as a small JSON document.

`deploy` is not in the `docker` group and never talks to the Docker socket, because either is root on this
host. It asks this verb instead, which only reads: nothing is pulled, started, stopped, or written.

    {"schema": 1, "id": "sample", "services": [
      {"name": "app", "image": "ghcr.io/example/app:latest",
       "container": {"state": "running", "health": "healthy"},
       "installed": {"id": "sha256:...", "digests": ["sha256:..."], "manifest": "sha256:...",
                     "platform": "linux/amd64"},
       "local": {the same keys}}]}

`image` is the reference in the compose file, null for a service that is only built on this host.
`installed` is the image the container was created from, and `local` is what the reference points at on this
host now: they differ after a pull without a recreate. Both are null when there is no such image, and
`container` is null when the service has none. `health` is null when the image has no health check. In an image:

    id        Docker's own id: the digest of the image's config, or, with the containerd image store,
              of what the tag pointed at when it was pulled
    digests   what the tag pointed at in the registry when this image was pulled (`docker pull` prints it);
              empty for an image that was built or loaded here
    manifest  the digest of this platform's own manifest, where the engine says (else null)
    platform  os/architecture[/variant]

What the compose file says beyond that (environment, volumes, commands) can hold secrets, so it stays in this
process: a command that fails is named without its output. The file decides what the engine runs as root, so it
has to pass registry.compose_problem on every call, whatever the check at load time said.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
import time

from . import DOCKER, imageref, rootrel
from . import registry as reg
from .rootrel import RelError

SCHEMA = 1
COMMAND_TIMEOUT = 20.0              # seconds for one docker command
TOTAL_TIMEOUT = 60.0                # and for all of them; compose.INSPECT_TIMEOUT is longer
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


class _Docker:
    """The docker commands of one call, which share one time limit."""

    def __init__(self, cwd: str):
        self.cwd = cwd
        self.deadline = time.monotonic() + TOTAL_TIMEOUT
        self.images: dict[str, dict | None] = {}

    def run(self, what: str, *args: str) -> tuple[int, bytes]:
        limit = min(COMMAND_TIMEOUT, self.deadline - time.monotonic())
        if limit <= 0:
            raise RelError(f"the container engine did not answer within {TOTAL_TIMEOUT:.0f} s")
        try:
            proc = subprocess.Popen([DOCKER, *args], cwd=self.cwd, env=ENV, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            raise RelError(f"cannot run {DOCKER}: {e.strerror or e}") from None
        late = threading.Event()

        def stop() -> None:
            late.set()
            _kill(proc)
        timer = threading.Timer(limit, stop)
        timer.start()
        try:
            out = proc.stdout.read(MAX_READ + 1)
            if len(out) > MAX_READ:
                raise RelError(f"{what} printed more than {MAX_READ} bytes")
            rc = proc.wait()
        finally:
            timer.cancel()
            if proc.returncode is None:
                _kill(proc)
            proc.stdout.close()
            proc.wait()
        if late.is_set():
            raise RelError(f"{what} did not finish within {limit:.0f} s")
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
    return {"state": state if state in STATES else "dead", "health": health if health in HEALTHS else None}


def _trouble(c: dict) -> int:
    """Orders the containers of a service that runs several: the one in the worst state speaks for it."""
    s = _state(c)
    if s["state"] != "running":
        return 0 if s["state"] != "restarting" else 1
    return {"unhealthy": 2, "starting": 3}.get(s["health"], 4)


def document(p: reg.Project) -> dict:
    if why := reg.compose_problem(p.compose, strict=True):
        raise RelError(why)
    docker = _Docker(os.path.dirname(p.compose))
    config = _dict(docker.json("docker compose config", "compose", "-f", p.compose, "config", "--format", "json"))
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
        label = _dict(_dict(_dict(c).get("Config")).get("Labels")).get(f"{LABEL}service")
        by_service.setdefault(label, []).append(c)

    entries = []
    for name in names:
        image = _dict(services[name]).get("image")
        ref = imageref.parse(image)
        if image is not None and ref is None:
            raise RelError(f"service {name}: its image is not a valid reference")
        c = min(by_service.get(name, []), key=_trouble, default=None)
        installed = None
        if c is not None:
            image_id = _digest(c.get("Image"))
            installed = _image(docker.image(image_id), ref, image_id,
                               _dict(c.get("ImageManifestDescriptor")).get("digest"))
        entries.append({"name": name, "image": image, "container": _state(c) if c is not None else None,
                        "installed": installed, "local": _image(docker.image(image), ref)})
    return {"schema": SCHEMA, "id": p.id, "services": entries}


def inspect(pid: str) -> int:
    p = rootrel._load_projects().get(pid)
    if p is None or p.mode != "compose":
        raise RelError(f"project {pid!r} is not a registered compose project (mode=compose)")
    text = json.dumps(document(p), separators=(",", ":"))
    if len(text) > MAX_DOCUMENT:
        raise RelError(f"the answer is larger than {MAX_DOCUMENT} bytes")
    print(text)
    return 0
