"""Compose projects (mode=compose): what they run, and whether a newer image is available. It only reads.

Some services on the host are containers that Docker Compose runs from released images. An image on a
floating tag stays at what was pulled on the day it was installed, and nothing says so. For each such project
the poll asks the root helper what runs (`compose-inspect`, hadeploy/rootcompose.py), asks the image's
registry what the tag points at now, and reports the difference. Nothing here pulls an image, restarts a
container, or writes a compose file: that is hadeploy/upgrade.py.

Which digests are compared
    The registry answers a HEAD on the tag with a digest: of the image index (a list of platforms) for most
    images, of the manifest for an image with a single platform. Docker records that same digest when it
    pulls the tag, so when the installed image carries it, the image is current, and one request was enough.
    When it does not, the tag moved, but maybe only for another platform. The new index is then resolved to
    the platform the container runs, and its manifest digest and config digest are compared with the same two
    of the installed image (Docker's own image id is one or the other, depending on its image store). Equal
    means that a pull would bring the same image: current. What is reported as installed and available is
    always the first kind, the digest `docker pull` prints and `image: name@sha256:...` takes.

States, of a service and of a project
    behind    the tag points at another image for this platform
    current   it points at what runs
    pinned    the reference names a digest, so there is nothing to ask
    unknown   anything else, with the reason: a registry that gave no answer, one that is not supported, an
              image that is not public or was built here, no container to compare with. Never `current`
    A project is behind when any service is, else unknown when any is, else pinned when all are, else current.

Registries: Docker Hub and GHCR, public images only. The pull token is the anonymous one each registry gives
to anybody. No credential is read, sent, or stored, and the addresses are fixed here: neither an image name nor
a registry's answer can send a request somewhere else.

An answer is kept for an hour in poll.json, in this module's slice of it:
    {"images": {"ghcr.io/example/app:latest": {"at": 1796292000.0, "digest": "sha256:..." | null,
                "problem": null | "why there is none",
                "platforms": {"linux/amd64": {"manifest", "config", "problem"}}}},
     "hosts": {"ghcr.io": {"until": 1796295600.0, "fails": 1, "reason": "..."}}}
`problem` is an answer too (no such tag, not public). A registry that gives none (a timeout, a 5xx) is left
alone for 5 minutes, then 10, up to an hour, and one that says 429 for an hour or for as long as it asks, then
twice that, up to a day. That counts for every image from it, so an outage costs a run one timeout.

`ha-deploy poll --fresh` does not use the hour: each image is asked about once in that run. The waits above hold
for it all the same, and an image from a registry that is in one keeps the answer it has.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import platform as host_platform
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable

from . import ROOT_HELPER, VERSION, imageref, jobs, status
from .imageref import DIGEST_RE, Ref
from .registry import Project

log = logging.getLogger("hadeploy.compose")

INSPECT_TIMEOUT = 90            # seconds; the root helper stops by itself before this (rootcompose.TOTAL_TIMEOUT)
MAX_INSPECT = 64 * 1024 + 1
TIMEOUT = 5.0                   # seconds a registry may stay silent
READ_TIMEOUT = 10.0             # seconds for a whole answer
MAX_BODY = 4 * 1024 * 1024      # the registries' own limit for a manifest
FRESH = 3600                    # seconds an answer is used before the registry is asked again
RETRY = 290                     # no answer: first wait, just under the poll's 5 minutes, doubled each time
RETRY_MAX = 3600
LIMITED = 3600                  # a 429: the same, but slower
LIMITED_MAX = 86400
INDEX_TYPES = ("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")
MANIFEST_TYPES = ("application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json")
MACHINES = {"x86_64": "amd64", "aarch64": "arm64", "armv7l": "arm/v7", "armv6l": "arm/v6", "i686": "386"}
BLOCKED_MAX = 600               # characters; it names files
BAD_NOTE = "this image failed here before, so it is only tried again by Install or `ha-deploy run`"
VERSION_NOTE = "version tag: only a change of this tag is reported, not a newer version"


@dataclass(frozen=True)
class Registry:
    api: str
    token: str
    service: str


REGISTRIES = {
    imageref.DOCKER_HUB: Registry("https://registry-1.docker.io", "https://auth.docker.io/token", "registry.docker.io"),
    "ghcr.io": Registry("https://ghcr.io", "https://ghcr.io/token", "ghcr.io"),
}


class ComposeError(Exception):
    """The project could not be inspected. The message is one line that may be published."""


class NoAnswer(Exception):  # noqa: N818 - says what happened, like jobs.Busy
    """The registry gave no usable answer, now or a short while ago. Nothing is known about the image."""


class Refused(Exception):  # noqa: N818
    """The registry answered, and there is no image to compare with."""


# ---------------------------------------------------------------- HTTP

@dataclass(frozen=True)
class Reply:
    status: int                    # 0 means no answer
    headers: dict[str, str]        # names in lower case
    body: bytes


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Neither registry redirects these requests, and a redirect must not carry the token elsewhere."""

    def redirect_request(self, *_args):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def http_fetch(method: str, url: str, headers: dict[str, str]) -> Reply:
    """One request. Never raises."""
    req = urllib.request.Request(url, headers={"User-Agent": f"ha-deploy/{VERSION}", **headers}, method=method)
    deadline = time.monotonic() + READ_TIMEOUT
    try:
        with _opener.open(req, timeout=TIMEOUT) as r:
            body = b""
            while chunk := r.read1(65536):
                body += chunk
                if len(body) > MAX_BODY or time.monotonic() > deadline:
                    return Reply(0, {}, b"")
            return Reply(r.status, {k.lower(): v for k, v in r.headers.items()}, body)
    except urllib.error.HTTPError as e:
        with e:
            return Reply(e.code, {k.lower(): v for k, v in e.headers.items()}, b"")
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return Reply(0, {}, b"")


