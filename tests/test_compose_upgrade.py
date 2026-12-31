"""Upgrades of compose projects: the root verbs (hadeploy/rootcompose.py) against a fake `docker` that keeps its
images and containers in a file, the job (hadeploy/upgrade.py) against a fake root helper and a fake clock, and who
may start one: the poll, the Install button, and the command line. Nothing here reaches a container engine."""
import json
import pathlib
import subprocess
import sys
import time
import types

import pytest
from test_compose import GHCR, HOUR, LINE, T0, Broker, command, d, files, server, service, world  # noqa: F401

from hadeploy import (cli, compose, discovery, holds, jobs, listener, notify, poll, registry, rootcompose, rootctl,
                      rootrel, status, upgrade)
from hadeploy.rootrel import RelError
from hadeploy.validate import Command, Rejection, validate

WEB = "docker.io/library/nginx:1.27"
REPO = "ghcr.io/example/app"
MIB = 1024**2

# ---------------------------------------------------------------- a fake docker with a memory

DOCKER = '''#!{python} -I
import json, os, sys, time
here = {here!r}
args = sys.argv[1:]
w = json.load(open(here + "/world.json"))
with open(here + "/calls", "a") as f:
    f.write(json.dumps(args) + "\\n")

def save():
    json.dump(w, open(here + "/world.json.new", "w")); os.replace(here + "/world.json.new", here + "/world.json")

def find(name):
    """As the containerd image store does it: a digest is only known while some tag has the image."""
    for i in w["images"]:
        if name in (i["Id"], *i["RepoTags"]) or (name in i["RepoDigests"] and i["RepoTags"]):
            return i

def tag(image, name):
    for i in w["images"]:
        i["RepoTags"] = [t for t in i["RepoTags"] if t != name]
    image["RepoTags"].append(name)

def pull(ref):
    got = w["registry"][ref]
    image = next((i for i in w["images"] if i["Id"] == got["Id"]), None)
    if image is None:
        image = dict(got, RepoTags=[]); w["images"].append(image)
    if "@" not in ref:
        tag(image, ref)

def done(rc=0, text=""):
    if text: print(text)
    save(); sys.exit(rc)

if args[0] == "compose":
    files, rest = [], args[1:]
    while rest[0] == "-f":
        files.append(rest[1]); rest = rest[2:]
    services = json.loads(json.dumps(w["services"]))
    for f in files[1:]:
        name = None
        for ln in open(f):
            if ln.startswith("    image: "): services[name]["image"] = json.loads(ln[11:])
            elif ln.startswith("  ") and ln.strip().endswith(":"): name = json.loads(ln.strip()[:-1])
    if rest[0] == "config" and "--hash" in rest:
        import hashlib
        for n, s in services.items():
            print(n, hashlib.sha256(json.dumps(s, sort_keys=True).encode()).hexdigest())
        done()
    if rest[0] == "config":
        done(text=json.dumps({{"name": "sample", "services": services}}))
    name = rest[-1]
    if rest[0] == "pull":
        print("pulling with SECRET")
        if w.get("pull") == "hang":
            save(); time.sleep(30)
        if w.get("pull") == "fail": done(18)
        pull(services[name]["image"]); done()
    if rest[0] == "up":
        assert rest[1:-1] == ["-d", "--no-deps", "--no-build", "--pull", "never"], rest
        if name in w.get("up_fails", []): done(1, "cannot start")
        image = find(services[name]["image"])
        if image is None: done(1, "No such image")
        import hashlib
        w["n"] += 1
        w["containers"] = [c for c in w["containers"] if c["Config"]["Labels"]["com.docker.compose.service"] != name]
        made = hashlib.sha256(json.dumps(services[name], sort_keys=True).encode()).hexdigest()
        w["containers"].append({{"Id": "%064x" % w["n"], "Image": image["Id"], "State": {{"Status": "running"}},
            "RestartCount": 0, "Config": {{"Labels": {{"com.docker.compose.service": name,
                "com.docker.compose.project.config_files": ",".join(files),
                "com.docker.compose.project.working_dir": os.path.dirname(files[0]),
                "com.docker.compose.config-hash": made}}}}}})
        done(text="Started")
if args[0] == "ps":
    done(text="\\n".join(c["Id"] for c in w["containers"]))
if args[0] == "inspect":
    done(text=json.dumps([c for c in w["containers"] if c["Id"] in args]))
if args[0] == "info":
    done(text=json.dumps({{"DockerRootDir": here}}))
if args[0] == "logs":
    done(text="the last words of " + args[-1][-2:])
if args[0] == "pull":
    if args[-1] not in w["registry"]: done(1)
    pull(args[-1]); w["images"][-1]["RepoTags"].append("from:digest"); done()
if args[:2] == ["image", "inspect"]:
    got = find(args[2])
    done(0 if got else 1, json.dumps([got] if got else []))
if args[:2] == ["image", "tag"]:
    tag(find(args[2]), args[3]); done()
if args[:2] == ["image", "rm"]:
    got = find(args[2])
    if got is None: done(1)
    left = [t for t in got["RepoTags"] if t != args[2]]
    if not left and any(c["Image"] == got["Id"] for c in w["containers"]): done(1, "conflict: in use")
    got["RepoTags"] = left
    if not left: w["images"].remove(got)
    done()
done(9)
'''


def image(name, repo=REPO, tags=(), **kw):
    return {"Id": d(name + " id"), "RepoTags": list(tags), "RepoDigests": [f"{repo}@{d(name)}"], "Size": 100 * MIB,
            "Architecture": "amd64", "Os": "linux", **kw}


