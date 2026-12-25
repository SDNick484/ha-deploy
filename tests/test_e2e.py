"""End-to-end: real git repos, a real mosquitto, the real listener and jobs.

Only the privileged edges are shimmed: doas just execs its arguments, the root
helper's promote runs in-process against a temp /opt, and rc-service is a stub.
Skipped when mosquitto isn't installed.
"""
import http.server
import json
import os
import shutil
import socket
import subprocess
import threading
import time

import pytest

mqtt = pytest.importorskip("paho.mqtt.client")
MOSQUITTO = shutil.which("mosquitto") or "/usr/sbin/mosquitto"
pytestmark = pytest.mark.skipif(not os.path.exists(MOSQUITTO), reason="mosquitto not installed")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def sh(*args, cwd=None):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, files, msg):
    for path, text in files.items():
        full = os.path.join(repo, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(text)
    sh("git", "add", "-A", cwd=repo)
    sh("git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", msg, cwd=repo)
    return sh("git", "rev-parse", "HEAD", cwd=repo)


@pytest.fixture
def world(tmp_path, monkeypatch):
    import hadeploy
    from hadeploy import cli, jobs, listener, registry, rootctl, status

    root = tmp_path
    state, logs, rtmp, backups = (str(root / d) for d in ("state", "log", "roottmp", "backups"))
    for d in (state, logs):
        os.makedirs(d)
    # shims: doas -> exec args; rc-service -> record + succeed
    shims = root / "shims"
    shims.mkdir()
    (shims / "doas").write_text('#!/bin/sh\n[ "$1" = -n ] && shift\nexec "$@"\n')
    calls = root / "rc-calls"
    (shims / "rc-service").write_text(f'#!/bin/sh\necho "$@" >> {calls}\necho " * status: started"\n')
    for f in ("doas", "rc-service"):
        os.chmod(shims / f, 0o755)
    monkeypatch.setenv("PATH", f"{shims}:{os.environ['PATH']}")

    # origin repo + deploy checkout
    origin, src = str(root / "origin"), str(root / "srv" / "apps" / "demo")
    os.makedirs(origin)
    sh("git", "init", "-q", "-b", "main", cwd=origin)
    c1 = commit(origin, {"app.py": "v1\n", "static/a.css": "a\n", "installer/build.sh": "x\n"}, "c1")
    sh("git", "clone", "-q", origin, src)

    dest = str(root / "opt" / "demo")
    health_port = free_port()

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/healthz" else 404)
            self.end_headers()

        def log_message(self, *a):
            pass
    httpd = http.server.HTTPServer(("127.0.0.1", health_port), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    reg_path = root / "projects.conf"
    reg_path.write_text(
        f'demo name="Demo" recipe=copy src=/srv/apps/demo dest=/opt/demo service=demo '
        f'health=http://127.0.0.1:{health_port}/healthz files="app.py static"\n')
    real_parse = registry.parse

    def parse_and_relocate(text):   # registry insists on /srv and /opt; point them into tmp
        out = {}
        for k, p in real_parse(text).items():
            out[k] = p.__class__(**{**p.__dict__, "src": src, "dest": dest})
        return out
    load = lambda path=None: parse_and_relocate(reg_path.read_text())  # noqa: E731

    for mod in (jobs, listener, cli):
        for name, val in (("STATE_DIR", state), ("LOG_DIR", logs), ("RC_SERVICE", str(shims / "rc-service"))):
            if hasattr(mod, name):
                monkeypatch.setattr(mod, name, val)
    for name, val in (("STATE_DIR", state), ("ROOT_TMP", rtmp), ("BACKUP_DIR", backups)):
        monkeypatch.setattr(rootctl, name, val)
    monkeypatch.setattr(status, "STATUS_DIR", str(tmp_path / "status"))   # the listener writes registry.json
    monkeypatch.setattr(registry, "load", load)
    monkeypatch.setattr(rootctl.reg, "load", load)
    monkeypatch.setattr(jobs.Job, "promote", lambda self: (self.log("promote (in-process)"), rootctl.promote(self.p.id)))
    monkeypatch.setattr(jobs, "HEALTH_WAIT", 5)
    monkeypatch.setattr(jobs, "DOAS", str(shims / "doas"))

    # broker
    port = free_port()
    conf = root / "mosq.conf"
    conf.write_text(f"listener {port} 127.0.0.1\nallow_anonymous true\npersistence false\n")
    broker = subprocess.Popen([MOSQUITTO, "-c", str(conf)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.5)
    env = {"MQTT_HOST": "127.0.0.1", "MQTT_PORT": str(port), "MQTT_USER": "ha-deploy", "MQTT_PASSWORD": "x"}
    yield type("W", (), dict(root=root, origin=origin, src=src, dest=dest, c1=c1, env=env, port=port,
                            jobs=jobs, listener=listener, cli=cli, calls=calls, reg_path=reg_path,
                            hadeploy=hadeploy, load=load))
    broker.terminate()
    httpd.shutdown()


def run(w, action):
    p = w.load()["demo"]
    return w.jobs.Job(p, action, f"t-{action}", lambda *_: None).execute()


def test_job_flow(world):
    w = world
    st = run(w, "status")
    assert st["status"] == "succeeded" and st["behind"] == 0 and st["services"] == {"demo": "started"}

    st = run(w, "deploy")                       # no baseline yet
    assert st["status"] == "failed" and "baseline" in st["error"]

    p = w.load()["demo"]
    w.jobs.StateStore(p).update(deployed_sha=w.c1)
    c2 = commit(w.origin, {"app.py": "v2\n"}, "c2")
    st = run(w, "deploy")
    assert st["status"] == "succeeded", (st["error"], st["log"][-6:])
    assert open(os.path.join(w.dest, "app.py")).read() == "v2\n"
    assert not os.path.exists(os.path.join(w.dest, "installer"))
    assert json.load(open(os.path.join(w.dest, ".ha-deploy.json")))["sha"] == c2
    assert "demo restart" in w.calls.read_text()
    saved = w.jobs.StateStore(p).load()
    assert saved["deployed_sha"] == c2 and saved["prev_sha"] == w.c1

    commit(w.origin, {"installer/build.sh": "y\n", "app.py": "v3\n"}, "c3")
    st = run(w, "deploy")                       # guard trips; nothing promoted
    assert st["status"] == "failed" and "installer" in st["error"]
    assert open(os.path.join(w.dest, "app.py")).read() == "v2\n"

    sh("git", "reset", "-q", "--hard", c2, cwd=w.src)  # back to the deployed commit
    st = run(w, "rollback")
    assert st["status"] == "succeeded", (st["error"], st["log"][-6:])
    assert open(os.path.join(w.dest, "app.py")).read() == "v1\n"
    assert w.jobs.StateStore(p).load()["deployed_sha"] == w.c1

    st = run(w, "rollback")                     # nothing left to roll back to
    assert st["status"] == "failed" and "no previous deploy" in st["error"]

    open(os.path.join(w.src, "app.py"), "w").write("local edit\n")
    st = run(w, "pull")
    assert st["status"] == "failed" and "local changes" in st["error"]


def test_listener_end_to_end(world):
    w = world
    states, disc, avail = {}, {}, []
    got = threading.Event()
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="tester")

    def on_msg(_c, _u, m):
        if m.topic.startswith("homeassistant/device/"):
            disc["topic"] = m.topic
            disc["payload"] = json.loads(m.payload)
        elif m.topic.endswith("/state"):
            states.setdefault(m.topic, []).append(json.loads(m.payload))
            got.set()
        elif m.topic.endswith("availability"):
            disc["avail"] = m.payload.decode()
            avail.append(disc["avail"])
    c.on_message = on_msg
    c.connect("127.0.0.1", w.port)
    c.subscribe([("homelab/deploy/#", 1), ("homeassistant/device/#", 1)])
    c.loop_start()

    # A retained command left on the broker before the listener starts must be refused.
    c.publish("homelab/deploy/demo/set", json.dumps({"action": "deploy", "request_id": "ret-1",
                                                      "ts": time.time()}), qos=1, retain=True).wait_for_publish()
    monkey_reg = w.listener.registry
    lst = w.listener.Listener({**w.env, "DEVICE_ID": "rack2_deploy", "DEVICE_NAME": "Rack 2 Deploy"})
    lst.projects = monkey_reg.load()
    t = threading.Thread(target=lst.serve, daemon=True)
    t.start()

    def wait_for(pred, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            for s in states.get("homelab/deploy/demo/state", []):
                if pred(s):
                    return s
            time.sleep(0.2)
        raise AssertionError(f"timed out; states seen: {states.get('homelab/deploy/demo/state')}")

    s = wait_for(lambda s: s.get("rejected") and "retained" in s["rejected"]["reason"])
    assert s["status"] != "running"
    assert disc["topic"] == "homeassistant/device/rack2_deploy/config"
    assert disc["payload"]["dev"] | {"sw": ""} == {"ids": ["rack2_deploy"], "name": "Rack 2 Deploy",
                                                 "mf": "SDNick484", "mdl": "ha-deploy", "sw": ""}
    assert disc["payload"]["cmps"]["demo_btn_status"]["unique_id"] == "rack2_deploy_demo_status"
    assert disc.get("avail") == "online"
    c.publish("homelab/deploy/demo/set", b"", qos=1, retain=True).wait_for_publish()   # clear it

    pub = lambda d: c.publish("homelab/deploy/demo/set", json.dumps(d), qos=1).wait_for_publish()  # noqa: E731
    pub({"action": "status", "request_id": "old-1", "ts": time.time() - 120})
    wait_for(lambda s: s.get("rejected") and "stale" in s["rejected"]["reason"])
    pub({"action": "explode", "request_id": "bad-1", "ts": time.time()})
    wait_for(lambda s: s.get("rejected") and "unknown action" in s["rejected"]["reason"])
    c.publish("homelab/deploy/ghost/set", json.dumps({"action": "status", "request_id": "g", "ts": time.time()}),
              qos=1).wait_for_publish()

    pub({"action": "status", "request_id": "ok-1", "ts": time.time()})
    s = wait_for(lambda s: s.get("request_id") == "ok-1" and s["status"] == "succeeded")
    assert s["services"] == {"demo": "started"}
    assert s["log"] == [] and "service demo: started" in open(s["logfile"]).read()   # output stays here

    # Rendered exactly like HA would render the button's command_template.
    tpl = disc["payload"]["cmps"]["demo_btn_status"]["cmd_tpl"]
    now = time.time()
    rendered = (tpl.replace("{{ now().timestamp() | int }}", str(int(now)))
                   .replace("{{ now().microsecond }}", "424242")
                   .replace("{{ now().timestamp() }}", repr(now)))
    c.publish("homelab/deploy/demo/set", rendered, qos=1).wait_for_publish()
    wait_for(lambda s: s.get("request_id") == f"ha-{int(now)}-424242" and s["status"] == "succeeded")

    # Busy: a second command while the first is still running is refused.
    w.jobs.StateStore(w.load()["demo"]).update(deployed_sha=w.c1)
    commit(w.origin, {"app.py": "v2\n"}, "c2")
    orig = w.jobs.Job.do_pull

    def slow_pull(self):
        time.sleep(2)
        orig(self)
    w.jobs.Job.do_pull = slow_pull
    try:
        pub({"action": "deploy", "request_id": "dep-1", "ts": time.time()})
        time.sleep(0.5)
        pub({"action": "restart", "request_id": "dep-2", "ts": time.time()})
        wait_for(lambda s: s.get("rejected") and "busy" in s["rejected"]["reason"])
        s = wait_for(lambda s: s.get("request_id") == "dep-1" and s["status"] == "succeeded", 30)
        assert s["deployed_sha"] == sh("git", "rev-parse", "HEAD", cwd=w.origin)
    finally:
        w.jobs.Job.do_pull = orig

    # Listener's connection drops uncleanly -> the broker publishes its LWT "offline";
    # paho then reconnects and the listener republishes "online".
    lst.client.loop_stop()
    lst.client.socket().close()
    end = time.time() + 10
    while time.time() < end and "offline" not in avail:
        time.sleep(0.2)
    assert "offline" in avail
    lst.stop.set()
    c.loop_stop()


def test_listener_comes_online_with_one_projects_state_damaged(world):
    """A cut-short state.json for one project must not keep the device unavailable or hide the
    other project's state."""
    w = world
    demo = w.load()["demo"]
    other = demo.__class__(**{**demo.__dict__, "id": "other", "name": "Other"})
    for p in (demo, other):
        w.jobs.StateStore(p).update(deployed_sha=w.c1)
    with open(w.jobs.StateStore(demo).path, "w") as f:
        f.write('{"deployed_sha": "')              # what a crash between write and rename leaves
    seen = {}
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="damage-tester")
    c.on_message = lambda _c, _u, m: seen.__setitem__(m.topic, m.payload.decode())
    c.connect("127.0.0.1", w.port)
    c.subscribe("homelab/deploy/#", 1)
    c.loop_start()
    lst = w.listener.Listener({**w.env})
    lst.projects = {"demo": demo, "other": other}
    threading.Thread(target=lst.serve, daemon=True).start()
    end = time.time() + 15
    while time.time() < end and not {"homelab/deploy/availability", "homelab/deploy/other/state"} <= seen.keys():
        time.sleep(0.1)
    try:
        assert seen.get("homelab/deploy/availability") == "online"
        assert json.loads(seen["homelab/deploy/other/state"])["deployed_sha"] == w.c1
        assert json.loads(seen["homelab/deploy/demo/state"])["deployed_sha"] is None
        assert os.path.exists(w.jobs.StateStore(demo).path + ".damaged")
    finally:
        lst.stop.set()
        c.loop_stop()


def test_event_through_the_real_broker(world):
    """notify.publish with the real paho client: an event arrives unretained on the event topic, and
    the retained state topic for the project is there for a client that connects afterwards."""
    from hadeploy import notify, poll
    w = world
    seen = {}
    got = threading.Event()
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="event-tester")

    def on_msg(_c, _u, m):
        seen[m.topic] = (json.loads(m.payload), bool(m.retain))
        got.set()
    c.on_message = on_msg
    c.connect("127.0.0.1", w.port)
    c.subscribe("homelab/deploy/+/event", 1)
    c.loop_start()
    time.sleep(0.3)

    ev = poll.Event("rollback_failed", "demo", {"sha": w.c1, "previous": "f" * 40, "step": "restore",
                                                "log": "/var/log/ha-deploy/demo/x-deploy.log"})
    assert notify.publish(w.env, [ev, poll.Event("stuck", None, {"reason": "lock_held", "detail": "x"})],
                          projects=w.load()) == 2
    end = time.time() + 10
    while time.time() < end and len(seen) < 2:
        time.sleep(0.1)
    body, retained = seen["homelab/deploy/demo/event"]
    assert retained is False                                        # delivered live, not a retained copy
    assert body["kind"] == "rollback_failed" and body["priority"] == "high" and body["name"] == "Demo"
    assert body["sha7"] == w.c1[:7] and body["step"] == "restore" and set(body) == set(notify.PAYLOAD_KEYS)
    assert seen["homelab/deploy/deployer/event"][0]["project"] is None
    c.loop_stop()

    # a late subscriber gets the retained state, and no event: events are never retained
    late = {}
    c2 = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="late-tester")
    c2.on_message = lambda _c, _u, m: late.setdefault(m.topic, (m.payload, bool(m.retain)))
    c2.connect("127.0.0.1", w.port)
    c2.subscribe("homelab/deploy/#", 1)
    c2.loop_start()
    time.sleep(1)
    c2.loop_stop()
    assert set(late) == {"homelab/deploy/demo/state"} and late["homelab/deploy/demo/state"][1] is True
    assert json.loads(late["homelab/deploy/demo/state"][0])["status"] == "idle"


