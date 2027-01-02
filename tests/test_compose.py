"""Compose projects: the registry line, the root verb (hadeploy/rootcompose.py) against a fake `docker`, the
registry client (hadeploy/compose.py) against a fake registry server on the loopback, and what the poll, Home
Assistant, and the command line say. Nothing here reaches the network or a container engine."""
import dataclasses
import hashlib
import http.server
import json
import os
import re
import sys
import threading
import time
import types
import urllib.parse

import pytest

from hadeploy import (cli, compose, discovery, github, imageref, jobs, listener, notify, poll, registry, rootcompose,
                      rootctl, rootrel, status)
from hadeploy.poll import Event
from hadeploy.validate import Rejection, validate, validate_hold

T0 = 1_796_292_000.0                     # 2026-12-03T10:00:00Z
HOUR, DAY = 3600.0, 86400.0
LINE = 'sample name="Sample" mode=compose compose=/opt/sample/compose.yaml'
RELEASE = ('app name="App" mode=release repo=example/app src=/srv/apps/app dest=/opt/app '
           'service=app user=app health=http://127.0.0.1:8900/healthz')
RECIPE = 'plain name=Plain src=/srv/apps/p recipe=copy files=a service=p dest=/opt/p'
GHCR, HUB = "ghcr.io/example/app:latest", "nginx:1.27"


def d(text):
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


# ---------------------------------------------------------------- image references

@pytest.mark.parametrize("text, registry_, repo, tag, digest", [
    ("nginx", "docker.io", "library/nginx", "latest", None),
    ("example/app:1.2", "docker.io", "example/app", "1.2", None),
    ("docker.io/nginx", "docker.io", "library/nginx", "latest", None),
    ("index.docker.io/library/nginx:1", "docker.io", "library/nginx", "1", None),
    ("ghcr.io/example/app", "ghcr.io", "example/app", "latest", None),
    ("ghcr.io/example/deep/app:v1", "ghcr.io", "example/deep/app", "v1", None),
    ("registry.example.com:5000/app:x", "registry.example.com:5000", "app", "x", None),
    ("localhost/app", "localhost", "app", "latest", None),
    (f"ghcr.io/example/app@{d('x')}", "ghcr.io", "example/app", "", d("x")),
    (f"ghcr.io/example/app:1.2@{d('x')}", "ghcr.io", "example/app", "1.2", d("x")),
])
def test_references_get_dockers_defaults(text, registry_, repo, tag, digest):
    assert imageref.parse(text) == imageref.Ref(registry_, repo, tag, digest)


@pytest.mark.parametrize("text", [None, "", 5, "App", "app:", "app:a b", "app@sha256:12", "app@", "a//b", "../x",
                                  "ghcr.io/", "-x", "x" * 600, "app\n", "http://ghcr.io/example/app"])
def test_what_is_not_a_reference_is_refused(text):
    assert imageref.parse(text) is None


@pytest.mark.parametrize("tag, version", [("1", True), ("1.2.3", True), ("v2.0-alpine", True), ("latest", False),
                                          ("stable", False), ("main", False), ("alpine3.20", False)])
def test_version_tags(tag, version):
    assert imageref.parse(f"nginx:{tag}").version_tag is version


# ---------------------------------------------------------------- the registry line

def test_a_compose_line():
    p = registry.parse_line(LINE + " health=http://127.0.0.1:8900/healthz services=app,db", 1)
    assert (p.mode, p.recipe, p.compose, p.compose_services) == (
        "compose", "compose", "/opt/sample/compose.yaml", ("app", "db"))
    assert p.health == "http://127.0.0.1:8900/healthz" and p.refused is None
    assert (p.src, p.dest, p.services, p.runs_code) == ("", "", (), False)      # nothing for rc-service or git
    assert registry.parse_line(LINE, 1).compose_services == ()
    assert [registry.parse_line(LINE + a, 1).auto for a in ("", " auto=no", " auto=yes")] == [False, False, True]


@pytest.mark.parametrize("key", ["src=/srv/apps/x", "recipe=copy", "service=x", "dest=/opt/x", "files=a", "branch=main",
                                 "db_dir=/var/lib/x", "venv=/opt/x/venv", "test=true", "ssh_key=/etc/ha-deploy/keys/x",
                                 "guard=x", "noship=x", "repo=example/x", "user=x", "data=/var/lib/x", "checks=x",
                                 "manifest=deploy/app.toml"])
def test_compose_mode_refuses_the_keys_of_the_other_modes(key):
    with pytest.raises(registry.RegistryError, match=f"{key.split('=')[0]}= is not allowed with mode=compose"):
        registry.parse_line(f"{LINE} {key}", 1)


def test_the_test_above_covers_every_key():
    keys = {m.split("=")[0] for m in test_compose_mode_refuses_the_keys_of_the_other_modes.pytestmark[0].args[1]}
    assert keys == registry.KNOWN_KEYS - set(registry.COMPOSE_KEYS)


@pytest.mark.parametrize("line", [RELEASE, RECIPE])
@pytest.mark.parametrize("key", ["compose=/opt/x/compose.yaml", "services=app", "auto=yes"])
def test_the_other_modes_refuse_the_compose_keys(line, key):
    with pytest.raises(registry.RegistryError, match="only allowed with mode=compose"):
        registry.parse_line(f"{line} {key}", 1)


@pytest.mark.parametrize("bad, why", [
    ("sample name=S mode=compose", "missing compose="),
    ("sample mode=compose compose=/opt/x/compose.yaml", "missing name="),
    ("sample name=S mode=compose compose=opt/compose.yaml", "absolute"),
    ("sample name=S mode=compose compose=/opt/../etc/compose.yaml", "normalised"),
    ("sample name=S mode=compose compose=/opt/x/", "yaml"),
    ("sample name=S mode=compose compose=/etc/shadow", "yaml"),
    (LINE + " health=http://192.0.2.10:8900/", "loopback"),
    (LINE + " health=http://127.0.0.1.example.com/", "loopback"),
    (LINE + " health=http://127.0.0.1@example.com/", "loopback"),
    (LINE + " services=", "bad service name"),
    (LINE + " services=app,,db", "bad service name"),
    (LINE + " services=--all", "bad service name"),
    (LINE + " services=app,app", "twice"),
    (LINE + " auto=true", "auto must be yes or no"),
    (LINE + " auto=", "auto must be yes or no"),
])
def test_bad_compose_lines(bad, why):
    with pytest.raises(registry.RegistryError, match=why):
        registry.parse_line(bad, 1)


def test_two_projects_cannot_share_a_compose_file():
    with pytest.raises(registry.RegistryError, match="compose /opt/sample/compose.yaml already used by sample"):
        registry.parse(LINE + "\n" + LINE.replace("sample ", "other ", 1))


# ---------------------------------------------------------------- the compose file's owner and mode

@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "ROOT_UID", os.getuid())
    folder = tmp_path / "opt" / "sample"
    folder.mkdir(parents=True)
    for f in (tmp_path, tmp_path / "opt", folder):
        f.chmod(0o755)
    f = folder / "compose.yaml"
    f.write_text("services: {}\n")
    f.chmod(0o644)
    return f


def test_a_compose_file_of_roots_own_is_accepted(files):
    assert registry.compose_problem(str(files), strict=True) is None
    (files.parent / ".env").write_text("TAG=1\n")
    (files.parent / ".env").chmod(0o600)
    assert registry.compose_problem(str(files), strict=True) is None


@pytest.mark.parametrize("what, mode", [("compose.yaml", 0o664), ("compose.yaml", 0o646), (".", 0o775), (".", 0o1777),
                                        ("..", 0o775), (".env", 0o666)])
def test_what_others_can_write_is_refused_with_path_and_mode(files, what, mode):
    path = files.parent / what
    if what == ".env":
        path.write_text("TAG=1\n")
    path.chmod(mode)
    why = registry.compose_problem(str(files))
    assert os.path.normpath(path) in why and f"mode {mode:04o}" in why and "must belong to root" in why