@pytest.fixture
def engine(files, tmp_path, monkeypatch):  # noqa: F811
    e = types.SimpleNamespace(file=files, conf=tmp_path / "projects.conf", state=tmp_path / "root", free=100 * 1024 * MIB)
    here = tmp_path / "fake"
    here.mkdir()
    (here / "docker").write_text(DOCKER.format(python=sys.executable, here=str(here)))
    (here / "docker").chmod(0o755)
    monkeypatch.setattr(rootcompose, "DOCKER", str(here / "docker"))
    monkeypatch.setattr(rootcompose, "COMPOSE_DIR", str(e.state))
    monkeypatch.setattr(rootcompose, "CONTAINERD_DIR", str(tmp_path / "none"))
    monkeypatch.setattr(rootcompose, "LOCK_WAIT", 0)
    monkeypatch.setattr(rootrel, "REGISTRY", str(e.conf))
    monkeypatch.setattr(rootrel, "_free_bytes", lambda _path: e.free)
    e.conf.write_text(f"sample name=S mode=compose compose={files}\nplain name=P src=/srv/apps/p recipe=copy files=a "
                      "service=p dest=/opt/p\n")
    e.write = lambda w: (here / "world.json").write_text(json.dumps(w))
    e.world = lambda: json.loads((here / "world.json").read_text())
    e.write({"n": 0, "containers": [], "images": [image("v1", tags=[GHCR]), image("web", "docker.io/library/nginx", tags=[WEB])],
             "services": {"app": {"image": GHCR}, "web": {"image": WEB}},
             "registry": {GHCR: image("v1"), WEB: image("web", "docker.io/library/nginx")}})

    def change(**kw):
        w = e.world()
        w.update(kw)
        e.write(w)

    def publish(name, ref=GHCR):
        w = e.world()
        w["registry"][ref] = image(name, ref.rsplit(":", 1)[0])
        e.write(w)

    def up(*names, extra=()):
        for n in names or ("app", "web"):
            subprocess.run([str(here / "docker"), "compose", "-f", str(files), *extra, "up", "-d", "--no-deps", "--no-build",
                            "--pull", "never", n], check=True, stdout=subprocess.DEVNULL)

    def calls(reset=True):
        out = [json.loads(ln) for ln in (here / "calls").read_text().splitlines()]
        if reset:
            (here / "calls").write_text("")
        return out
    e.change, e.publish, e.up, e.calls = change, publish, up, calls
    e.runs = lambda: {c["Config"]["Labels"]["com.docker.compose.service"]: c["Image"] for c in e.world()["containers"]}
    e.tags = lambda: sorted(t for i in e.world()["images"] for t in i["RepoTags"])
    e.record = lambda: json.loads((e.state / "sample" / "state.json").read_text())
    up()
    calls()
    return e


@pytest.fixture
def verb(engine, capfd):
    def run(name):
        capfd.readouterr()
        rc = getattr(rootcompose, name)("sample")
        assert rc == 0
        run.text = capfd.readouterr().out
        lines = [json.loads(ln) for ln in run.text.splitlines() if ln.startswith("{")]
        return {r["service"]: r for r in lines if "service" in r}
    return run


def keep(name):
    return f"{REPO}:ha-deploy-sample-{d(name)[7:19]}"


def test_an_upgrade_recreates_what_changed_and_nothing_else(engine, verb):
    engine.publish("v2")
    web = engine.runs()["web"]
    said = verb("upgrade")
    assert (said["app"]["result"], said["app"]["previous"], said["app"]["new"]) == ("recreated", d("v1"), d("v2"))
    assert said["web"]["result"] == "unchanged"
    assert engine.runs() == {"app": d("v2 id"), "web": web}
    calls = [c for c in engine.calls() if "up" in c or "pull" in c]
    assert [c[3:] for c in calls] == [["pull", "--quiet", "app"], ["pull", "--quiet", "web"],
                                      ["up", "-d", "--no-deps", "--no-build", "--pull", "never", "app"]]
    st = engine.record()
    assert st["open"] == "upgrade" and st["last"]["app"]["previous"] == f"{REPO}@{d('v1')}" and "web" not in st["last"]
    assert keep("v1") in engine.tags()
    for f in (engine.state, engine.state / "sample"):
        assert f.stat().st_mode & 0o777 == 0o700
    for f in ("state.json", "last.log", "lock"):
        assert (engine.state / "sample" / f).stat().st_mode & 0o777 == 0o600
    assert "SECRET" in (engine.state / "sample" / "last.log").read_text() and "SECRET" not in run_text(engine)


def run_text(engine):
    return json.dumps(rootcompose.document(registry.load(str(engine.conf))["sample"]))


def test_nothing_new_changes_nothing(engine, verb):
    before, tags = engine.runs(), engine.tags()
    assert {r["result"] for r in verb("upgrade").values()} == {"unchanged"}
    assert engine.runs() == before and engine.tags() == tags and engine.record()["open"] is None
    assert not any("up" in c for c in engine.calls())


def test_the_previous_image_stays_until_the_next_upgrade_was_confirmed(engine, verb):
    engine.publish("v2")
    verb("upgrade")
    verb("confirm")
    assert engine.record()["open"] is None and keep("v1") in engine.tags()
    engine.publish("v3")
    verb("upgrade")
    assert {keep("v1"), keep("v2"), GHCR} < set(engine.tags())       # v3 is not known to work yet
    verb("confirm")
    assert set(engine.tags()) == {keep("v2"), GHCR, WEB}
    assert {i["Id"] for i in engine.world()["images"]} == {d("v2 id"), d("v3 id"), d("web id")}
    commands = [c for c in engine.calls() if c[0] == "image" and c[1] not in ("inspect", "tag")]
    assert ["image", "rm", keep("v1")] in commands                   # by name, one at a time, and never forced
    assert all(c[:2] == ["image", "rm"] and len(c) == 3 and ":ha-deploy-sample-" in c[2] for c in commands)


def test_a_rollback_pins_the_previous_image_and_needs_no_registry(engine, verb):
    text = engine.file.read_text()
    engine.publish("v2")
    verb("upgrade")
    engine.change(registry={})
    said = verb("rollback")
    assert said["app"]["result"] == "recreated" and said["app"]["new"] == d("v1") and set(said) == {"app"}
    assert engine.runs()["app"] == d("v1 id") and engine.file.read_text() == text
    override = engine.state / "sample" / "override.yaml"
    assert override.read_text().splitlines()[1:] == ["services:", '  "app":', f'    image: "{REPO}@{d("v1")}"']
    assert override.stat().st_mode & 0o777 == 0o600
    assert ["compose", "-f", str(engine.file), "-f", str(override), "up", "-d", "--no-deps", "--no-build", "--pull", "never",
            "app"] in engine.calls()
    st = engine.record()
    assert (st["open"], st["last"], st["pulled"]) == (None, {}, [])
    assert set(engine.tags()) == {keep("v1"), WEB}                   # the image that failed is gone
    assert "the last words of" in (engine.state / "sample" / "last.log").read_text()
    with pytest.raises(RelError, match="nothing to go back to"):
        verb("rollback")


def test_the_deployers_own_override_does_not_block_the_next_upgrade(engine, verb):
    engine.publish("v2")
    verb("upgrade")
    verb("rollback")
    doc = json.loads(run_text(engine))
    assert doc["blocked"] is None and doc["services"][0]["edited"] is False
    engine.publish("v3")
    assert verb("upgrade")["app"]["previous"] == d("v1")
    verb("confirm")
    assert not (engine.state / "sample" / "override.yaml").exists() and set(engine.tags()) == {keep("v1"), GHCR, WEB}


def test_a_rollback_keeps_the_way_back_of_the_upgrade_before(engine, verb):
    for v in ("v2", "v3"):
        engine.publish(v)
        verb("upgrade")
        verb("confirm") if v == "v2" else verb("rollback")
    assert engine.runs()["app"] == d("v2 id") and engine.record()["last"]["app"]["previous"].endswith(d("v1"))
    verb("rollback")
    assert engine.runs()["app"] == d("v1 id")


