"""Container image references, as a compose file writes them: `nginx`, `example/app:1.2`,
`ghcr.io/example/app:latest`, `ghcr.io/example/app@sha256:...`. Pure text, no network."""
from __future__ import annotations

import re
from dataclasses import dataclass

DOCKER_HUB = "docker.io"
MAX_REF = 512
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}\Z")
_REGISTRY_RE = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?|\[[0-9a-fA-F:]+\])(?::[0-9]{1,5})?\Z")
_REPO_RE = re.compile(r"^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*\Z")
_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z")
_VERSION_RE = re.compile(r"^v?[0-9]+(?:\.[0-9]+)*(?:[-_+.].*)?\Z")


@dataclass(frozen=True)
class Ref:
    registry: str                  # "docker.io" when the reference names none
    repo: str                      # "library/nginx" for Docker's own `nginx`
    tag: str                       # "latest" when the reference has neither a tag nor a digest, "" with only a digest
    digest: str | None = None      # set when the reference is pinned

    @property
    def key(self) -> str:
        return f"{self.registry}/{self.repo}:{self.tag}"

    @property
    def version_tag(self) -> bool:
        """Whether the tag looks like a version (1, 1.2.3, v2.0-alpine), not a name such as latest."""
        return bool(_VERSION_RE.match(self.tag))


def parse(text: str | None) -> Ref | None:
    """The reference with Docker's own defaults filled in, or None when it is not a valid one."""
    if not isinstance(text, str) or not text or len(text) > MAX_REF:
        return None
    rest, _, digest = text.partition("@")
    if "@" in text and not DIGEST_RE.match(digest):
        return None
    first, slash, path = rest.partition("/")
    if slash and ("." in first or ":" in first or first == "localhost"):
        registry, rest = first.lower(), path
    else:
        registry = DOCKER_HUB
    if registry == "index.docker.io":
        registry = DOCKER_HUB
    repo, colon, tag = rest.partition(":")
    if registry == DOCKER_HUB and "/" not in repo:
        repo = f"library/{repo}"
    if not _REGISTRY_RE.match(registry) or not _REPO_RE.match(repo) or (colon and not _TAG_RE.match(tag)):
        return None
    return Ref(registry, repo, tag or ("" if digest else "latest"), digest or None)