def test_a_compose_file_of_another_user_is_refused(files, monkeypatch):
    real = os.lstat

    def lstat(path, **kw):
        st = real(path, **kw)
        return types.SimpleNamespace(st_mode=st.st_mode, st_uid=1234 if path == str(files) else st.st_uid)
    monkeypatch.setattr(registry.os, "lstat", lstat)
    assert f"{files} is owned by uid 1234 with mode 0644" in registry.compose_problem(str(files))


def test_links_and_missing_files_are_refused(files):
    link = files.parent / "link.yaml"
    link.symlink_to(files)
    assert "not a regular file" in registry.compose_problem(str(link))
    folder = files.parent.parent / "linked"
    folder.symlink_to(files.parent)
    assert "not a directory" in registry.compose_problem(str(folder / "compose.yaml"))
    (files.parent / ".env").symlink_to("/tmp/x")
    assert "not a regular file" in registry.compose_problem(str(files))
    assert "does not exist" in registry.compose_problem(str(files.parent / "other.yaml"))


def test_what_deploy_cannot_look_at_is_left_to_root(files, monkeypatch):
    def lstat(path, **_kw):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(registry.os, "lstat", lstat)
    assert registry.compose_problem(str(files)) is None
    assert "Permission denied" in registry.compose_problem(str(files), strict=True)


def test_load_refuses_the_unsafe_project_and_keeps_the_others(files, tmp_path):
    conf = tmp_path / "projects.conf"
    conf.write_text(f"sample name=S mode=compose compose={files}\n{RECIPE}\n")
    assert registry.load(str(conf))["sample"].refused is None
    files.chmod(0o666)
    projects = registry.load(str(conf))
    assert "0666" in projects["sample"].refused and str(files) in projects["sample"].refused
    assert projects["plain"].refused is None


# ---------------------------------------------------------------- the root verb, with a fake docker

DOCKER = '''#!{python} -I
import json, os, sys
here = {here!r}
args = sys.argv[1:]
with open(here + "/calls", "a") as f:
    f.write(json.dumps({{"args": args, "cwd": os.getcwd(), "env": sorted(os.environ)}}) + "\\n")
w = json.load(open(here + "/world.json"))
print("SECRET on stderr", file=sys.stderr)
if args[0] == "compose":
    exec(w.get("compose_does", ""))
    print(json.dumps(w["config"]))
elif args[0] == "ps":
    if w.get("engine_down"): sys.exit(1)
    print("\\n".join(c["Id"] for c in w["containers"]))
elif args[0] == "inspect":
    print(json.dumps([c for c in w["containers"] if c["Id"] in args]))
elif args[:2] == ["image", "inspect"]:
    got = [i for i in w["images"] if args[2] in [i["Id"], *i["RepoTags"]]]
    print(json.dumps(got))
    sys.exit(0 if got else 1)
else:
    sys.exit(9)
'''


def image(id_, *digests, tags=(), **kw):
    return {"Id": d(id_), "RepoTags": list(tags), "RepoDigests": list(digests), "Architecture": "amd64", "Os": "linux",
            "Config": {"Env": ["PASSWORD=hunter2"]}, **kw}


def container(n, service, img, state="running", health=None, **kw):
    st = {"Status": state, **({"Health": {"Status": health, "Log": [{"Output": "hunter2"}]}} if health else {})}
    return {"Id": f"{n:064x}", "Image": d(img), "State": st,
            "Config": {"Env": ["PASSWORD=hunter2"], "Labels": {"com.docker.compose.service": service}}, **kw}


@pytest.fixture
def root(files, tmp_path, monkeypatch):
    w = types.SimpleNamespace(file=files, conf=tmp_path / "projects.conf", tmp=tmp_path)
    here = tmp_path / "fake"
    here.mkdir()
    (here / "docker").write_text(DOCKER.format(python=sys.executable, here=str(here)))
    (here / "docker").chmod(0o755)
    monkeypatch.setattr(rootcompose, "DOCKER", str(here / "docker"))
    monkeypatch.setattr(rootrel, "REGISTRY", str(w.conf))
    w.conf.write_text(f"sample name=S mode=compose compose={files}\n{RECIPE}\n")
    w.world = {
        "config": {"name": "sample", "volumes": {"hunter2": {}}, "services": {
            "app": {"image": GHCR, "environment": {"PASSWORD": "hunter2"}, "command": ["hunter2"]},
            "web": {"image": HUB}}},
        "containers": [container(1, "app", "app-old", health="healthy"), container(2, "web", "web")],
        "images": [image("app-old", f"ghcr.io/example/app@{d('old')}"),
                   image("app-new", f"ghcr.io/example/app@{d('new')}", tags=[GHCR]),
                   image("web", f"nginx@{d('w')}", f"mirror.example.com/nginx@{d('other')}", tags=[HUB], Variant="v8",
                         Architecture="arm64")]}
    monkeypatch.setattr(rootcompose, "COMPOSE_DIR", str(tmp_path / "compose-state"))
    for c in w.world["containers"]:
        c["Config"]["Labels"].update({"com.docker.compose.project.config_files": str(files),
                                      "com.docker.compose.project.working_dir": str(files.parent)})

    def run(pid="sample"):
        (here / "world.json").write_text(json.dumps(w.world))
        return rootcompose.inspect(pid)
    w.run = run
    w.calls = lambda: [json.loads(ln) for ln in (here / "calls").read_text().splitlines()]
    return w


def test_inspect_prints_the_document_and_nothing_else(root, capfd):
    assert root.run() == 0
    out, err = capfd.readouterr()
    assert json.loads(out) == {"schema": 1, "id": "sample", "blocked": None, "upgrade": None, "services": [
        {"name": "app", "image": GHCR, "edited": None, "container": {"state": "running", "health": "healthy", "restarts": 0},
         "installed": {"id": d("app-old"), "digests": [d("old")], "manifest": None, "platform": "linux/amd64"},
         "local": {"id": d("app-new"), "digests": [d("new")], "manifest": None, "platform": "linux/amd64"}},
        {"name": "web", "image": HUB, "edited": None, "container": {"state": "running", "health": None, "restarts": 0},
         "installed": {"id": d("web"), "digests": [d("w")], "manifest": None, "platform": "linux/arm64/v8"},
         "local": {"id": d("web"), "digests": [d("w")], "manifest": None, "platform": "linux/arm64/v8"}}]}
    assert "hunter2" not in out and err == ""


def test_inspect_only_reads_with_fixed_arguments(root, capfd):
    root.run()
    calls = root.calls()
    assert [c["args"][:2] for c in calls] == [["compose", "-f"], ["ps", "-a"], ["inspect", "--type"],
                                              *[["image", "inspect"]] * 4]
    assert calls[0]["args"] == ["compose", "-f", str(root.file), "config", "--format", "json"]
    assert "label=com.docker.compose.project=sample" in calls[1]["args"]
    assert "label=com.docker.compose.oneoff=False" in calls[1]["args"]
    for c in calls:
        assert c["cwd"] == str(root.file.parent)
        assert set(c["env"]) <= {"PATH", "HOME", "LANG", "LC_CTYPE", "PWD"}


def test_the_manifest_digest_comes_from_the_containerd_store(root, capfd):
    root.world["containers"][0]["ImageManifestDescriptor"] = {"digest": d("amd64 manifest")}
    root.run()
    assert json.loads(capfd.readouterr().out)["services"][0]["installed"]["manifest"] == d("amd64 manifest")