Fetch = Callable[[str, str, "dict[str, str]"], Reply]


# ---------------------------------------------------------------- the registries

def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _digest(v) -> str | None:
    return v if isinstance(v, str) and DIGEST_RE.match(v) else None


def _num(v) -> float | None:
    return float(v) if type(v) in (int, float) else None


def _json(body: bytes) -> dict:
    try:
        return _dict(json.loads(body))
    except ValueError:
        return {}


class Upstream:
    """What the registries say, for one poll run. `cache` is this module's slice of poll.json and is updated
    in place. A pull token is kept for the run only. With `fresh` the first question about an image goes to the
    registry however new the cached answer is, but never to a registry that is in a wait."""

    def __init__(self, cache: dict, now: Callable[[], float], fetch: Fetch = http_fetch, fresh: bool = False):
        for part in ("images", "hosts"):
            if not isinstance(cache.get(part), dict):
                cache[part] = {}
        self.images, self.hosts = cache["images"], cache["hosts"]
        self.now, self.fetch = now, fetch
        self.tokens: dict[tuple[str, str], str] = {}
        self.fresh, self.asked = fresh, set()

    def waits(self) -> dict[str, tuple[float, str]]:
        """The registries that are not asked for now: {host: (until when, why)}."""
        return {host: (_num(_dict(h).get("until")), why) for host, h in sorted(self.hosts.items())
                if (why := self._waiting(host))}

    def forget_others(self, keys: set[str]) -> None:
        """Drop the answers about images that no project uses any more."""
        for key in set(self.images) - keys:
            del self.images[key]

    def expire(self, keys: set[str]) -> None:
        """Ask about these images again, however fresh the answers are."""
        for key in keys & set(self.images):
            if isinstance(self.images[key], dict):
                self.images[key]["at"] = 0

    # -- waiting
    def answered(self, host: str) -> None:
        """All that was asked about an image was answered, so the next failure is a first one. An answer out of
        the cache says nothing about a registry that is in a wait, and does not end it."""
        if not self._waiting(host):
            self.hosts.pop(host, None)

    def _waiting(self, host: str) -> str | None:
        h = _dict(self.hosts.get(host))
        until = _num(h.get("until"))
        if until is None or not 0 < until - self.now() <= LIMITED_MAX:
            return None
        return str(h.get("reason"))[:150]

    def _back_off(self, host: str, r: Reply) -> NoAnswer:
        fails = min(int(_num(_dict(self.hosts.get(host)).get("fails")) or 0) + 1, 20)
        if r.status == 429:
            asked = r.headers.get("retry-after", "")
            wait = max(LIMITED * 2 ** (fails - 1), int(asked) if asked.isdecimal() and len(asked) < 10 else 0)
            wait, reason = min(wait, LIMITED_MAX), f"{host} limits the number of requests (HTTP 429)"
        else:
            wait = min(RETRY * 2 ** (fails - 1), RETRY_MAX)
            reason = f"{host} answered HTTP {r.status}" if r.status not in (0, 200) else f"no usable answer from {host}"
        self.hosts[host] = {"until": self.now() + wait, "fails": fails, "reason": reason}
        log.info("%s; not asked again for %d s", reason, wait)
        return NoAnswer(reason)

    # -- requests
    def _token(self, ref: Ref, reg: Registry) -> str:
        known = self.tokens.get((ref.registry, ref.repo))
        if known:
            return known
        query = urllib.parse.urlencode({"service": reg.service, "scope": f"repository:{ref.repo}:pull"})
        r = self.fetch("GET", f"{reg.token}?{query}", {"Accept": "application/json"})
        if r.status in (401, 403, 404):
            raise Refused(f"{ref.registry} gives no anonymous access to {ref.repo} (it is private, or not there)")
        data = _json(r.body)
        token = data.get("token") or data.get("access_token")
        if r.status != 200 or not isinstance(token, str) or not token.isascii() or not token.isprintable():
            raise self._back_off(ref.registry, r)
        self.tokens[ref.registry, ref.repo] = token
        return token

    def _ask(self, method: str, ref: Ref, what: str) -> Reply:
        reg = REGISTRIES[ref.registry]
        if why := self._waiting(ref.registry):
            raise NoAnswer(why)
        r = self.fetch(method, f"{reg.api}/v2/{ref.repo}/manifests/{what}",
                       {"Accept": ", ".join(INDEX_TYPES + MANIFEST_TYPES), "Authorization": f"Bearer {self._token(ref, reg)}"})
        if r.status == 404:
            raise Refused(f"{ref.registry} has no {ref.repo} {what[:60]}")
        if r.status in (401, 403):
            raise Refused(f"{ref.registry} gives no anonymous access to {ref.repo} (it is private, or not there)")
        if r.status != 200:
            raise self._back_off(ref.registry, r)
        return r

    def tag_digest(self, ref: Ref) -> str:
        """The digest the tag points at now, from an answer of the last hour or a new one (see `fresh`)."""
        if ref.registry not in REGISTRIES:
            raise Refused(f"{ref.registry} is not supported (only Docker Hub and GHCR are)")
        e = _dict(self.images.get(ref.key))
        at = _num(e.get("at"))
        again = self.fresh and ref.key not in self.asked and not self._waiting(ref.registry)
        if again or at is None or not 0 <= self.now() - at < FRESH or not (_digest(e.get("digest")) or e.get("problem")):
            self.asked.add(ref.key)
            e = self._refresh(ref, e)
        if e.get("problem"):
            raise Refused(str(e["problem"])[:150])
        return e["digest"]

    def _refresh(self, ref: Ref, old: dict) -> dict:
        digest, problem = None, None
        try:
            r = self._ask("HEAD", ref, ref.tag)
            digest = _digest(r.headers.get("docker-content-digest"))
            if digest is None:
                raise self._back_off(ref.registry, r)
        except Refused as e:
            problem = str(e)
        platforms = {}
        if digest and digest == old.get("digest"):         # what a digest contains never changes
            platforms = {k: v for k, v in _dict(old.get("platforms")).items() if not _dict(v).get("problem")}
        self.images[ref.key] = {"at": self.now(), "digest": digest, "problem": problem, "platforms": platforms}
        return self.images[ref.key]

    def _document(self, ref: Ref, digest: str) -> dict:
        r = self._ask("GET", ref, digest)
        if f"sha256:{hashlib.sha256(r.body).hexdigest()}" != digest:
            raise self._back_off(ref.registry, r)
        return _json(r.body)

    def contents(self, ref: Ref, digest: str, platform: str) -> tuple[str, str | None]:
        """(the manifest digest, the config digest) of `platform` in what tag_digest answered."""
        known = _dict(self.images[ref.key]).setdefault("platforms", {})
        e = _dict(known.get(platform))
        if not (_digest(e.get("manifest")) or e.get("problem")):
            e = {"manifest": None, "config": None, "problem": None}
            try:
                manifest, doc = digest, self._document(ref, digest)
                if isinstance(doc.get("manifests"), list):
                    manifest = _pick(doc["manifests"], platform)
                    if manifest is None:
                        raise Refused(f"the tag has no image for {platform}")
                    doc = self._document(ref, manifest)
                e.update(manifest=manifest, config=_digest(_dict(doc.get("config")).get("digest")))
            except Refused as why:
                e["problem"] = str(why)
            known[platform] = e
        if e.get("problem"):
            raise Refused(str(e["problem"])[:150])
        return e["manifest"], _digest(e.get("config"))