def test_a_rollback_fetches_an_image_that_somebody_removed(engine, verb):
    engine.publish("v2")
    verb("upgrade")
    w = engine.world()
    w["images"] = [i for i in w["images"] if i["Id"] != d("v1 id")]
    w["registry"] = {f"{REPO}@{d('v1')}": image("v1")}
    engine.write(w)
    verb("rollback")
    assert engine.runs()["app"] == d("v1 id")


@pytest.mark.parametrize("name", ["upgrade", "rollback"])
@pytest.mark.parametrize("extra", ["compose.override.yaml", "/etc/other.yaml"])
def test_containers_of_other_compose_files_are_refused_before_a_pull(engine, verb, name, extra):
    if name == "rollback":
        engine.publish("v2")
        verb("upgrade")
    other = str(engine.file.parent / extra)
    w = engine.world()
    for c in w["containers"]:
        c["Config"]["Labels"]["com.docker.compose.project.config_files"] = f"{engine.file},{other}"
    engine.write(w)
    engine.calls()
    before = engine.runs()
    with pytest.raises(RelError) as e:
        verb(name)
    assert f"was created from {engine.file} and {other}, not from {engine.file} alone" in str(e.value)
    assert f"docker compose -f {engine.file} up -d" in str(e.value) and "merge them" in str(e.value)
    assert engine.runs() == before and not any({"up", "pull", "tag", "rm"} & set(c) for c in engine.calls())
    assert json.loads(run_text(engine))["blocked"] == str(e.value)


def test_a_container_of_another_directory_is_refused(engine, verb):
    w = engine.world()
    w["containers"][0]["Config"]["Labels"]["com.docker.compose.project.working_dir"] = "/srv"
    engine.write(w)
    with pytest.raises(RelError, match="another project directory"):
        verb("upgrade")


@pytest.mark.parametrize("text, key", [
    ("include:\n  - other.yaml\n", "include"), ("# x\n\n  'include' :\n    - a\n", "include"), ("{include: [a]}\n", "include"),
    ("services:\n  app:\n    extends:\n      file: x.yaml\n", "extends"), ("services:\n  app: {extends: {file: x}}\n", "extends"),
    ('services:\n  app:\n    "extends": web\n', "extends"),
    ("services:\n  app:\n    # extends: x\n    develop:\n      watch:\n        - include: src\n    command: x-extends\n", None)])
def test_a_file_that_pulls_in_others_is_refused(engine, verb, text, key):
    engine.file.write_text(text)
    engine.publish("v2")
    if key is None:
        assert verb("upgrade")["app"]["result"] == "recreated"
        return
    with pytest.raises(RelError, match=f"uses {key}:"):
        verb("upgrade")
    assert not any("pull" in c for c in engine.calls())


def test_a_service_in_the_network_of_another_is_refused(engine, verb):
    engine.change(services={"app": {"image": GHCR}, "web": {"image": WEB, "network_mode": "service:app"}})
    with pytest.raises(RelError, match="web uses network_mode: service:app"):
        verb("upgrade")


def test_an_unsafe_compose_file_stops_every_verb(engine, verb):
    engine.publish("v2")
    verb("upgrade")
    engine.file.chmod(0o666)
    engine.calls()
    for name in ("upgrade", "rollback", "confirm", "inspect"):
        with pytest.raises(RelError, match="mode 0666"):
            verb(name)
    assert engine.calls() == []


def test_what_is_left_alone(engine, verb):
    engine.change(services={"app": {"image": GHCR}, "web": {"image": f"{WEB}@{d('web')}"},
                            "local": {"build": {"context": "."}, "image": "local/x"}, "off": {"image": "example/off"}})
    w = engine.world()
    w["containers"][0]["State"]["Status"] = "exited"
    engine.write(w)
    with pytest.raises(RelError, match="nothing to upgrade: app: its container is exited, .*pinned to a digest"):
        verb("upgrade")
    engine.up("app")
    engine.publish("v2")
    said = verb("upgrade")
    assert said["app"]["result"] == "recreated"
    assert {n: r["reason"] for n, r in said.items() if r["result"] == "skipped"} == {
        "web": "its image is pinned to a digest in the compose file", "local": "its image is built on this host",
        "off": "it has no container"}


def test_an_image_without_a_way_back_is_not_replaced(engine, verb):
    w = engine.world()
    w["images"][0]["RepoDigests"] = []
    engine.write(w)
    with pytest.raises(RelError, match="no digest from its registry"):
        verb("upgrade")
    assert not any("pull" in c for c in engine.calls())


def test_services_limits_what_is_touched(engine, verb):
    engine.conf.write_text(f"sample name=S mode=compose compose={engine.file} services=web\n")
    engine.publish("v2")
    engine.publish("web2", WEB)
    app = engine.runs()["app"]
    assert set(verb("upgrade")) == {"web"}
    assert engine.runs() == {"app": app, "web": d("web2 id")}
    verb("rollback")
    assert engine.runs() == {"app": app, "web": d("web id")}


# ---------------------------------------------------------------- disk space and time

def test_no_pull_without_the_space_for_it(engine, verb):
    engine.free = 2 * 100 * MIB + 512 * MIB - 1
    engine.publish("v2")
    with pytest.raises(RelError, match="711 MiB free on .*, 712 MiB needed"):
        verb("upgrade")
    assert not any("pull" in c for c in engine.calls()) and engine.record()["open"] is None
    assert engine.tags() == sorted([GHCR, WEB])                      # and no tag is left over
    engine.free += 1
    assert verb("upgrade")["app"]["result"] == "recreated"


def test_a_pull_that_fills_the_disk_is_stopped(engine, verb, monkeypatch):
    engine.change(pull="hang")
    free = iter([1000 * MIB, 255 * MIB])
    monkeypatch.setattr(rootrel, "_free_bytes", lambda _path: next(free, 255 * MIB))
    t = time.monotonic()
    with pytest.raises(RelError, match="docker pull was stopped: only 255 MiB of disk space left"):
        verb("upgrade")
    assert time.monotonic() - t < 15 and engine.record()["open"] is None


def test_the_time_limit_kills_the_pull(engine, verb, monkeypatch):
    monkeypatch.setattr(rootcompose, "PULL_TIMEOUT", 1.5)
    engine.change(pull="hang")
    before = engine.runs()
    t = time.monotonic()
    with pytest.raises(RelError, match="docker pull did not finish within"):
        verb("upgrade")
    assert time.monotonic() - t < 15 and engine.runs() == before and engine.record()["open"] is None