def test_services_without_container_image_or_build(root, capfd):
    root.world["containers"] = [container(1, "app", "gone", state="exited")]
    root.world["config"]["services"]["built"] = {"build": {"context": "."}}
    root.run()
    app, built, web = json.loads(capfd.readouterr().out)["services"]
    assert app["container"] == {"state": "exited", "health": None, "restarts": 0}
    assert app["installed"] == {"id": d("gone"), "digests": [], "manifest": None, "platform": None}
    assert built == {"name": "built", "image": None, "edited": None, "container": None, "installed": None, "local": None}
    assert web["container"] is None and web["installed"] is None and web["local"]["id"] == d("web")


def test_the_worst_container_speaks_for_a_service(root, capfd):
    root.world["containers"] = [container(1, "app", "app-new"), container(2, "app", "app-old", health="unhealthy"),
                                container(3, "app", "app-new", health="healthy")]
    root.run()
    app = json.loads(capfd.readouterr().out)["services"][0]
    assert app["container"]["health"] == "unhealthy" and app["installed"]["id"] == d("app-old")


def test_services_picks_what_is_looked_at(root, capfd):
    root.conf.write_text(f"sample name=S mode=compose compose={root.file} services=web\n")
    root.run()
    assert [s["name"] for s in json.loads(capfd.readouterr().out)["services"]] == ["web"]
    root.conf.write_text(f"sample name=S mode=compose compose={root.file} services=web,off\n")
    with pytest.raises(rootrel.RelError, match="'off', which is not an active service"):
        root.run()


def test_the_verb_checks_the_file_on_every_call(root):
    root.run()
    n = len(root.calls())
    root.file.chmod(0o666)
    with pytest.raises(rootrel.RelError, match="mode 0666"):
        root.run()
    assert len(root.calls()) == n                       # docker was not even started


def test_the_verb_takes_only_registered_compose_projects(root):
    for pid in ("nope", "plain"):
        with pytest.raises(rootrel.RelError, match="not a registered compose project"):
            root.run(pid)


@pytest.mark.parametrize("change, why", [
    ({"engine_down": True}, "docker ps exited 1"),
    ({"compose_does": "sys.exit(15)"}, "docker compose config exited 15"),
    ({"compose_does": "print('hunter2'); sys.exit(0)"}, "did not print JSON"),
    ({"compose_does": "print('x' * 9000000)"}, "printed more than"),
    ({"config": {"name": "sample", "services": {}}}, "must have 1 to 50 services"),
    ({"config": {"name": "--help", "services": {"a": {}}}}, "no usable project name"),
    ({"config": {"name": "sample", "services": {"a": {"image": "--config=/x"}}}}, "not a valid reference"),
    ({"config": {"name": "sample", "services": {f"s{i}": {} for i in range(51)}}}, "must have 1 to 50 services"),
])
def test_a_failing_engine_is_named_without_its_output(root, change, why):
    root.world.update(change)
    with pytest.raises(rootrel.RelError, match=why) as e:
        root.run()
    assert "hunter2" not in str(e.value) and "SECRET" not in str(e.value)


@pytest.mark.parametrize("hang", ["import time; time.sleep(60)",
                                  "import subprocess; subprocess.Popen(['sleep', '60']); sys.exit(0)"])
def test_a_hanging_engine_is_stopped(root, monkeypatch, hang):
    monkeypatch.setattr(rootcompose, "COMMAND_TIMEOUT", 0.7)
    root.world["compose_does"] = hang
    t = time.monotonic()
    with pytest.raises(rootrel.RelError, match="did not finish within"):
        root.run()
    assert time.monotonic() - t < 10


def test_the_answer_is_capped(root, monkeypatch):
    monkeypatch.setattr(rootcompose, "MAX_DOCUMENT", 100)
    with pytest.raises(rootrel.RelError, match="larger than 100 bytes"):
        root.run()


def test_main_dispatches_the_verb_with_one_id_only(root, monkeypatch, capfd):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    (root.tmp / "fake" / "world.json").write_text(json.dumps(root.world))
    assert rootctl.main(["compose-inspect", "sample"]) == 0
    assert json.loads(capfd.readouterr().out)["id"] == "sample"
    assert rootctl.main(["compose-inspect", "nope"]) == 1
    assert capfd.readouterr().err.startswith("ha-deploy-root: ")
    for argv in (["compose-inspect"], ["compose-inspect", "sample", "x"], ["compose-inspect", "../x"]):
        assert rootctl.main(argv) == 2


def test_doas_rules_for_a_compose_project_are_exact():
    text = rootctl.doas_rules({"sample": registry.parse_line(LINE + " services=app", 1)})
    assert [ln for ln in text.splitlines() if ln.startswith("permit")] == [
        f"permit nopass deploy as root cmd /opt/ha-deploy/bin/ha-deploy-root args {verb} sample"
        for verb in ("compose-inspect", "compose-upgrade", "compose-rollback", "compose-confirm")]


# ---------------------------------------------------------------- a fake registry server

INDEX, MANIFEST = compose.INDEX_TYPES[0], compose.MANIFEST_TYPES[0]


class Server(http.server.ThreadingHTTPServer):
    """Docker Hub and GHCR on one loopback port, as /hub and /ghcr. Tokens and manifests work as there."""
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self.blobs, self.tags, self.log, self.fail, self.private = {}, {}, [], {}, set()

    def handle_error(self, *_a):
        pass                                # a client that gave up on a slow answer

    def put(self, doc):
        body = json.dumps(doc).encode()
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        self.blobs[digest] = body
        return digest

    def manifest(self, config):
        return self.put({"schemaVersion": 2, "mediaType": MANIFEST, "config": {"digest": d(config)}, "layers": []})

    def index(self, **by_arch):
        """arch="config text", with "arm64_v8" for a variant; plus the attestation entry buildx adds."""
        entries = []
        for name, config in by_arch.items():
            arch, _, variant = name.partition("_")
            entries.append({"digest": self.manifest(config), "platform": {
                "os": "linux", "architecture": arch, **({"variant": variant} if variant else {})}})
        entries.append({"digest": d("attestation"), "platform": {"os": "unknown", "architecture": "unknown"}})
        return self.put({"schemaVersion": 2, "mediaType": INDEX, "manifests": entries})

    def asked(self, method=None):
        return [path for m, path in self.log if "/manifests/" in path and method in (None, m)]


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_a):
        pass

    def answer(self, code, body=b"", **headers):
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        s, url = self.server, urllib.parse.urlsplit(self.path)
        s.log.append((self.command, self.path))
        site, rest = url.path.split("/")[1], url.path.split("/", 2)[2]
        kind = "token" if rest == "token" else self.command
        fail = s.fail.get((site, kind)) or s.fail.get((site, "*"))
        if fail == "hang":
            time.sleep(1.5)
            return self.answer(200)
        if fail:
            return self.answer(fail[0], **fail[1])
        if rest == "token":
            q = dict(urllib.parse.parse_qsl(url.query))
            repo = re.fullmatch(r"repository:(.+):pull", q["scope"])[1]
            if q["service"] != {"hub": "registry.docker.io", "ghcr": "ghcr.io"}[site]:
                return self.answer(400)
            if site == "ghcr" and repo in s.private:             # GHCR refuses the token, Docker Hub the manifest
                return self.answer(403)
            return self.answer(200, json.dumps({"token": f"{site}|{repo}"}).encode())
        repo, what = re.fullmatch(r"v2/(.+)/manifests/(.+)", rest).groups()
        if self.headers.get("Authorization") != f"Bearer {site}|{repo}" or repo in s.private:
            return self.answer(401, WWW_Authenticate='Bearer realm="http://192.0.2.1/steal"')
        if INDEX not in self.headers.get("Accept", ""):
            return self.answer(406)
        digest = what if what in s.blobs else s.tags.get(f"{site}/{repo}:{what}")
        if digest not in s.blobs:
            return self.answer(404)
        return self.answer(200, s.blobs[digest], Docker_Content_Digest=digest)

    do_HEAD = do_GET  # noqa: N815