def _pick(manifests: list, platform: str) -> str | None:
    """The digest of the entry of an image index for `platform` (os/architecture[/variant])."""
    system, arch, variant = (platform.split("/") + [""])[:3]
    found = []
    for m in manifests:
        p = _dict(_dict(m).get("platform"))
        if p.get("os") == system and p.get("architecture") == arch and _digest(m.get("digest")):
            found.append((p.get("variant") or "", m["digest"]))
    exact = [d for v, d in found if v == variant]
    if exact:
        return exact[0]
    return found[0][1] if len(found) == 1 else None         # one side leaves the variant out (arm64, v8)


def host() -> str:
    """The platform of this machine, for an image that does not say its own."""
    machine = host_platform.machine()
    return f"linux/{MACHINES.get(machine, machine)}"


# ---------------------------------------------------------------- what runs

def inspect(p: Project) -> dict:
    """What the root helper says about `p`: its `services`, `blocked`, and `upgrade` (hadeploy/rootcompose.py)."""
    try:
        r = subprocess.run([jobs.DOAS, "-n", ROOT_HELPER, "compose-inspect", p.id], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=INSPECT_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise ComposeError(f"the root helper did not answer within {INSPECT_TIMEOUT} s") from None
    except OSError as e:
        raise ComposeError(f"cannot run {jobs.DOAS}: {e.strerror or e}") from None
    if r.returncode != 0:
        said = [ln for ln in r.stderr.decode("utf-8", "replace").splitlines() if ln.startswith("ha-deploy-root: ")]
        if said:
            raise ComposeError(_line(said[-1].removeprefix("ha-deploy-root: ")))
        raise ComposeError("doas does not allow compose-inspect for this project; run rc-service ha-deploy reload")
    doc = _json(r.stdout[:MAX_INSPECT])
    services = doc.get("services")
    if not isinstance(services, list) or not services or not all(isinstance(s, dict) for s in services):
        raise ComposeError("the root helper gave no usable answer")
    return {"services": services, "blocked": doc.get("blocked"), "upgrade": doc.get("upgrade")}


class Probe:
    """What a look at a project reads outside this process. Tests pass a fake with the same methods."""

    def inspect(self, p: Project) -> dict:
        return inspect(p)

    def health(self, url: str) -> int | None:
        return jobs.probe(url)

    def fetch(self, method: str, url: str, headers: dict[str, str]) -> Reply:
        return http_fetch(method, url, headers)


# ---------------------------------------------------------------- the judgement

def _line(text: str, limit: int = 200) -> str:
    return " ".join(jobs.printable(text).split())[:limit] or "no detail"


def _shown(image: dict | None, available: str | None = None) -> str | None:
    """The digest to report for an image: one it was pulled by, and of several the one the tag has now."""
    digests = _dict(image).get("digests") or []
    return available if available in digests else digests[0] if digests else None


def judge(svc: dict, up: Upstream) -> dict:
    """One entry of the state file's `services`, from one service of compose-inspect."""
    ref, installed, container = imageref.parse(svc.get("image")), svc.get("installed"), _dict(svc.get("container"))
    state, reason, available = "unknown", None, None
    if ref is None:
        reason = "the service has no image: in the compose file, it is built on this host"
    elif ref.digest:
        state = "pinned"
        if installed and ref.digest not in (*installed["digests"], installed["id"], installed["manifest"]):
            reason = "the container does not run the pinned image; it was not recreated since the file changed"
    else:
        try:
            available = up.tag_digest(ref)
            state, reason = _compare(ref, available, installed, up)
        except NoAnswer as e:
            reason = _line(str(e))
        except Refused as e:
            reason = _line(str(e))
            up.answered(ref.registry)
        else:
            up.answered(ref.registry)
    shown = _shown(installed, available) or (available if state == "current" else None)
    return {"name": svc.get("name"), "image": svc.get("image"), "state": state, "reason": reason,
            "note": VERSION_NOTE if ref and not ref.digest and ref.version_tag else None,
            "installed": shown, "local": _shown(svc.get("local"), available),
            "available": available, "container": container.get("state"), "health": container.get("health"),
            "edited": svc.get("edited")}


def _compare(ref: Ref, available: str, installed: dict | None, up: Upstream) -> tuple[str, str | None]:
    if not installed:
        return "unknown", "there is no container to compare with"
    own = {installed["id"], installed["manifest"], *installed["digests"]} - {None}
    if available in own:
        return "current", None
    if own & set(up.contents(ref, available, installed["platform"] or host())):
        return "current", None                       # the tag moved for other platforms only
    if not installed["digests"]:
        return "unknown", "the installed image was not pulled from this repository, so it cannot be compared"
    return "behind", None


def project_state(services: list[dict]) -> str:
    states = {s["state"] for s in services}
    for state in ("behind", "unknown"):
        if state in states:
            return state
    return "pinned" if states == {"pinned"} else "current" if states else "unknown"


def project_status(services: list[dict]) -> str:
    """`stopped` when any service does not run, else `unhealthy` when any is, or keeps restarting."""
    if any(s["container"] not in ("running", "restarting") for s in services):
        return "stopped"
    if any(s["container"] == "restarting" or s["health"] == "unhealthy" for s in services):
        return "unhealthy"
    return "running"


def look(p: Project, up: Upstream, probe) -> dict:
    """The `compose` section of the state file for `p` as things are now, without `checked_at`. A project
    that cannot be inspected gets `error` and no services. The caller still wraps it."""
    out = {"schema": status.COMPOSE_SCHEMA, "status": None, "image_state": "unknown", "error": None,
           "health": None, "healthy": None, "blocked": None, "unfinished": None, "services": []}
    if p.health:
        code = probe.health(p.health)
        out["health"] = code if code is not None else "no answer"
        out["healthy"] = code is not None and jobs.healthy(p.health, code)
    try:
        if p.refused:
            raise ComposeError(_line(p.refused))
        doc = probe.inspect(p)
        out["services"] = [judge(s, up) for s in doc["services"]]
    except ComposeError as e:
        out["error"] = str(e)
        return out
    out["status"], out["image_state"] = project_status(out["services"]), project_state(out["services"])
    out["blocked"] = _line(doc["blocked"], BLOCKED_MAX) if doc.get("blocked") else None
    out["unfinished"] = (doc.get("upgrade") or {}).get("open")
    bad = jobs.StateStore(p).load().get("image_bad")
    for s in out["services"]:
        if s["available"] and s["available"] in (_dict(bad).get(s["image"]) or []):
            s["note"] = BAD_NOTE
    return out


# ---------------------------------------------------------------- what Home Assistant is told

def short(digest: str | None) -> str | None:
    """`sha256:` and 12 digits. The prefix stays: Home Assistant compares two versions, and bare hexadecimal
    can look like a version number (`1234567a8901`), which could make a new image the older one."""
    return digest[:19] if digest else None


def versions(section: dict) -> tuple[str | None, str | None]:
    """(installed_version, latest_version) of the update entity: the first service that is behind speaks
    for the project, else the first one. Without an update both are the same, although the tag may have a new
    digest that changes nothing here. There is no latest version when the state is unknown."""
    services = section["services"]
    for s in services:
        if s["state"] == "behind":
            return short(s["installed"]), short(s["available"])
    installed = next((short(s["installed"]) for s in services if s["installed"]), None)
    return installed, installed if section["image_state"] in ("current", "pinned") else None


def snapshot(p: Project) -> dict:
    """The retained state of `p`, from the state file (no network, no container engine). Home Assistant drops
    an attribute with the name `state`, so there is none at this level."""
    st = status.read(p)
    c = st["compose"] or {"status": None, "image_state": "unknown", "error": None, "health": None, "healthy": None,
                          "blocked": None, "unfinished": None, "services": []}
    installed, latest = versions(c)
    last = jobs.StateStore(p).load().get("last")
    return {"mode": "compose", "title": p.name, "status": c["status"], "image_state": c["image_state"],
            "installed_version": installed, "latest_version": latest, "health": c["health"],
            "healthy": c["healthy"], "error": c["error"], "blocked": c["blocked"], "unfinished": c["unfinished"],
            "services": c["services"], "auto": p.auto, "in_progress": False, "result": st["result"],
            "result_at": st["result_at"], "failed_step": st["failed_step"], "hold": st["hold"],
            "job": job_facts(last) if isinstance(last, dict) else None, "rejected": None}


JOB_FACTS = ("action", "status", "request_id", "started", "finished", "error", "logfile")


def job_facts(record: dict) -> dict:
    """What is published of a job. `status` at the top level is the containers', so a job has its own place."""
    return {k: record.get(k) for k in JOB_FACTS}


def offer(p: Project) -> str | None:
    """Names the update that Home Assistant's Install button is for, or None when there is none. Home Assistant
    sends a fixed text for that button and cannot put the time in it, so the command carries this instead: it
    changes with the images that are available and with every upgrade, and is good for one."""
    st = status.read(p)
    waiting = [[s["image"], s["available"]] for s in (st["compose"] or {"services": []})["services"] if s["state"] == "behind"]
    if not waiting:
        return None
    return hashlib.sha256(json.dumps([p.id, sorted(waiting), st["result_at"]]).encode()).hexdigest()[:32]