def test_a_pull_that_fails_changes_nothing(engine, verb):
    engine.change(pull="fail")
    with pytest.raises(RelError, match=r"the pull of the image of app exited 18; .*last\.log says why") as e:
        verb("upgrade")
    assert "SECRET" not in str(e.value) and engine.tags() == sorted([GHCR, WEB])


def test_an_upgrade_that_fails_half_way_is_open_and_can_be_rolled_back(engine, verb):
    engine.publish("v2")
    engine.publish("web2", WEB)
    engine.change(up_fails=["web"])
    with pytest.raises(RelError, match="docker compose up of web exited 1"):
        verb("upgrade")
    assert engine.record()["open"] == "upgrade" and engine.runs() == {"app": d("v2 id"), "web": d("web id")}
    with pytest.raises(RelError, match="was not finished"):
        verb("upgrade")
    said = verb("rollback")
    assert (said["app"]["result"], said["web"]["result"]) == ("recreated", "unchanged")      # web never went down
    assert engine.runs() == {"app": d("v1 id"), "web": d("web id")}


def test_a_rollback_that_fails_stays_open_and_can_be_tried_again(engine, verb):
    engine.publish("v2")
    verb("upgrade")
    engine.change(up_fails=["app"])
    with pytest.raises(RelError, match="docker compose up of app exited 1"):
        verb("rollback")
    assert engine.record()["open"] == "rollback" and keep("v1") in engine.tags()
    engine.change(up_fails=[])
    verb("rollback")
    assert engine.record()["open"] is None and engine.runs()["app"] == d("v1 id")


def test_confirm_sees_that_the_previous_images_run(engine, verb):
    engine.publish("v2")
    verb("upgrade")
    engine.change(up_fails=["app"])
    with pytest.raises(RelError):
        verb("rollback")
    engine.change(up_fails=[])
    engine.up("app", extra=["-f", str(engine.state / "sample" / "override.yaml")])          # by hand, as the runbook says
    verb("confirm")
    assert json.loads(verb.text) == {"id": "sample", "runs": "previous"}
    assert engine.record()["open"] is None and engine.record()["last"] == {}
    assert (engine.state / "sample" / "override.yaml").exists()      # the container was created from it


def test_one_verb_at_a_time(engine, verb):
    with rootcompose._locked(registry.load(str(engine.conf))["sample"]):
        with pytest.raises(RelError, match="another upgrade or rollback of sample is still running"):
            verb("upgrade")


def test_a_damaged_record_is_not_guessed_about(engine, verb):
    verb("upgrade")
    (engine.state / "sample" / "state.json").write_text("{}")
    for name in ("upgrade", "rollback", "confirm", "inspect"):
        with pytest.raises(RelError, match="is damaged"):
            verb(name)


def test_an_edit_that_waits_is_shown_and_named_when_it_takes_effect(engine, verb, capfd):
    engine.change(services={"app": {"image": GHCR, "mem_limit": "64m"}, "web": {"image": WEB}})
    doc = json.loads(run_text(engine))
    assert [s["edited"] for s in doc["services"]] == [True, False]
    engine.publish("v2")
    rootcompose.upgrade("sample")
    assert f"app: {engine.file} was edited since its container was created" in capfd.readouterr().out


@pytest.mark.parametrize("name", rootctl.COMPOSE_VERBS)
def test_the_verbs_take_a_registered_id_and_nothing_else(engine, name, capfd, monkeypatch):
    monkeypatch.setattr(rootctl.os, "geteuid", lambda: 0)
    for argv, why in (([name, "plain"], "not a registered compose project"), ([name, "nope"], "not a registered compose project"),
                      ([name, "../x"], "usage"), ([name], "usage"), ([name, "sample", "--force"], "usage")):
        assert rootctl.main(argv) != 0
        assert why in capfd.readouterr().err
    assert engine.calls() == []


# ---------------------------------------------------------------- the job, with a fake root helper and clock

VERB = upgrade._verb