@pytest.fixture
def server(monkeypatch):
    s = Server()
    thread = threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()
    monkeypatch.setattr(compose, "REGISTRIES", {
        "docker.io": compose.Registry(f"{s.url}/hub", f"{s.url}/hub/token", "registry.docker.io"),
        "ghcr.io": compose.Registry(f"{s.url}/ghcr", f"{s.url}/ghcr/token", "ghcr.io")})
    for name in ("http_proxy", "all_proxy", "HTTP_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    yield s
    s.shutdown()
    thread.join()
    s.server_close()


def installed(*digests, id_="installed id", manifest=None, platform="linux/amd64"):
    return {"id": id_ if id_.startswith("sha256:") else d(id_), "digests": list(digests), "manifest": manifest,
            "platform": platform}


def service(image_=GHCR, inst=None, name="app", state="running", health=None, local=None):
    return {"name": name, "image": image_, "container": {"state": state, "health": health} if inst else None,
            "installed": inst, "local": local or inst}


@pytest.fixture
def ask(server):
    """judge() one service with a cache and a clock that last for the test."""
    a = types.SimpleNamespace(cache={}, t=T0)

    def judge(*args, **kw):
        return compose.judge(service(*args, **kw), compose.Upstream(a.cache, lambda: a.t))
    a.judge = judge
    return a


@pytest.mark.parametrize("image_, key, token", [
    ("nginx:1.27", "hub/library/nginx:1.27", "scope=repository%3Alibrary%2Fnginx%3Apull"),
    ("example/app", "hub/example/app:latest", "scope=repository%3Aexample%2Fapp%3Apull"),
    ("ghcr.io/example/app:latest", "ghcr/example/app:latest", "scope=repository%3Aexample%2Fapp%3Apull")])
def test_an_unchanged_tag_costs_a_token_and_a_head(server, ask, image_, key, token):
    server.tags[key] = server.index(amd64="v1")
    s = ask.judge(image_, installed(server.tags[key]))
    assert (s["state"], s["reason"], s["installed"], s["available"]) == (
        "current", None, server.tags[key], server.tags[key])
    assert [m for m, _ in server.log] == ["GET", "HEAD"] and token in server.log[0][1]


def test_a_moved_tag_is_behind(server, ask):
    old = server.index(amd64="v1", arm64="v1a")
    new = server.tags["ghcr/example/app:latest"] = server.index(amd64="v2", arm64="v2a")
    s = ask.judge(GHCR, installed(old, id_=d("v1")))
    assert (s["state"], s["installed"], s["available"], s["reason"]) == ("behind", old, new, None)
    assert len(server.asked("GET")) == 2                # the index, and this platform's manifest


@pytest.mark.parametrize("store", ["classic", "containerd"])
def test_a_tag_that_moved_for_another_platform_only_is_current(server, ask, store):
    old = server.index(amd64="same", arm64="v1")
    new = server.tags["ghcr/example/app:latest"] = server.index(amd64="same", arm64="v2")
    inst = installed(old, id_=d("same")) if store == "classic" else installed(old, id_=old, manifest=server.manifest("same"))
    s = ask.judge(GHCR, inst)
    assert old != new and (s["state"], s["installed"], s["available"]) == ("current", old, new)
    assert ask.judge(GHCR, installed(old, id_=d("v1"), platform="linux/arm64"))["state"] == "behind"


def test_an_image_with_a_single_platform(server, ask):
    old, new = server.manifest("v1"), server.manifest("v2")
    server.tags["ghcr/example/app:latest"] = new
    assert ask.judge(GHCR, installed(old, id_=d("v1")))["state"] == "behind"
    assert len(server.asked("GET")) == 1
    assert ask.judge(GHCR, installed(new, id_=d("v2")))["state"] == "current"


@pytest.mark.parametrize("have, want, found", [
    ({"arm_v6": "6", "arm_v7": "7"}, "linux/arm/v7", True), ({"arm64_v8": "8"}, "linux/arm64", True),
    ({"arm64": "8"}, "linux/arm64/v8", True), ({"arm_v6": "6", "arm_v7": "7"}, "linux/arm", False),
    ({"arm64": "8"}, "linux/amd64", False)])
def test_the_platform_is_picked_from_the_index(server, ask, have, want, found):
    server.tags["ghcr/example/app:latest"] = server.index(**have)
    s = ask.judge(GHCR, installed(d("old"), platform=want))
    assert s["state"] == ("behind" if found else "unknown")
    assert found or s["reason"] == f"the tag has no image for {want}"


def test_the_host_platform_stands_in_for_an_unknown_one(server, ask, monkeypatch):
    monkeypatch.setattr(compose.host_platform, "machine", lambda: "aarch64")
    assert compose.host() == "linux/arm64"
    server.tags["ghcr/example/app:latest"] = server.index(arm64="v1")
    s = ask.judge(GHCR, installed(id_=d("v1"), platform=None))          # the image is gone, its container is not
    assert s["state"] == "current" and s["installed"] == s["available"]


def test_a_pinned_reference_is_never_asked_about(server, ask):
    s = ask.judge(f"ghcr.io/example/app:1.2@{d('x')}", installed(d("x")))
    assert (s["state"], s["reason"], s["note"], s["available"]) == ("pinned", None, None, None)
    assert "not recreated" in ask.judge(f"ghcr.io/example/app@{d('x')}", installed(d("y")))["reason"]
    assert server.log == []


def test_a_version_tag_is_checked_like_any_other_and_says_what_it_does_not_cover(server, ask):
    server.tags["hub/library/nginx:1.27"] = server.index(amd64="v2")
    s = ask.judge(HUB, installed(d("old")))
    assert s["state"] == "behind" and "not a newer version" in s["note"]
    server.tags["ghcr/example/app:latest"] = d("x")
    assert ask.judge(GHCR, installed(d("old")))["note"] is None


@pytest.mark.parametrize("image_", ["quay.io/example/app:1", "registry.example.com:5000/app", "localhost/app"])
def test_another_registry_is_unknown_and_not_asked(server, ask, image_):
    s = ask.judge(image_, installed(d("x")))
    assert s["state"] == "unknown" and "not supported" in s["reason"] and server.log == [] and s["installed"] == d("x")


def test_services_that_cannot_be_compared(server, ask):
    server.tags["ghcr/example/app:latest"] = server.index(amd64="v1")
    assert "built on this host" in ask.judge(None, installed())["reason"]
    s = ask.judge(GHCR, None)
    assert (s["state"], s["container"]) == ("unknown", None) and "no container" in s["reason"]
    s = ask.judge(GHCR, installed())
    assert s["state"] == "unknown" and "not pulled from this repository" in s["reason"] and s["installed"] is None


@pytest.mark.parametrize("image_, key", [(HUB, "library/nginx"), (GHCR, "example/app")])
def test_a_private_image_or_a_missing_tag_is_unknown_for_an_hour(server, ask, image_, key):
    assert "has no" in ask.judge(image_, installed(d("x")))["reason"]
    ask.cache.clear()
    server.private.add(key)
    s = ask.judge(image_, installed(d("x")))
    assert s["state"] == "unknown" and "no anonymous access" in s["reason"]
    n = len(server.log)
    ask.t += HOUR - 1
    assert ask.judge(image_, installed(d("x"))) == s and len(server.log) == n
    ask.t += 2
    ask.judge(image_, installed(d("x")))
    assert len(server.log) > n and ask.cache["hosts"] == {}


def test_an_answer_is_kept_for_an_hour(server, ask):
    old = server.tags["ghcr/example/app:latest"] = server.index(amd64="v1")
    inst = installed(old, id_=d("v1"))
    ask.judge(GHCR, inst)
    new = server.tags["ghcr/example/app:latest"] = server.index(amd64="v2")
    n = len(server.log)
    ask.t += HOUR - 1
    assert ask.judge(GHCR, inst)["state"] == "current" and len(server.log) == n
    ask.t += 1
    assert ask.judge(GHCR, inst)["available"] == new
    assert len(server.asked("GET")) == 2
    for _ in range(3):                      # the same digest again: a HEAD an hour, its contents never again
        ask.t += HOUR
        assert ask.judge(GHCR, inst)["state"] == "behind"
    assert len(server.asked("GET")) == 2 and len(server.asked("HEAD")) == 5
    json.dumps(ask.cache)


@pytest.mark.parametrize("kind", ["token", "HEAD"])
def test_a_429_backs_off_for_the_whole_registry(server, ask, kind):
    digest = server.tags["hub/library/nginx:1.27"] = server.index(amd64="v1")
    server.fail["hub", kind] = (429, {})
    s = ask.judge(HUB, installed(digest))
    assert s["state"] == "unknown" and "429" in s["reason"] and s["available"] is None
    n = len(server.log)
    ask.t += HOUR - 1
    assert "429" in ask.judge("example/other", installed(d("x")))["reason"] and len(server.log) == n
    ask.t += 1
    ask.judge(HUB, installed(digest))                   # again: twice as long now
    n = len(server.log)
    ask.t += 2 * HOUR - 1
    ask.judge(HUB, installed(digest))
    assert len(server.log) == n
    server.fail.clear()
    ask.t += 1
    assert ask.judge(HUB, installed(digest))["state"] == "current" and ask.cache["hosts"] == {}


def test_an_answer_out_of_the_cache_does_not_end_a_wait(server, ask):
    digest = server.tags["ghcr/example/app:latest"] = server.index(amd64="v1")
    ask.judge(GHCR, installed(digest))
    server.fail["ghcr", "*"] = (429, {})
    assert ask.judge("ghcr.io/example/other", installed(d("x")))["state"] == "unknown"
    assert ask.judge(GHCR, installed(digest))["state"] == "current"       # out of the cache
    n = len(server.log)
    assert "429" in ask.judge("ghcr.io/example/other", installed(d("x")))["reason"] and len(server.log) == n


def test_retry_after_is_honoured_up_to_a_day(server, ask):
    for asked, wait in (("7200", 2 * HOUR), ("999999999", DAY), ("10", HOUR), ("Wed, 21 Oct 2026 07:28:00 GMT", HOUR)):
        ask.cache.clear()
        server.fail["ghcr", "HEAD"] = (429, {"Retry_After": asked})
        ask.judge(GHCR, installed(d("x")))
        assert ask.cache["hosts"]["ghcr.io"]["until"] == T0 + wait


def test_a_429_on_the_contents_keeps_the_tag_and_waits(server, ask):
    server.tags["hub/library/nginx:1.27"] = server.index(amd64="v2")
    server.fail["hub", "GET"] = (429, {})
    s = ask.judge(HUB, installed(d("old")))
    assert s["state"] == "unknown" and "429" in s["reason"]
    n = len(server.log)
    ask.t += 300
    assert ask.judge(HUB, installed(d("old")))["state"] == "unknown" and len(server.log) == n


def test_a_timeout_is_unknown_and_costs_one_wait(server, ask, monkeypatch):
    monkeypatch.setattr(compose, "TIMEOUT", 0.3)
    digest = server.tags["ghcr/example/app:latest"] = server.index(amd64="v1")
    assert ask.judge(GHCR, installed(digest))["state"] == "current"
    ask.t += HOUR
    server.fail["ghcr", "*"] = "hang"
    t = time.monotonic()
    for image_ in (GHCR, "ghcr.io/example/other:1", "ghcr.io/example/third:1"):
        s = ask.judge(image_, installed(digest))
        assert s["state"] == "unknown" and "no usable answer from ghcr.io" in s["reason"]      # never current
    assert time.monotonic() - t < 1.4
    server.fail.clear()
    ask.t += 300                                        # the next poll run asks again
    assert ask.judge(GHCR, installed(digest))["state"] == "current"


@pytest.mark.parametrize("fail", [(500, {}), (302, {"Location": "http://192.0.2.1/"}), (200, {}),
                                  (200, {"Docker_Content_Digest": "sha256:short"})])
def test_an_unusable_answer_is_no_answer(server, ask, fail):
    server.fail["ghcr", "HEAD"] = fail
    assert ask.judge(GHCR, installed(d("x")))["state"] == "unknown" and "ghcr.io" in ask.cache["hosts"]


def test_contents_that_do_not_match_their_digest_are_not_believed(server, ask):
    digest = server.tags["ghcr/example/app:latest"] = server.index(amd64="v2")
    server.blobs[digest] = server.blobs[digest].replace(b"linux", b"Linux")
    assert ask.judge(GHCR, installed(d("old")))["state"] == "unknown"


def test_an_answer_that_never_ends_is_dropped(server, monkeypatch):
    digest = server.put({"x": "y" * 5000})
    server.tags["ghcr/example/app:latest"] = digest
    monkeypatch.setattr(compose, "MAX_BODY", 1000)
    headers = {"Authorization": "Bearer ghcr|example/app", "Accept": INDEX}
    assert compose.http_fetch("GET", f"{server.url}/ghcr/v2/example/app/manifests/{digest}", headers).status == 0


@pytest.mark.parametrize("cache", [{"images": 5, "hosts": []}, {"images": {"ghcr.io/example/app:latest": "x"}},
                                   {"images": {"ghcr.io/example/app:latest": {"at": T0, "digest": "x"}}},
                                   {"images": {"ghcr.io/example/app:latest": {"at": T0 + DAY, "digest": d("x")}}},
                                   {"hosts": {"ghcr.io": {"until": T0 + 9 * DAY, "fails": "x"}}}])
def test_a_damaged_cache_is_asked_over(server, ask, cache):
    digest = server.tags["ghcr/example/app:latest"] = server.index(amd64="v1")
    ask.cache.update(cache)
    assert ask.judge(GHCR, installed(digest))["state"] == "current"


# ---------------------------------------------------------------- the project

def entry(state="current", container_="running", health=None, **kw):
    out = {"name": "app", "image": GHCR, "state": state, "reason": None, "note": None, "installed": d("old"),
           "local": d("old"), "available": d("new") if state == "behind" else d("old"), "container": container_,
           "health": health, "edited": False}
    return {**out, **kw}


@pytest.mark.parametrize("states, project", [
    (["current", "behind", "unknown"], "behind"), (["current", "unknown", "pinned"], "unknown"),
    (["pinned", "pinned"], "pinned"), (["pinned", "current"], "current"), ([], "unknown")])
def test_project_state(states, project):
    assert compose.project_state([entry(s) for s in states]) == project


@pytest.mark.parametrize("containers, project", [
    ([("running", None), ("running", "healthy")], "running"), ([("running", "starting")], "running"),
    ([("running", "unhealthy")], "unhealthy"), ([("restarting", None)], "unhealthy"),
    ([("running", "unhealthy"), ("exited", None)], "stopped"), ([(None, None)], "stopped"),
    ([("paused", None)], "stopped")])
def test_project_status(containers, project):
    assert compose.project_status([entry(container_=c, health=h) for c, h in containers]) == project


def test_versions_of_the_update_entity():
    def versions(*services):
        return compose.versions({"services": list(services), "image_state": compose.project_state(list(services))})
    old, new = d("old")[:19], d("new")[:19]
    assert versions(entry(), entry("behind")) == (old, new) and old.startswith("sha256:")
    assert versions(entry(available=d("new"))) == (old, old)        # moved for another platform: no update
    assert versions(entry("pinned", available=None)) == (old, old)
    assert versions(entry("unknown", available=None)) == (old, None)            # never "up to date"
    assert versions() == (None, None)


class Probe(compose.Probe):
    """The root helper and the health URL are fakes; the registries are the fake server."""

    def __init__(self):
        self.services, self.code, self.looked, self.blocked, self.upgrade = {}, 200, [], None, None

    def inspect(self, p):
        self.looked.append(p.id)
        got = self.services[p.id]
        if isinstance(got, Exception):
            raise got
        return {"services": got, "blocked": self.blocked, "upgrade": self.upgrade}

    def health(self, url):
        return self.code


@pytest.fixture
def world(tmp_path, monkeypatch, server):
    w = types.SimpleNamespace(tmp=tmp_path, server=server, probe=Probe(), t=T0, env={})
    monkeypatch.setattr(jobs, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(jobs, "LOG_DIR", str(tmp_path / "log"))
    monkeypatch.setattr(status, "STATUS_DIR", str(tmp_path / "status"))
    w.projects = registry.parse(f"{LINE} health=http://127.0.0.1:8900/healthz")
    w.p = w.projects["sample"]
    w.old = server.index(amd64="v1")
    server.tags["ghcr/example/app:latest"] = w.old
    w.inst = installed(w.old, id_=d("v1"))
    w.probe.services["sample"] = [service(GHCR, w.inst, health="healthy")]

    def nothing(*_a):
        raise AssertionError("a compose project is never deployed")

    def run(**kw):
        return poll.run_once(w.projects, w.env, remote_head=nothing, deploy=nothing, fetch=nothing, now=lambda: w.t,
                             compose_probe=w.probe, **kw)
    w.run = run
    w.section = lambda pid="sample": status.read(w.projects[pid])["compose"]
    w.poll_json = lambda: json.loads((tmp_path / "state" / "poll.json").read_text())

    def move(config="v2"):
        w.new = server.tags["ghcr/example/app:latest"] = server.index(amd64=config)
        w.t += HOUR
    w.move = move
    return w


def test_a_poll_run_records_the_project(world):
    assert world.run() == []
    data = json.loads((world.tmp / "status" / "sample.json").read_text())
    assert data["compose"] == {
        "schema": 1, "status": "running", "image_state": "current", "error": None, "health": 200, "healthy": True,
        "blocked": None, "unfinished": None,
        "services": [{"name": "app", "image": GHCR, "state": "current", "reason": None, "note": None,
                      "installed": world.old, "local": world.old, "available": world.old, "container": "running",
                      "health": "healthy", "edited": None}],
        "checked_at": "2026-12-03T10:00:00Z"}
    assert data["schema"] == 1 and data["running"] is None and data["result"] is None
    assert json.loads((world.tmp / "status" / "heartbeat.json").read_text())["ok"] is True
    assert json.loads((world.tmp / "status" / "registry.json").read_text())["projects"] == [
        {"id": "sample", "name": "Sample", "mode": "compose", "recipe": "compose", "repo": None, "src": None,
         "adopted": None}]
    assert world.poll_json()["compose"]["images"]["ghcr.io/example/app:latest"]["digest"] == world.old


def test_a_new_digest_is_one_event(world):
    world.run()
    world.move()
    events = world.run()
    assert events == [Event("image_available", "sample", {
        "service": "app", "image": GHCR, "installed": world.old[:19], "available": world.new[:19]})]
    first = world.new
    for _ in range(3):
        world.t += HOUR
        assert world.run() == []
    assert world.section()["image_state"] == "behind"
    world.server.tags["ghcr/example/app:latest"] = world.old            # moved back, and forward again
    world.t += HOUR
    assert world.run() == [] and world.section()["image_state"] == "current"
    world.server.tags["ghcr/example/app:latest"] = first
    world.t += HOUR
    assert world.run() == [] and world.section()["image_state"] == "behind"
    world.move("v3")
    assert [e.fields["available"] for e in world.run()] == [world.new[:19]]


def test_two_services_with_one_image_are_one_event(world):
    world.probe.services["sample"].append(service(GHCR, world.inst, name="worker"))
    world.move()
    assert [e.fields["service"] for e in world.run()] == ["app"]


def test_the_event_survives_an_outage_of_the_engine_and_the_registry(world):
    world.move()
    assert len(world.run()) == 1
    good = world.probe.services["sample"]
    world.probe.services["sample"] = compose.ComposeError("docker ps exited 1")
    assert world.run() == []
    world.probe.services["sample"] = good
    world.server.fail["ghcr", "*"] = (503, {})
    world.t += HOUR
    assert world.run() == [] and world.section()["image_state"] == "unknown"
    world.server.fail.clear()
    world.t += HOUR
    assert world.run() == [] and world.section()["image_state"] == "behind"


def test_a_failure_stays_with_its_project(world, caplog):
    world.projects = registry.parse(f"{LINE}\nbad name=Bad mode=compose compose=/opt/bad/compose.yaml\n"
                                    "odd name=Odd mode=compose compose=/opt/odd/compose.yaml\n")
    good = world.probe.services["sample"]
    world.probe.services = {"sample": good, "bad": compose.ComposeError("docker ps exited 1"), "odd": RuntimeError("boom")}
    world.projects = dict(sorted(world.projects.items()))              # the failures come first
    assert world.run() == []
    assert world.probe.looked == ["bad", "odd", "sample"]
    assert world.section("bad")["error"] == "docker ps exited 1" and world.section("bad")["services"] == []
    assert (world.section("bad")["status"], world.section("bad")["image_state"]) == (None, "unknown")
    assert world.section("odd") is None and world.section()["image_state"] == "current"
    hb = json.loads((world.tmp / "status" / "heartbeat.json").read_text())
    assert hb["ok"] is True and hb["problems"] == []


def test_a_refused_project_is_not_inspected(world):
    world.projects = {"sample": dataclasses.replace(world.p, refused="/opt/sample/compose.yaml is owned by uid 7")}
    world.run()
    assert world.probe.looked == [] and world.section()["error"] == "/opt/sample/compose.yaml is owned by uid 7"


def test_a_dry_run_writes_nothing(world):
    world.move()
    assert [e.kind for e in world.run(dry_run=True)] == ["image_available"]
    assert not (world.tmp / "status").exists() and not (world.tmp / "state" / "poll.json").exists()


def test_without_a_probe_compose_projects_are_skipped(world):
    world.probe = None
    assert world.run() == [] and world.section() is None


def test_the_cache_forgets_images_that_are_gone_but_not_during_an_outage(world):
    world.run()
    world.probe.services["sample"] = compose.ComposeError("docker ps exited 1")
    world.run()
    assert list(world.poll_json()["compose"]["images"]) == ["ghcr.io/example/app:latest"]
    world.server.tags["hub/library/nginx:1.27"] = world.old
    world.probe.services["sample"] = [service(HUB, world.inst)]
    world.run()
    assert list(world.poll_json()["compose"]["images"]) == ["docker.io/library/nginx:1.27"]


def test_the_compose_section_is_checked_before_it_is_written(world):
    world.run()
    good = world.section()
    status.write(world.p, compose=None)
    for change in ({"schema": 2}, {"checked_at": "now"}, {"image_state": "great"}, {"status": "ok"}, {"error": "a\nb"},
                   {"health": "x"}, {"healthy": 1}, {"services": None}, {"extra": 1}, {"services": [{}]},
                   {"blocked": "a\nb"}, {"blocked": "x" * 601}, {"unfinished": "pull"},
                   {"services": [{**good["services"][0], "edited": "no"}]},
                   {"services": [{**good["services"][0], "installed": "latest"}]},
                   {"services": [{**good["services"][0], "password": "x"}]}):
        with pytest.raises(ValueError):
            status.write(world.p, compose={**good, **change})
    assert world.section() is None
    with pytest.raises(TypeError):
        status.write(registry.parse_line(RELEASE, 1), compose=good)
    assert "compose" not in status.read(registry.parse_line(RELEASE, 1))


# ---------------------------------------------------------------- the root helper, as deploy sees it

@pytest.mark.parametrize("script, why", [
    ("echo 'ha-deploy-root: docker ps exited 1' >&2; exit 1", "docker ps exited 1"),
    ("echo 'doas: Operation not permitted' >&2; exit 1", "doas does not allow compose-inspect"),
    ("echo nonsense", "no usable answer"), ("echo '{\"services\": []}'", "no usable answer"),
    ("sleep 5", "did not answer within")])
def test_a_failing_root_helper_is_a_reason(tmp_path, monkeypatch, script, why):
    doas = tmp_path / "doas"
    doas.write_text(f"#!/bin/sh\n{script}\n")
    doas.chmod(0o755)
    monkeypatch.setattr(jobs, "DOAS", str(doas))
    monkeypatch.setattr(compose, "INSPECT_TIMEOUT", 1)
    with pytest.raises(compose.ComposeError, match=why):
        compose.inspect(registry.parse_line(LINE, 1))


def test_inspect_calls_the_verb_through_doas(tmp_path, monkeypatch):
    doas = tmp_path / "doas"
    doas.write_text(f'#!/bin/sh\necho "$*" > {tmp_path}/argv\necho \'{{"services": [{{"name": "app"}}]}}\'\n')
    doas.chmod(0o755)
    monkeypatch.setattr(jobs, "DOAS", str(doas))
    assert compose.inspect(registry.parse_line(LINE, 1)) == {
        "services": [{"name": "app"}], "blocked": None, "upgrade": None}
    assert (tmp_path / "argv").read_text() == "-n /opt/ha-deploy/bin/ha-deploy-root compose-inspect sample\n"


# ---------------------------------------------------------------- Home Assistant

def test_discovery(world):
    cmps = discovery.components(world.p, "homelab/deploy", "dev")
    assert {k: (v["p"], v["default_entity_id"]) for k, v in cmps.items()} == {
        "sample_status": ("sensor", "sensor.deploy_sample_status"),
        "sample_image_update": ("update", "update.deploy_sample"),
        "sample_hold": ("switch", "switch.deploy_sample_hold"),
        "sample_result": ("sensor", "sensor.deploy_sample_result")}
    assert {k: v["cmd_t"] for k, v in cmps.items() if "cmd_t" in v} == {
        "sample_image_update": "homelab/deploy/sample/set", "sample_hold": "homelab/deploy/sample/hold/set"}
    assert all(v["retain"] is False for v in cmps.values() if "cmd_t" in v)
    assert cmps["sample_status"]["ops"] == ["running", "unhealthy", "stopped"]
    assert {v["stat_t"] for v in cmps.values()} == {"homelab/deploy/sample/state", "homelab/deploy/sample/hold/state"}
    assert len({v["unique_id"] for v in cmps.values()}) == 4


def test_a_project_that_becomes_a_compose_project_loses_the_other_entities(world):
    before = discovery.components(registry.parse_line(RELEASE.replace("app name", "sample name", 1), 1), "b")
    payload = discovery.device_payload(world.projects, "b", {k: v["p"] for k, v in before.items()})
    assert payload["cmps"]["sample_update"] == {"p": "binary_sensor"}
    assert payload["cmps"]["sample_btn_deploy"] == {"p": "button"} and len(payload["cmps"]["sample_status"]) > 1


def test_the_retained_state_comes_from_the_state_file(world):
    s = json.loads(notify.state_payload({}, world.p))
    assert (s["status"], s["image_state"], s["installed_version"], s["latest_version"]) == (None, "unknown", None, None)
    world.move()
    world.run()
    s = json.loads(notify.state_payload({}, world.p))
    assert (s["mode"], s["title"], s["status"], s["image_state"], s["health"]) == ("compose", "Sample", "running", "behind", 200)
    assert (s["installed_version"], s["latest_version"]) == (world.old[:19], world.new[:19])
    assert s["services"][0]["available"] == world.new and not {"checked_at", "state"} & set(s)     # HA drops `state`
    assert (s["auto"], s["in_progress"], s["result"], s["hold"], s["job"]) == (False, False, None, None, None)
    assert [m[0] for m in notify.retained_messages({}, world.p)] == [
        "homelab/deploy/sample/state", "homelab/deploy/sample/hold/state"]


def test_only_a_change_is_republished(world):
    before = notify.states(world.projects)
    world.run()
    assert notify.changed_since(before, world.projects) == ["sample"]
    before = notify.states(world.projects)
    world.t += 300
    world.run()
    assert world.section()["checked_at"] == "2026-12-03T10:05:00Z"
    assert notify.changed_since(before, world.projects) == []
    world.probe.services["sample"][0]["container"]["state"] = "exited"
    world.run()
    assert notify.changed_since(before, world.projects) == ["sample"]


class Broker:
    def __init__(self, up=True):
        self.up, self.sent = up, []

    def publish(self, topic, body, qos, retain):
        self.sent.append((topic, json.loads(body) if body[0] == "{" else body, retain))
        return types.SimpleNamespace(wait_for_publish=lambda _t: None, is_published=lambda: self.up)

    def disconnect(self):
        pass

    loop_stop = disconnect


def test_the_event_goes_through_the_outbox(world):
    world.move()
    events = world.run()
    assert notify.publish({}, events, lambda _env: Broker(up=False), projects=world.projects, now=lambda: T0) == 0
    broker = Broker()
    assert notify.publish({}, [], lambda _env: broker, projects=world.projects, now=lambda: T0) == 1
    (topic, body, retain), = broker.sent
    assert topic == "homelab/deploy/sample/event" and retain is False
    assert set(body) == set(notify.PAYLOAD_KEYS) | set(notify.IMAGE_KEYS)
    assert (body["kind"], body["name"], body["priority"]) == ("image_available", "Sample", "normal")
    assert (body["image"], body["installed"], body["available"]) == (GHCR, world.old[:19], world.new[:19])
    assert not (world.tmp / "state" / "outbox.json").exists()


def test_the_image_keys_are_only_in_the_image_event():
    other = notify.payload(Event("stuck", "sample", {"reason": "x", "image": "y"}))
    assert set(other) == set(notify.PAYLOAD_KEYS)
    assert not notify._entry_ok({"topic": "b/sample/event", "payload": {**other, "image": "y"}})


def test_only_upgrade_is_accepted_over_mqtt(world):
    def ask(action, **kw):
        body = {"action": action, "request_id": "x", "ts": time.time(), **kw}
        return validate("homelab/deploy/sample/set", json.dumps(body).encode(), False, world.projects, time.time())
    for action in ("deploy", "status", "rollback", "restart", "pull", "compose-upgrade"):
        assert isinstance(ask(action), Rejection) and "unknown action" in ask(action).reason
    assert ask("upgrade").action == "upgrade" and "stale" in ask("upgrade", ts=time.time() - 60).reason
    assert validate_hold("homelab/deploy/sample/hold/set", b"ON", False, world.projects).on is True


def test_the_listener_publishes_a_compose_project(world, monkeypatch):
    lst = object.__new__(listener.Listener)
    lst.projects, lst.env, lst.base, lst.running = world.projects, {}, "homelab/deploy", {}
    broker = lst.client = Broker()
    world.run()
    lst.publish_everything()
    assert broker.sent[0][0] == "homelab/deploy/sample/state" and broker.sent[0][1]["image_state"] == "current"
    assert broker.sent[1] == ("homelab/deploy/sample/hold/state", "OFF", True)


# ---------------------------------------------------------------- poll --fresh

def test_fresh_replaces_an_answer_younger_than_an_hour(world, caplog):
    caplog.set_level("INFO")
    world.run()
    world.move()
    world.t -= HOUR - 60
    n = len(world.server.log)
    assert world.run() == [] and len(world.server.log) == n          # cron, as before: the answer of the last hour
    assert world.section()["image_state"] == "current" and "fresh look" not in caplog.text
    assert [e.kind for e in world.run(fresh=True)] == ["image_available"]
    assert world.section()["image_state"] == "behind" and "fresh look" in caplog.text
    assert world.poll_json()["compose"]["images"]["ghcr.io/example/app:latest"]["digest"] == world.new
    n = len(world.server.asked("HEAD"))
    world.run()
    assert len(world.server.asked("HEAD")) == n                      # and the new answer is used for an hour


def test_fresh_asks_once_about_each_image_of_every_project(world):
    world.projects = registry.parse(f"{LINE}\nother name=Other mode=compose compose=/opt/other/compose.yaml\n")
    world.server.tags["hub/library/nginx:1.27"] = hub = world.server.index(amd64="n1")
    world.probe.services["other"] = [service(GHCR, world.inst), service(HUB, installed(hub), name="web")]
    world.run()
    n = len(world.server.asked("HEAD"))
    world.run(fresh=True)
    assert sorted(world.server.asked("HEAD")[n:]) == [
        "/ghcr/v2/example/app/manifests/latest", "/hub/v2/library/nginx/manifests/1.27"]


@pytest.mark.parametrize("status_, why, wait", [(429, "ghcr.io limits the number of requests (HTTP 429)", HOUR),
                                                (503, "ghcr.io answered HTTP 503", compose.RETRY)])
def test_fresh_does_not_ask_a_registry_that_is_in_a_wait(world, caplog, status_, why, wait):
    caplog.set_level("INFO")
    world.run()
    world.server.fail["ghcr", "*"] = (status_, {})
    world.run(fresh=True)                                            # the failure that starts the wait
    world.server.fail.clear()
    world.move()
    world.t -= HOUR - 60
    n = len(world.server.log)
    for _ in range(3):
        caplog.clear()
        world.run(fresh=True)
        said = [r.getMessage() for r in caplog.records if "not asked before" in r.getMessage()]
        assert said == [f"fresh look: {why}; not asked before {poll._iso(T0 + wait)}"]
    assert len(world.server.log) == n
    world.t = T0 + wait
    assert [e.kind for e in world.run(fresh=True)] == ["image_available"] and len(world.server.log) > n


def test_fresh_keeps_the_answer_it_has_for_a_registry_in_a_wait(world):
    world.run()
    cache = world.poll_json()
    cache["compose"]["hosts"]["ghcr.io"] = {"until": world.t + 600, "fails": 1, "reason": "ghcr.io answered HTTP 503"}
    (world.tmp / "state" / "poll.json").write_text(json.dumps(cache))
    n = len(world.server.log)
    world.run(fresh=True)
    assert len(world.server.log) == n and world.section()["image_state"] == "current"


def test_fresh_without_a_compose_project_is_no_error(world):
    world.projects = {}
    assert world.run(fresh=True) == [] and world.server.log == []


# ---------------------------------------------------------------- the command line

@pytest.fixture
def command(world, monkeypatch):
    monkeypatch.setattr(cli.registry, "load", lambda _path: world.projects)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(compose, "Probe", lambda: world.probe)
    monkeypatch.setattr(cli.time, "time", lambda: world.t)
    return world


@pytest.mark.parametrize("argv", [["status", "sample"], ["run", "sample", "status"]])
def test_status_shows_now_and_writes_nothing(command, capsys, argv):
    command.run()
    command.move()
    files = {f: f.read_bytes() for f in command.tmp.rglob("*") if f.is_file()}
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert "sample: containers running, images behind, http://127.0.0.1:8900/healthz -> 200" in out
    assert f"app: {GHCR} is behind, container running, healthy" in out and command.new in out and command.old in out
    assert {f: f.read_bytes() for f in command.tmp.rglob("*") if f.is_file()} == files


@pytest.mark.parametrize("argv, fresh", [(["poll"], False), (["poll", "--fresh"], True)])
def test_the_flag_reaches_the_run(command, monkeypatch, argv, fresh):
    seen = []
    monkeypatch.setattr(poll, "run_once", lambda *_a, **kw: seen.append(kw["fresh"]) or [])
    monkeypatch.setattr(notify, "publish", lambda *_a, **_kw: None)
    assert cli.main(argv) == 0 and seen == [fresh]


def test_fresh_is_refused_with_a_dry_run(command, monkeypatch, capsys):
    monkeypatch.setattr(poll, "run_once", lambda *_a, **_kw: pytest.fail("no run"))
    with pytest.raises(SystemExit) as e:
        cli.main(["poll", "--dry-run", "--fresh"])
    assert e.value.code == 2 and "not allowed with argument" in capsys.readouterr().err


def test_status_of_a_project_that_cannot_be_inspected(command, capsys):
    command.probe.services["sample"] = compose.ComposeError("docker ps exited 1")
    assert cli.main(["status", "sample"]) == 1
    assert "cannot be inspected: docker ps exited 1" in capsys.readouterr().out


def test_status_is_run_status_for_the_other_modes(command, monkeypatch, capsys):
    command.projects = registry.parse(RECIPE)
    asked = []

    class Job:
        def __init__(self, p, action, *_a):
            asked.append((p.id, action))

        def execute(self):
            return {"status": "succeeded", "log": []}
    monkeypatch.setattr(jobs, "Job", Job)
    assert cli.main(["status", "plain"]) == 0 and asked == [("plain", "status")]


@pytest.mark.parametrize("argv", [["run", "sample", "deploy"], ["run", "sample", "restart"], ["baseline", "sample"],
                                  ["adopt", "sample"], ["reset", "sample"]])
def test_every_other_command_refuses_a_compose_project(command, argv, capsys):
    assert cli.main(argv) == 2 and not (command.tmp / "log").exists()


def test_list(command, capsys):
    command.move()
    command.run()
    assert cli.main(["list"]) == 0
    out = capsys.readouterr().out
    assert re.search(rf"sample +running +behind +{command.old[:19]} +{command.new[:19]}", out) and "checkout" not in out
    assert cli.main(["list", "--json"]) == 0
    row, = json.loads(capsys.readouterr().out)
    assert (row["mode"], row["image_state"], row["services"][0]["name"]) == ("compose", "behind", "app")


def test_doctor(command, monkeypatch):
    def doctor():
        return cli._doctor_compose(command.p, command.t)
    assert doctor()[0] == "WARN"                        # no poll run yet
    command.run()
    command.t += 60
    assert doctor() == ("OK", "containers running, images current, looked at 60s ago")
    command.move()
    command.run()
    assert doctor()[0] == "OK" and "images behind" in doctor()[1]
    command.probe.code = 503
    command.run()
    assert doctor()[0] == "WARN" and "-> 503" in doctor()[1]
    command.probe.code = 200
    command.probe.services["sample"][0]["container"]["state"] = "exited"
    command.run()
    assert doctor()[0] == "WARN" and "containers stopped" in doctor()[1]
    command.probe.services["sample"] = compose.ComposeError("docker ps exited 1")
    command.run()
    assert doctor() == ("FAIL", "could not be inspected 0s ago: docker ps exited 1")
    command.p = dataclasses.replace(command.p, refused="mode 0666")
    assert doctor() == ("FAIL", "refused: mode 0666")
    monkeypatch.setattr(github, "http_fetch", lambda *_a: (0, None))
    names = [name for _, name, _ in cli.doctor_results(command.projects, {}, command.t)]
    assert "project sample" in names


def test_check_fails_on_a_refused_project_and_wants_no_checkout(command, capsys, monkeypatch):
    env = {"MQTT_HOST": "127.0.0.1", "MQTT_USER": "u", "MQTT_PASSWORD": "p"}
    monkeypatch.setattr(cli.subprocess, "run", lambda *_a, **_k: types.SimpleNamespace(returncode=1))
    assert cli.cmd_check(command.projects, env) == 0 and "WARNING" not in capsys.readouterr().out
    refused = {"sample": dataclasses.replace(command.p, refused="/opt/sample/compose.yaml has mode 0666")}
    assert cli.cmd_check(refused, env) == 1
    assert "sample: refused: /opt/sample/compose.yaml has mode 0666" in capsys.readouterr().out