def test_the_publisher_survives_a_broker_that_is_not_there(world):
    from hadeploy import notify, poll
    dead = {**world.env, "MQTT_PORT": str(free_port())}              # nothing listens on it
    ev = poll.Event("stuck", None, {"reason": "lock_held", "detail": "x"})
    assert notify.publish(dead, [ev], projects=world.load()) == 0


def test_listener_hold_round_trip(world, monkeypatch):
    """The Home Assistant switch against a real broker: ON holds (by "ha"), OFF releases, a retained
    command is dropped, repeating a command changes nothing, and the CLI path republishes the state."""
    from hadeploy import holds, notify, registry, status
    w = world
    monkeypatch.setattr(status, "STATUS_DIR", str(w.root / "status"))
    p = registry.parse_line('rel name="Rel" mode=release repo=example/app src=/srv/apps/rel dest=/opt/rel '
                            'service=rel user=rel health=http://127.0.0.1:1/healthz', 1)
    seen = []                                  # (topic, payload, retain) in arrival order
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="hold-tester")
    c.on_message = lambda _c, _u, m: seen.append((m.topic, m.payload.decode(), bool(m.retain)))
    c.connect("127.0.0.1", w.port)
    c.subscribe("homelab/deploy/rel/#", 1)
    c.loop_start()

    # A retained ON left on the broker before the listener starts is replayed to it on subscribe,
    # flagged retained, and must be refused. (A live message reaches a subscriber unflagged, so this
    # is the only way a retained command can reach the listener, and the only case to test.)
    c.publish("homelab/deploy/rel/hold/set", "ON", qos=1, retain=True).wait_for_publish()
    lst = w.listener.Listener({**w.env})
    lst.projects = {"rel": p}
    t = threading.Thread(target=lst.serve, daemon=True)
    t.start()

    def hold_states():
        return [pl for tp, pl, _r in seen if tp == "homelab/deploy/rel/hold/state"]

    def wait_for(pred, what, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            if pred():
                return
            time.sleep(0.1)
        raise AssertionError(f"timed out waiting for {what}; seen: {seen[-6:]}")

    cmd = lambda payload, retain=False: c.publish("homelab/deploy/rel/hold/set", payload, qos=1,   # noqa: E731
                                                   retain=retain).wait_for_publish()
    wait_for(lambda: any(tp == "homelab/deploy/rel/state" and '"retained message' in pl for tp, pl, _r in seen),
             "the rejection of the retained command")
    assert holds.get(p) is None
    c.publish("homelab/deploy/rel/hold/set", b"", qos=1, retain=True).wait_for_publish()   # clear it
    wait_for(lambda: hold_states() == ["OFF"], "the initial hold state")

    cmd("ON")
    wait_for(lambda: hold_states()[-1:] == ["ON"], "ON")
    h = holds.get(p)
    assert h["by"] == "ha" and h["reason"] == "Home Assistant switch"
    assert status.read(p)["hold"] == h

    cmd("ON")                                  # idempotent: same hold, the same state again
    wait_for(lambda: hold_states()[-2:] == ["ON", "ON"], "the second ON")
    assert holds.get(p) == h

    cmd("OFF")
    wait_for(lambda: hold_states()[-1:] == ["OFF"], "OFF")
    assert holds.get(p) is None and status.read(p)["hold"] is None

    cmd("MAYBE")
    time.sleep(0.5)
    assert holds.get(p) is None and hold_states()[-1] == "OFF"

    # what `ha-deploy hold` does from a shell: set it, then tell the broker through notify
    holds.set(p, "vendor outage", "cli")
    assert notify.publish_state(w.env, [p]) is True
    wait_for(lambda: hold_states()[-1:] == ["ON"], "the CLI's hold state")
    holds.clear(p)
    assert notify.publish_state(w.env, [p]) is True
    wait_for(lambda: hold_states()[-1:] == ["OFF"], "the CLI's release")

    # the hold state is retained: a client that connects now is told it, flagged retained
    late = []
    c2 = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="late-hold-tester")
    c2.on_message = lambda _c, _u, m: late.append((m.topic, m.payload.decode(), bool(m.retain)))
    c2.connect("127.0.0.1", w.port)
    c2.subscribe("homelab/deploy/rel/hold/state", 1)
    c2.loop_start()
    wait_for(lambda: late == [("homelab/deploy/rel/hold/state", "OFF", True)], "the retained hold state")
    c2.loop_stop()

    lst.stop.set()
    c.loop_stop()


def test_an_event_missed_while_the_broker_was_away_arrives_on_the_next_run(world):
    from hadeploy import notify, poll
    w = world
    dead = {**w.env, "MQTT_PORT": str(free_port())}
    ev = poll.Event("rollback_failed", "demo", {"sha": w.c1, "step": "restore"})
    assert notify.publish(dead, [ev], projects=w.load()) == 0
    queued = json.load(open(os.path.join(w.jobs.STATE_DIR, "outbox.json")))
    assert len(queued) == 1 and queued[0]["payload"]["kind"] == "rollback_failed"

    got = []
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="outbox-tester")
    c.on_message = lambda _c, _u, m: got.append(json.loads(m.payload))
    c.connect("127.0.0.1", w.port)
    c.subscribe("homelab/deploy/+/event", 1)
    c.loop_start()
    time.sleep(0.3)
    assert notify.publish(w.env, [], projects=w.load()) == 1           # an idle run, broker back
    end = time.time() + 10
    while time.time() < end and not got:
        time.sleep(0.1)
    c.loop_stop()
    assert got and got[0]["at"] == queued[0]["payload"]["at"] and got[0]["priority"] == "high"
    assert not os.path.exists(os.path.join(w.jobs.STATE_DIR, "outbox.json"))