class Helper:
    """The four verbs for one project with the services app and web. `behaves` says what each image's container
    does: a list of (state, health, restarts), one for each look, of which the last stays."""

    def __init__(self, monkeypatch):
        self.now, self.log, self.fail = 0.0, [], {}
        self.runs = {"app": "v1", "web": "w1"}
        self.latest, self.last, self.open = {"app": "v1", "web": "w1"}, {}, None
        self.behaves, self.looks, self.code = {}, {}, 200
        monkeypatch.setattr(upgrade, "_clock", lambda: self.now)
        monkeypatch.setattr(upgrade, "_sleep", self.sleep)
        monkeypatch.setattr(upgrade, "_verb", self.verb)
        monkeypatch.setattr(compose, "inspect", self.inspect)
        monkeypatch.setattr(jobs, "probe", lambda _url: self.code)

    def sleep(self, s):
        self.now += s

    IMAGES = {"app": GHCR, "web": "nginx:1.27"}

    def inspect(self, _p):
        if isinstance(self.fail.get("inspect"), Exception):
            raise self.fail["inspect"]
        out = []
        for n, v in self.runs.items():
            i = self.looks[v] = self.looks.get(v, -1) + 1
            todo = self.behaves.get(v, [("running", None, 0)])
            state, health, restarts = todo[min(i, len(todo) - 1)]
            image_ = {"id": d(v + " id"), "digests": [d(v)], "manifest": None, "platform": "linux/amd64"}
            out.append({"name": n, "image": self.IMAGES[n], "edited": False, "installed": image_, "local": image_,
                        "container": None if state == "missing" else {"state": state, "health": health, "restarts": restarts}})
        last = {n: {"image": self.IMAGES[n], "previous": d(a), "new": d(b)} for n, (a, b) in self.last.items()}
        return {"services": out, "blocked": None, "upgrade": {"open": self.open, "services": last} if last else None}

    def verb(self, job, name):
        self.log.append(name)
        why = self.fail.get(name)
        why = why.pop(0) if isinstance(why, list) and why else why
        if name == "compose-upgrade":
            if why:
                raise jobs.StepFailed(why)
            self.last = {n: (self.runs[n], v) for n, v in self.latest.items() if v != self.runs[n]} or self.last
            changed = [n for n, v in self.latest.items() if v != self.runs[n]]
            self.open = "upgrade" if changed else None
            if half := self.fail.get("half"):
                changed = changed[:1]
            self.runs.update({n: self.latest[n] for n in changed})
            if half:
                raise jobs.StepFailed(half)
            return [{"service": n, "result": "recreated" if n in changed else "unchanged"} for n in self.runs]
        if name == "compose-rollback":
            self.open = "rollback"
            if why:
                raise jobs.StepFailed(why)
            self.runs.update({n: a for n, (a, _) in self.last.items()})
            self.looks = {}
            self.open, self.last = None, {}
            return []
        back = bool(self.last) and all(self.runs[n] == a for n, (a, _) in self.last.items())
        self.open = None
        return [{"id": "sample", "runs": "previous" if back else "new"}]


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(status, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(jobs, "LOG_DIR", str(tmp_path / "log"))
    monkeypatch.setattr(status, "STATUS_DIR", str(tmp_path / "status"))
    b = types.SimpleNamespace(h=Helper(monkeypatch), p=registry.parse_line(f"{LINE} health=http://127.0.0.1:8900/healthz", 1),
                              tmp=tmp_path)

    def tag_digest(_self, ref):
        return d(b.h.latest["app" if ref.repo == "example/app" else "web"])
    monkeypatch.setattr(compose.Upstream, "tag_digest", tag_digest)
    monkeypatch.setattr(compose.Upstream, "contents", lambda *_a: ("", None))
    monkeypatch.setattr(poll, "git_remote_head", None)
    b.published = []

    def run(action="upgrade", **kw):
        job = jobs.Job(b.p, action, "t1", lambda _p, s: b.published.append(s), **kw)
        b.final = job.execute()
        return job.result and job.result.outcome
    b.run = run
    b.status = lambda: status.read(b.p)
    b.bad = lambda: upgrade.bad_digests(b.p)
    return b


def test_a_healthy_upgrade(box):
    box.h.latest["app"] = "v2"
    box.h.behaves["v2"] = [("running", "starting", 0), ("running", "starting", 0), ("running", "healthy", 0)]
    assert box.run() == "deployed"
    assert box.h.log == ["compose-upgrade", "compose-confirm"] and box.h.runs["app"] == "v2" and box.h.open is None
    st = box.status()
    assert (st["result"], st["failed_step"], st["hold"]) == ("deployed", None, None) and st["log"].endswith("-upgrade.log")
    assert st["compose"]["image_state"] == "current" and st["compose"]["unfinished"] is None and box.bad() == {}
    assert box.final["job"]["status"] == "succeeded" and box.final["in_progress"] is False
    assert box.published[0]["in_progress"] is True and box.published[0]["job"]["status"] == "running"
    assert not (box.tmp / "status" / "sample.deploying").exists()


def test_without_a_health_check_a_container_has_to_stay_up(box):
    box.h.latest["app"] = "v2"
    box.h.behaves["v2"] = [("running", None, 0), ("restarting", None, 1), ("running", None, 1)]
    assert box.run() == "deployed"
    assert box.h.now == 5 + upgrade.SETTLE               # counted from the restart


def test_waiting_and_failing_to_stay_up_have_their_own_words():
    w, c = upgrade._Watch(True), {"state": "running", "health": None, "restarts": 0}
    assert w.look(c, 100.0) == ("wait", "it did not stay up for 30 s") and w.progress == "up for 0 s of 30 s"
    assert w.look(c, 112.0)[0] == "wait" and w.progress == "up for 12 s of 30 s"
    assert w.look(c, 129.9)[0] == "wait" and w.progress == "up for 29 s of 30 s"
    assert w.look(c, 130.0) == ("ok", "") and w.progress is None


def test_the_log_of_a_good_upgrade_does_not_read_as_a_failure(box):
    box.h.latest["app"] = "v2"
    assert box.run() == "deployed"
    text = pathlib.Path(box.status()["log"]).read_text()
    assert text.count("waiting: app: up for 0 s of 30 s") == 1 and "did not stay up" not in text


def test_a_wait_that_runs_out_says_that_it_did_not_stay_up(box, monkeypatch):
    monkeypatch.setattr(upgrade, "HEALTH_LIMIT", 10.0)
    box.h.latest["app"] = "v2"
    box.h.behaves["v2"] = [("running", None, 0)]
    box.run()
    assert "== rolling back sample (app: it did not stay up for 30 s after 10 s)" in pathlib.Path(box.status()["log"]).read_text()


def test_nothing_new_is_current(box):
    assert box.run() == "current" and box.h.log == ["compose-upgrade"]
    assert box.status()["result"] == "current" and box.final["job"]["status"] == "succeeded"


@pytest.mark.parametrize("does, why", [
    ([("running", "starting", 0), ("running", "unhealthy", 0)], "app: its health check says unhealthy"),
    ([("running", None, 1), ("restarting", None, 3)], "app: its container keeps restarting (3 times)"),
    ([("exited", None, 0)], "app: its container is exited"),
    ([("missing", None, 0)], "app: it has no container"),
    ([("running", "starting", 0)], "app: its health check still says starting after 300 s"),
    ([("restarting", None, 1)], "app: its container is restarting after 300 s")])
def test_an_unhealthy_image_is_rolled_back(box, does, why):
    box.h.latest.update(app="v2", web="w2")
    box.h.behaves["v2"] = does
    assert box.run() == "rolled_back"
    assert box.h.runs == {"app": "v1", "web": "w1"} and box.h.log == ["compose-upgrade", "compose-rollback"]
    st = box.status()
    assert (st["result"], st["failed_step"], st["hold"]) == ("rolled_back", "verify", None)
    assert box.bad() == {GHCR: [d("v2")]}                # the other image did nothing wrong
    app = st["compose"]["services"][0]
    assert app["state"] == "behind" and "failed here before" in app["note"]
    assert box.final["job"]["error"] == f"upgrade ended rolled back: {why}"
    e = poll.upgrade_event(box.p, upgrade.Result("rolled_back", "verify", why))
    body = notify.payload(e, name="Sample")
    assert set(body) == set(notify.PAYLOAD_KEYS)
    assert (body["kind"], body["step"], body["reason"], body["log"]) == ("rolled_back", "verify", why, st["log"])


def test_the_health_url_counts(box):
    box.h.latest["app"] = "v2"
    box.h.code = 503
    assert box.run() == "rollback_failed"                # the old image does not answer there either
    reason = box.status()["hold"]["reason"]
    assert "the health URL answers 503; and then: the health URL answers 503" in reason


def test_a_crash_of_one_look_is_not_the_end(box, monkeypatch):
    box.h.latest["app"] = "v2"
    real, n = box.h.inspect, []

    def flaky(p):
        n.append(1)
        if len(n) == 4:
            raise compose.ComposeError("docker ps exited 1")
        return real(p)
    monkeypatch.setattr(compose, "inspect", flaky)
    assert box.run() == "deployed"


def test_a_rollback_that_fails_holds_the_project_and_is_loud(box):
    box.h.latest["app"] = "v2"
    box.h.behaves["v2"] = [("running", "unhealthy", 0)]
    box.h.fail["compose-rollback"] = "docker compose up of app exited 1"
    assert box.run() == "rollback_failed"
    assert box.h.log == ["compose-upgrade"] + ["compose-rollback"] * 3
    st = box.status()
    assert (st["result"], st["failed_step"]) == ("rollback_failed", "verify") and st["compose"]["unfinished"] == "rollback"
    assert st["hold"]["by"] == "cli" and "docker compose up of app exited 1" in st["hold"]["reason"]
    e = poll.upgrade_event(box.p, upgrade.Result("rollback_failed", "verify", "x"))
    assert notify.payload(e)["priority"] == "high"
    # fixed by hand: `upgrade` sees that all is well and closes it
    box.h.fail.clear()
    box.h.behaves.clear()
    assert box.run() == "deployed" and box.h.open is None
    assert box.status()["hold"] is not None              # only a person lifts that


def test_a_rollback_is_tried_again_but_never_goes_further_back(box, monkeypatch):
    box.h.latest["app"] = "v2"
    box.h.behaves["v2"] = [("running", "unhealthy", 0)]
    box.h.fail["compose-rollback"] = ["busy", None]
    assert box.run() == "rolled_back" and box.h.log.count("compose-rollback") == 2
    real = box.h.verb

    def late(job, name):                                 # it worked, but the answer came too late
        out = real(job, name)
        if name == "compose-rollback":
            raise jobs.StepFailed("doas timed out")
        return out
    monkeypatch.setattr(upgrade, "_verb", late)
    box.h.log.clear()
    box.h.fail.clear()
    assert box.run() == "rolled_back" and box.h.log.count("compose-rollback") == 1


def test_a_failure_before_the_switch(box):
    box.h.latest["app"] = "v2"
    box.h.fail["compose-upgrade"] = "not enough free space to pull the image of app"
    box.run()
    st = box.status()
    assert (st["result"], st["failed_step"]) == ("failed_before_switch", "pull") and box.h.runs["app"] == "v1"
    assert "compose-rollback" not in box.h.log
    assert "not enough free space" in box.final["job"]["error"]


def test_a_failure_half_way_is_rolled_back(box):
    box.h.latest.update(app="v2", web="w2")
    box.h.fail["half"] = "docker compose up of web exited 1"
    assert box.run() == "rolled_back" and box.status()["failed_step"] == "recreate"
    assert box.h.runs == {"app": "v1", "web": "w1"} and set(box.bad()) == {GHCR, "nginx:1.27"}


def test_install_tries_a_bad_digest_again_and_success_clears_it(box):
    box.h.latest["app"] = "v2"
    box.h.behaves["v2"] = [("running", "unhealthy", 0)]
    assert box.run() == "rolled_back" and box.bad() == {GHCR: [d("v2")]}
    box.h.behaves.clear()
    box.h.looks.clear()
    assert box.run(judge=lambda _p: None) == "deployed" and box.bad() == {}


def test_an_upgrade_that_dies_leaves_its_digest_marked(box, monkeypatch):
    box.h.latest["app"] = "v2"
    section = {**compose.look(box.p, compose.Upstream({}, lambda: T0), compose.Probe()), "checked_at": status.utcnow()}
    status.write(box.p, compose=section)

    def die(_job, _name):
        raise KeyboardInterrupt
    monkeypatch.setattr(upgrade, "_verb", die)
    with pytest.raises(KeyboardInterrupt):
        box.run()
    assert box.bad() == {GHCR: [d("v2")]}


@pytest.mark.parametrize("healthy", [True, False])
def test_an_upgrade_that_was_cut_off_is_finished(box, healthy):
    box.h.runs["app"], box.h.last, box.h.open = "v2", {"app": ("v1", "v2")}, "upgrade"
    box.h.latest["app"] = "v2"
    box.h.behaves["v2"] = [("running", "healthy" if healthy else "unhealthy", 7)]        # restarted by the reboot
    assert box.run() == ("deployed" if healthy else "rolled_back")
    assert box.h.log == ["compose-confirm" if healthy else "compose-rollback"] and box.h.open is None


def test_a_rollback_by_hand(box):
    assert box.run("rollback") is None and "no upgrade of sample is recorded" in box.final["job"]["error"]
    box.h.latest["app"] = "v2"
    box.run()
    box.h.latest["app"] = "v3"                           # published since, and not tried
    assert box.run("rollback") == "rolled_back" and box.h.runs["app"] == "v1"
    assert box.bad() == {GHCR: [d("v2")]} and box.status()["failed_step"] == "manual"
    assert box.final["job"]["status"] == "succeeded"


def test_only_a_rollback_by_hand_that_works_is_no_news(box, monkeypatch):
    said = []
    monkeypatch.setattr(notify, "publish", lambda _env, events, **_kw: said.append([e.kind for e in events]))
    for outcome, step in (("rolled_back", "manual"), ("rollback_failed", "manual"), ("rolled_back", "verify"), ("current", None)):
        poll.tell({}, box.p, types.SimpleNamespace(result=upgrade.Result(outcome, step)), {"sample": box.p})
    poll.tell({}, box.p, types.SimpleNamespace(result=None), {"sample": box.p})
    assert said == [[], ["rollback_failed"], ["rolled_back"], [], []]


def test_a_hold_stops_install_but_not_the_command_line(box):
    box.h.latest["app"] = "v2"
    holds.set(box.p, "wait", "cli")
    box.run(judge=lambda _p: None)
    assert box.h.log == [] and "the project is held (wait)" in box.final["job"]["error"]
    assert box.run() == "deployed"


def test_no_pull_while_a_build_runs_and_no_build_during_a_pull(box, monkeypatch):
    monkeypatch.setattr(jobs, "BUILD_LOCK_WAIT", 0)
    lock = jobs.FileLock(str(box.tmp / "state" / "build.lock"))
    assert lock.acquire()
    box.run()
    assert box.h.log == [] and "global job lock" in box.final["job"]["error"]
    lock.release()
    held = []
    real = box.h.verb
    monkeypatch.setattr(upgrade, "_verb", lambda job, name: (held.append(lock.acquire()), real(job, name))[1])
    assert box.run() == "current" and held == [False]


def test_the_verb_says_what_the_root_helper_said(box, tmp_path, monkeypatch):
    doas = tmp_path / "doas"
    doas.write_text("#!/bin/sh\necho \"$*\"\necho '{\"service\": \"app\", \"result\": \"unchanged\"}'\n"
                    "[ $3 = compose-upgrade ] || { echo 'ha-deploy-root: it is broken' >&2; exit 1; }\n")
    doas.chmod(0o755)
    monkeypatch.setattr(upgrade, "DOAS", str(doas))
    job = jobs.Job(box.p, "upgrade", "t", lambda *_a: None)
    assert VERB(job, "compose-upgrade") == [{"service": "app", "result": "unchanged"}]
    with pytest.raises(jobs.StepFailed, match="^it is broken$"):
        VERB(job, "compose-confirm")


# ---------------------------------------------------------------- who starts one: the poll

@pytest.fixture
def auto(world, monkeypatch):  # noqa: F811
    """The poll of test_compose.py with auto=yes and an upgrade that only takes notes."""
    world.projects = registry.parse(f"{LINE} health=http://127.0.0.1:8900/healthz auto=yes")
    world.p = world.projects["sample"]
    world.started, world.outcome = [], upgrade.Result("deployed")

    def upgrader(p):
        world.started.append(world.t)
        if isinstance(world.outcome, Exception):
            raise world.outcome
        return world.outcome
    plain = world.run
    world.run = lambda **kw: plain(**{"upgrader": upgrader, **kw})
    world.kinds = lambda: [e.kind for e in world.run()]
    world.heart = lambda: json.loads((world.tmp / "status" / "heartbeat.json").read_text())
    world.run()
    world.move()
    return world


def test_auto_waits_for_two_sightings_an_hour_apart(auto):
    assert auto.kinds() == ["image_available"] and auto.started == []
    auto.t += HOUR - 300
    assert auto.kinds() == [] and auto.started == []
    auto.t += 300
    assert auto.kinds() == ["deployed"] and auto.started == [auto.t]


def test_a_digest_that_changes_starts_over(auto):
    auto.run()
    auto.move("v3")
    assert auto.kinds() == ["image_available"] and auto.started == []
    auto.t += HOUR
    auto.run()
    assert len(auto.started) == 1


def test_the_registry_is_asked_again_right_before(auto):
    auto.run()
    auto.t += HOUR - 1
    auto.run()                                           # the answer is not an hour old yet
    auto.server.tags["ghcr/example/app:latest"] = auto.old       # taken back meanwhile
    auto.t += 1
    auto.run()
    assert auto.started == []


def test_fresh_sightings_inside_the_hour_install_nothing(auto):
    assert [e.kind for e in auto.run(fresh=True)] == ["image_available"]
    auto.t += 60
    assert auto.run(fresh=True) == [] and auto.started == []
    auto.t += HOUR - 60
    auto.run()                                           # the first sighting is an hour old now
    assert auto.started == [auto.t]


def test_without_auto_the_poll_only_reports(auto):
    auto.projects = registry.parse(LINE)
    for _ in range(4):
        auto.t += HOUR
        auto.run()
    assert auto.started == []


def test_a_hold_stops_auto_and_is_remembered_after_three_days(auto):
    holds.set(auto.p, "wait", "cli", now=lambda: poll._iso(auto.t))
    kinds = []
    for _ in range(4):
        kinds += auto.kinds()
        auto.t += 25 * HOUR
    assert auto.started == [] and kinds == ["image_available", "stale_hold"]
    holds.clear(auto.p)
    auto.run()
    assert len(auto.started) == 1


def test_a_bad_digest_is_left_alone_until_the_tag_moves(auto):
    upgrade._mark(auto.p, {GHCR: {auto.new}})
    for _ in range(3):
        auto.run()
        auto.t += HOUR
    assert auto.started == [] and upgrade.bad_digests(auto.p) == {GHCR: [auto.new]}
    assert "failed here before" in auto.section()["services"][0]["note"]
    auto.move("v3")
    auto.run()
    assert upgrade.bad_digests(auto.p) == {} and auto.section()["services"][0]["note"] is None
    auto.t += HOUR
    auto.run()
    assert len(auto.started) == 1


@pytest.mark.parametrize("change, reason", [
    (lambda w: setattr(w.probe, "blocked", "the container of app was created from two files"), "upgrade_refused"),
    (lambda w: w.probe.services["sample"][0].update(edited=True), "compose_edited"),
    (lambda w: w.probe.services["sample"][0]["container"].update(health="unhealthy"), None),
    (lambda w: w.probe.services["sample"][0]["container"].update(state="exited"), None),
    (lambda w: setattr(w.probe, "code", 503), None)])
def test_auto_does_not_start_on_a_project_it_could_not_judge(auto, change, reason):
    change(auto)
    events = auto.run()
    auto.t += HOUR
    events += auto.run()
    assert auto.started == []
    assert [e.fields["reason"] for e in events if e.kind == "stuck"] == ([reason] if reason else [])
    assert auto.heart()["problems"] == ([f"sample:{reason}"] if reason else [])


def test_the_events_of_an_upgrade_the_poll_started(auto):
    auto.run()
    auto.t += HOUR
    auto.outcome = upgrade.Result("rollback_failed", "verify", "app: it is gone")
    event, = auto.run()
    assert (event.kind, event.fields["step"], event.fields["reason"]) == ("rollback_failed", "verify", "app: it is gone")
    assert auto.heart()["problems"] == ["sample:rollback_failed"] and auto.heart()["ok"] is False
    auto.outcome = jobs.Busy("x")
    assert auto.run() == []
    auto.outcome = jobs.StepFailed("cannot tell")
    assert [e.fields["reason"] for e in auto.run()] == ["upgrade_refused"]
    assert [e.kind for e in auto.run(dry_run=True)] == ["would_upgrade"]


@pytest.mark.parametrize("extra", ["", " auto=yes"])
def test_the_poll_finishes_what_was_cut_off(auto, extra):
    auto.projects = registry.parse(LINE + extra)
    auto.probe.upgrade = {"open": "upgrade", "services": {}}
    holds.set(auto.p, "wait", "cli")
    auto.run()
    assert len(auto.started) == 1 and auto.section()["unfinished"] == "upgrade"
    status.write(auto.p, result="rollback_failed", failed_step="verify")
    auto.run()                                           # that one waits for a person
    assert len(auto.started) == 1 and "sample:rollback_failed" in auto.heart()["problems"]


def test_run_upgrade_is_a_job_like_any_other(box, monkeypatch):
    box.h.latest["app"] = "v2"
    assert poll.run_upgrade(box.p).outcome == "deployed"
    last = jobs.StateStore(box.p).load()["last"]
    assert (last["status"], last["action"]) == ("succeeded", "upgrade") and last["request_id"].startswith("poll-")
    lock = jobs.FileLock(str(box.tmp / "state" / "sample" / "lock"))
    assert lock.acquire()
    with pytest.raises(jobs.Busy):
        poll.run_upgrade(box.p)


# ---------------------------------------------------------------- the Install button

def press(w, body=None, retain=False):
    """What Home Assistant sends for the payload it was given by discovery."""
    c = discovery.components(w.p, "homelab/deploy")["sample_image_update"]
    body = c["pl_inst"] if body is None else json.dumps(body)
    return validate(c["cmd_t"], body.encode(), retain, w.projects, time.time(), offer=compose.offer)


def test_install_is_good_for_the_update_it_was_shown_for_and_once(auto):
    auto.run()
    cmd = press(auto)
    assert isinstance(cmd, Command) and (cmd.project, cmd.action) == ("sample", "upgrade")
    old = json.loads(discovery.components(auto.p, "homelab/deploy")["sample_image_update"]["pl_inst"])
    assert isinstance(press(auto, old), Command)
    status.write(auto.p, result="rolled_back")           # the upgrade it started is over
    assert "no such update" in press(auto, old).reason and isinstance(press(auto), Command)
    old = json.loads(discovery.components(auto.p, "homelab/deploy")["sample_image_update"]["pl_inst"])
    auto.move("v3")
    auto.run()
    assert "no such update" in press(auto, old).reason and isinstance(press(auto), Command)


def test_what_install_does_not_accept(auto):
    assert "no such update" in press(auto).reason        # nothing waits yet
    auto.run()
    good = {"action": "upgrade", "request_id": "ha-install", "offer": compose.offer(auto.p)}
    assert isinstance(press(auto, good), Command)
    assert "retained" in press(auto, good, retain=True).reason
    for change in ({"offer": None}, {"offer": ""}, {"offer": "none"}, {"offer": ["x"]}, {"action": "rollback"},
                   {"ts": time.time() - 60}, {"request_id": None}):
        assert isinstance(press(auto, {**good, **change}), Rejection), change
    auto.projects["app"] = registry.parse_line("app name=App src=/srv/apps/p recipe=copy files=a service=p dest=/opt/p", 1)
    r = validate("homelab/deploy/app/set", json.dumps({**good, "action": "deploy"}).encode(), False, auto.projects, 0,
                 offer=compose.offer)
    assert "ts" in r.reason                              # only a compose project takes an offer


def test_the_offer_goes_out_again_when_it_changes(auto):
    before = notify.states(auto.projects)
    auto.run()
    broker = Broker()
    notify.publish({}, [], lambda _env: broker, projects=auto.projects,
                   republish=notify.changed_since(before, auto.projects))
    topic, body, retain = broker.sent[-1]
    assert (topic, retain) == ("homeassistant/device/ha_deploy/config", True)
    assert json.loads(body["cmps"]["sample_image_update"]["pl_inst"])["offer"] == compose.offer(auto.p)
    assert "self_update" in body["cmps"]


def test_the_listener_runs_it_and_tells_everybody(box, monkeypatch):
    lst = object.__new__(listener.Listener)
    lst.projects, lst.env, lst.base = {"sample": box.p}, {}, "homelab/deploy"
    lst.running, lst.ended, lst.accepted, lst.lock, lst.max_age = {}, {}, {}, listener.threading.Lock(), 30.0
    lst.disc_prefix, lst.reject_from, lst.reject_seen = "homeassistant", float("-inf"), 0
    lst.client, broker = Broker(), Broker()
    lst.pool = types.SimpleNamespace(submit=lambda fn, *a: fn(*a))
    monkeypatch.setattr(notify, "_paho_client", lambda _env: broker)
    box.h.latest["app"] = "v2"
    box.h.behaves["v2"] = [("running", "unhealthy", 0)]
    section = compose.look(box.p, compose.Upstream({}, lambda: T0), compose.Probe())
    status.write(box.p, compose={**section, "checked_at": status.utcnow()})
    body = json.dumps({"action": "upgrade", "request_id": "ha-install", "offer": compose.offer(box.p)}).encode()

    def send(payload, retain=False):
        lst.on_message(None, None, types.SimpleNamespace(topic="homelab/deploy/sample/set", payload=payload, retain=retain))
    send(body, retain=True)
    assert box.h.log == [] and "retained" in lst.client.sent[-1][1]["rejected"]["reason"]
    send(body)
    assert box.h.log == ["compose-upgrade", "compose-rollback"]
    sent = {t: b for t, b, _ in broker.sent}
    event = sent["homelab/deploy/sample/event"]
    assert (event["kind"], event["reason"]) == ("rolled_back", "app: its health check says unhealthy")
    assert sent["homelab/deploy/sample/state"]["result"] == "rolled_back"
    assert "homeassistant/device/ha_deploy/config" in sent
    send(body)                                           # delivered twice
    assert box.h.log == ["compose-upgrade", "compose-rollback"]
    assert "no such update" in lst.client.sent[-1][1]["rejected"]["reason"]


# ---------------------------------------------------------------- the command line

@pytest.fixture
def shell(box, monkeypatch):
    monkeypatch.setattr(cli.registry, "load", lambda _path: {"sample": box.p})
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(cli, "ENV_FILE", str(box.tmp / "none"))
    return box


def test_run_upgrade_and_rollback(shell, capsys):
    shell.h.latest["app"] = "v2"
    assert cli.main(["run", "sample", "upgrade"]) == 0
    assert "sample: deployed" in capsys.readouterr().out and shell.h.runs["app"] == "v2"
    assert cli.main(["run", "sample", "rollback"]) == 0 and shell.h.runs["app"] == "v1"
    assert cli.main(["run", "sample", "rollback"]) == 1
    capsys.readouterr()
    assert cli.main(["run", "sample", "deploy"]) == 2
    assert "its actions are status, upgrade, rollback" in capsys.readouterr().err


def test_upgrade_is_only_for_compose_projects(shell, monkeypatch, capsys):
    plain = registry.parse("app name=App src=/srv/apps/p recipe=copy files=a service=p dest=/opt/p")
    monkeypatch.setattr(cli.registry, "load", lambda _path: plain)
    assert cli.main(["run", "app", "upgrade"]) == 2 and "recipe project" in capsys.readouterr().err


def test_hold_and_release(shell, capsys):
    assert cli.main(["hold", "sample", "--reason", "busy week"]) == 0 and holds.get(shell.p)["reason"] == "busy week"
    assert notify.hold_payload(shell.p) == "ON"
    assert cli.main(["release", "sample"]) == 0 and holds.get(shell.p) is None


def test_status_and_doctor_name_what_stands_in_the_way(command, capsys):  # noqa: F811
    why = "the container of app was created from /opt/sample/compose.yaml and /opt/sample/compose.override.yaml"
    command.probe.blocked = why
    command.probe.upgrade = {"open": "upgrade", "services": {}}
    command.probe.services["sample"][0]["edited"] = True
    command.run()
    holds.set(command.p, "wait", "cli")
    assert cli.main(["status", "sample"]) == 0
    out = capsys.readouterr().out
    for text in (f"an upgrade would be refused: {why}", "the last upgrade was not finished", "the compose file changed since",
                 "held since"):
        assert text in out
    assert cli._doctor_compose(command.p, command.t)[0] == "WARN"
    command.probe.upgrade = None
    command.run()
    level, text = cli._doctor_compose(command.p, command.t)
    assert level == "WARN" and why in text and "(held)" in text
    status.write(command.p, result="rollback_failed")
    assert cli._doctor_compose(command.p, command.t)[0] == "FAIL"
