"""One-shot MQTT events from the poll (hadeploy/notify.py). The broker is a recorder passed in as
the client factory; nothing here opens a socket. The real broker is exercised in test_e2e.py."""
import json
import logging
import os
import re
import types

import pytest

from hadeploy import cli, holds, jobs, listener, mqttclient, notify, poll, registry, status
from hadeploy.poll import Event

OLD, NEW = "a" * 40, "b" * 40
LOG = "/var/log/ha-deploy/sample/20261203-100000-deploy.log"
REL = ('sample name="Sample App" mode=release repo=example/app src=/srv/apps/app dest=/opt/sample '
       'service=sample user=sample health=http://127.0.0.1:8900/healthz')
KEYS = {"kind", "project", "name", "sha7", "previous7", "step", "reason", "log", "priority", "at"}
ENV = {"MQTT_HOST": "192.0.2.10", "MQTT_USER": "ha-deploy", "MQTT_PASSWORD": "hunter2-not-real"}


class Recorder:
    """Stands in for a connected paho client: records publishes, reports them as delivered."""

    def __init__(self, delivered=True):
        self.sent, self.closed, self.delivered = [], False, delivered

    def publish(self, topic, payload, qos=0, retain=False):
        self.sent.append((topic, payload, qos, retain))
        return types.SimpleNamespace(wait_for_publish=lambda timeout=None: None,
                                     is_published=lambda: self.delivered)

    def disconnect(self):
        self.closed = True

    def loop_stop(self):
        pass


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = types.SimpleNamespace()
    monkeypatch.setattr(jobs, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(jobs, "LOG_DIR", str(tmp_path / "log"))
    monkeypatch.setattr(status, "STATUS_DIR", str(tmp_path / "status"))
    w.tmp = tmp_path
    w.p = registry.parse_line(REL, 1)
    w.projects = {"sample": w.p}
    w.client = Recorder()
    w.factory_calls = []

    def factory(env):
        w.factory_calls.append(env)
        return w.client

    w.factory = factory
    return w


def ev(kind, **fields):
    return Event(kind, "sample", fields)


def topics(w):
    return [(t, r) for t, _p, _q, r in w.client.sent]


# ---------------------------------------------------------------- the payload

@pytest.mark.parametrize("event", [
    ev("rolled_back", sha=NEW, previous=OLD, log=LOG, step="verify", commits=3),
    ev("rollback_failed", sha=NEW, previous=OLD, log=LOG, step="restore"),
    ev("failed_before_switch", sha=NEW, previous=OLD, log=LOG, step="build"),
    ev("stale_hold", since="2026-12-01T10:00:00Z", reason="vendor outage", by="cli", sha=NEW),
    ev("stuck", reason="github_unreachable", detail="no answer, token ghp_SECRETSECRET was sent"),
    Event("stuck", None, {"reason": "lock_held", "detail": "another poll run has held the lock"}),
])
def test_payload_has_only_the_listed_keys(event):
    p = notify.payload(event, at="2026-12-03T10:00:00Z")
    assert set(p) == KEYS
    assert p["kind"] == event.kind and p["project"] == event.project and p["at"] == "2026-12-03T10:00:00Z"
    blob = json.dumps(p)
    assert "detail" not in p and "ghp_" not in blob and "commits" not in p
    assert p["sha7"] in (None, NEW[:7]) and p["previous7"] in (None, OLD[:7])


def test_payload_values():
    p = notify.payload(ev("rolled_back", sha=NEW, previous=OLD, log=LOG, step="verify"), name="Sample App",
                       at="2026-12-03T10:00:00Z")
    assert p == {"kind": "rolled_back", "project": "sample", "name": "Sample App", "sha7": "bbbbbbb",
                 "previous7": "aaaaaaa", "step": "verify", "reason": None, "log": LOG, "priority": "normal",
                 "at": "2026-12-03T10:00:00Z"}
    s = notify.payload(Event("stuck", None, {"reason": "lock_held", "detail": "x"}))
    assert s["project"] is None and s["name"] == "ha-deploy" and s["reason"] == "lock_held"
    assert notify.payload(ev("stuck", reason="needs_registry_edit"))["name"] == "sample"


def test_payload_refuses_to_carry_odd_values():
    p = notify.payload(ev("rolled_back", sha="not-a-sha", previous=OLD[:39], log="relative/path",
                          step="Bad Step!\n", reason="line one\nline two " + "x" * 300))
    assert (p["sha7"], p["previous7"], p["log"], p["step"]) == (None, None, None, None)
    assert "\n" not in p["reason"] and len(p["reason"]) <= 200


def test_rollback_failed_is_high_priority():
    assert notify.payload(ev("rollback_failed"))["priority"] == "high"
    for kind in ("rolled_back", "failed_before_switch", "stale_hold", "stuck"):
        assert notify.payload(ev(kind))["priority"] == "normal"


def test_payload_is_only_for_the_published_kinds():
    for kind in ("deployed", "held", "would_deploy", "surprise"):
        with pytest.raises(ValueError):
            notify.payload(ev(kind))


def test_topic():
    assert notify.topic("homelab/deploy", ev("stuck")) == "homelab/deploy/sample/event"
    assert notify.topic("homelab/deploy", Event("stuck", None, {})) == "homelab/deploy/deployer/event"
    assert notify.topic("home/x", ev("stuck")) == "home/x/sample/event"


# ---------------------------------------------------------------- publishing

def test_deployed_and_held_are_not_published(world):
    events = [ev("deployed", sha=NEW), ev("held", sha=NEW), ev("would_deploy", sha=NEW)]
    assert notify.publish(ENV, events, world.factory, projects=world.projects) == 0
    assert world.factory_calls == []                  # nothing to send, so no broker connection


def test_events_are_published_unretained_qos_1(world):
    n = notify.publish(ENV, [ev("rolled_back", sha=NEW, previous=OLD, step="verify"),
                             Event("stuck", None, {"reason": "lock_held", "detail": "x"})],
                       world.factory, projects=world.projects)
    assert n == 2
    events = [(t, q, r) for t, _p, q, r in world.client.sent if t.endswith("/event")]
    assert events == [("homelab/deploy/sample/event", 1, False), ("homelab/deploy/deployer/event", 1, False)]
    first = json.loads(world.client.sent[0][1])
    assert first["kind"] == "rolled_back" and first["name"] == "Sample App"
    assert world.client.closed


def test_the_base_topic_comes_from_the_env_file_setting(world):
    notify.publish({**ENV, "BASE_TOPIC": "home/deploy/"}, [ev("stuck", reason="x")], world.factory,
                   projects=world.projects)
    assert world.client.sent[0][0] == "home/deploy/sample/event"


def test_publish_does_not_deduplicate_that_is_the_polls_job(world):
    e = ev("stuck", reason="github_unreachable")
    assert notify.publish(ENV, [e, e], world.factory, projects=world.projects) == 2


def test_each_event_republishes_the_retained_state_from_the_state_file(world):
    status.write(world.p, running=OLD, result="rolled_back", failed_sha=NEW, failed_step="verify", log=LOG)
    notify.publish(ENV, [ev("rolled_back", sha=NEW)], world.factory, projects=world.projects)
    assert topics(world) == [("homelab/deploy/sample/event", False), ("homelab/deploy/sample/state", True),
                             ("homelab/deploy/sample/hold/state", True)]
    _t, payload, qos, _r = world.client.sent[1]
    state = json.loads(payload)
    assert qos == 1
    assert state["result"] == "rolled_back" and state["running"] == OLD       # from the state file
    assert state["status"] == "idle" and "deployed_sha" in state              # the existing sensors' keys
    assert state["deploy_log"] == LOG and state["log"] == []                  # the one key both have


def test_deployer_events_republish_no_state(world):
    notify.publish(ENV, [Event("stuck", None, {"reason": "lock_held", "detail": "x"})], world.factory,
                   projects=world.projects)
    assert topics(world) == [("homelab/deploy/deployer/event", False)]


def test_state_is_republished_once_per_project_and_for_requested_ids(world):
    notify.publish(ENV, [ev("stuck", reason="a"), ev("stuck", reason="b")], world.factory,
                   projects=world.projects, republish=["sample", "ghost"])
    assert [t for t, _ in topics(world)].count("homelab/deploy/sample/state") == 1
    assert not any("ghost" in t for t, _ in topics(world))


def test_a_state_change_alone_republishes_without_an_event(world):
    assert notify.publish(ENV, [], world.factory, projects=world.projects, republish=["sample"]) == 0
    assert topics(world) == [("homelab/deploy/sample/state", True), ("homelab/deploy/sample/hold/state", True)]


def test_merge_state_leaves_a_recipe_project_alone():
    recipe = registry.parse_line("x name=X src=/srv/apps/x recipe=copy files=a service=x dest=/opt/x", 1)
    assert notify.merge_state(recipe, {"status": "idle", "log": ["a"]}) == {"status": "idle", "log": ["a"]}


# ---------------------------------------------------------------- the broker being away

def test_publish_failure_does_not_raise_and_is_logged(world, caplog):
    def down(env):
        raise ConnectionRefusedError(111, "Connection refused")

    with caplog.at_level(logging.ERROR, logger="hadeploy.notify"):
        n = notify.publish(ENV, [ev("rolled_back", sha=NEW)], down, projects=world.projects)
    assert n == 0
    assert any("broker" in r.getMessage() for r in caplog.records)
    assert "hunter2" not in caplog.text


def test_a_publish_that_is_never_delivered_is_a_failure(world, caplog):
    world.client = Recorder(delivered=False)
    with caplog.at_level(logging.ERROR, logger="hadeploy.notify"):
        assert notify.publish(ENV, [ev("stuck", reason="x")], world.factory, projects=world.projects) == 0
    assert world.client.closed and caplog.records


def test_a_client_that_raises_mid_publish_is_a_failure(world):
    class Broken(Recorder):
        def publish(self, *a, **kw):
            raise RuntimeError("publish queue is full")

    world.client = Broken()
    assert notify.publish(ENV, [ev("stuck", reason="x")], world.factory, projects=world.projects) == 0
    assert world.client.closed


def test_missing_broker_settings_are_a_failure_not_an_exception(world, caplog):
    with caplog.at_level(logging.ERROR, logger="hadeploy.notify"):
        assert notify.publish({}, [ev("stuck", reason="x")], projects=world.projects) == 0
    assert "MQTT_HOST" in caplog.text


def test_the_heartbeat_records_mqtt_when_asked(world):
    status.heartbeat(True, ["sample:ci_pending"])

    def down(env):
        raise OSError("down")

    notify.publish(ENV, [ev("stuck", reason="x")], down, projects=world.projects)
    assert json.load(open(f"{status.STATUS_DIR}/heartbeat.json"))["ok"] is True      # not asked: untouched
    notify.publish(ENV, [ev("stuck", reason="x")], down, projects=world.projects, heartbeat=True)
    hb = json.load(open(f"{status.STATUS_DIR}/heartbeat.json"))
    assert hb["ok"] is False and hb["problems"] == ["mqtt", "sample:ci_pending"]
    notify.publish(ENV, [ev("stuck", reason="x")], down, projects=world.projects, heartbeat=True)
    assert json.load(open(f"{status.STATUS_DIR}/heartbeat.json"))["problems"] == ["mqtt", "sample:ci_pending"]


def test_the_heartbeat_is_not_touched_when_the_publish_works(world):
    status.heartbeat(True, [])
    notify.publish(ENV, [ev("stuck", reason="x")], world.factory, projects=world.projects, heartbeat=True)
    assert json.load(open(f"{status.STATUS_DIR}/heartbeat.json"))["ok"] is True


# ---------------------------------------------------------------- the CLI entry

@pytest.fixture
def cli_world(world, monkeypatch):
    (world.tmp / "e.env").write_text("".join(f"{k}={v}\n" for k, v in ENV.items()))
    monkeypatch.setattr(cli, "ENV_FILE", str(world.tmp / "e.env"))
    monkeypatch.setattr(cli.registry, "load", lambda path: world.projects)
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(notify, "_paho_client", world.factory)
    world.events, world.effect = [], lambda: None

    def fake_run_once(projects, env, **kw):
        world.effect()
        return world.events

    monkeypatch.setattr(poll, "run_once", fake_run_once)
    return world


def test_cli_poll_publishes_what_run_once_returns(cli_world, capsys):
    cli_world.events = [ev("rolled_back", sha=NEW, previous=OLD, step="verify")]
    cli_world.effect = lambda: status.write(cli_world.p, result="rolled_back")
    assert cli.main(["poll"]) == 0
    assert [t for t, _ in topics(cli_world)] == ["homelab/deploy/sample/event", "homelab/deploy/sample/state",
                                                 "homelab/deploy/sample/hold/state"]
    assert "rolled_back sample" in capsys.readouterr().out


def test_cli_poll_with_nothing_to_say_never_connects(cli_world):
    assert cli.main(["poll"]) == 0
    assert cli_world.factory_calls == []


def test_cli_poll_republishes_state_that_changed_without_an_event(cli_world):
    cli_world.effect = lambda: status.write(cli_world.p, target=NEW,
                                            waiting={"reason": "ci_pending", "since": "2026-12-03T10:00:00Z"})
    assert cli.main(["poll"]) == 0
    assert topics(cli_world) == [("homelab/deploy/sample/state", True), ("homelab/deploy/sample/hold/state", True)]


def test_cli_dry_run_publishes_nothing(cli_world):
    cli_world.events = [ev("stuck", reason="x")]
    assert cli.main(["poll", "--dry-run"]) == 0
    assert cli_world.factory_calls == []


def test_an_unreachable_broker_never_fails_a_poll_run(cli_world, monkeypatch, capsys):
    def down(env):
        raise ConnectionRefusedError("no broker")

    monkeypatch.setattr(notify, "_paho_client", down)
    cli_world.events = [ev("rolled_back", sha=NEW)]
    status.heartbeat(True, [])
    assert cli.main(["poll"]) == 0
    assert json.load(open(f"{status.STATUS_DIR}/heartbeat.json"))["problems"] == ["mqtt"]
    assert "rolled_back sample" in capsys.readouterr().out


# ---------------------------------------------------------------- the retained hold state

def hold_msgs(w):
    return [(t, p, q, r) for t, p, q, r in w.client.sent if t.endswith("/hold/state")]


def test_retained_hold_state_follows_every_republish(world):
    notify.publish(ENV, [], world.factory, projects=world.projects, republish=["sample"])
    assert hold_msgs(world) == [("homelab/deploy/sample/hold/state", "OFF", 1, True)]
    holds.set(world.p, "vendor outage", "cli")
    world.client.sent.clear()
    notify.publish(ENV, [ev("stale_hold", reason="vendor outage")], world.factory, projects=world.projects)
    assert hold_msgs(world) == [("homelab/deploy/sample/hold/state", "ON", 1, True)]
    state = json.loads([p for t, p, _q, _r in world.client.sent if t.endswith("/sample/state")][0])
    assert state["hold"]["reason"] == "vendor outage"             # the sensor attributes show it too


def test_a_recipe_project_gets_no_hold_state(world):
    recipe = registry.parse_line("x name=X src=/srv/apps/x recipe=copy files=a service=x dest=/opt/x", 1)
    notify.publish(ENV, [], world.factory, projects={"x": recipe}, republish=["x"])
    assert [t for t, _ in topics(world)] == ["homelab/deploy/x/state"]


def test_publish_state_is_the_one_shot_the_cli_uses(world):
    assert notify.publish_state(ENV, [world.p], world.factory) is True
    assert [t for t, _ in topics(world)] == ["homelab/deploy/sample/state", "homelab/deploy/sample/hold/state"]

    def down(env):
        raise OSError("down")
    assert notify.publish_state(ENV, [world.p], down) is False        # logged, never raised


def test_a_hold_the_poll_sets_is_republished_without_an_event(cli_world):
    cli_world.effect = lambda: holds.set(cli_world.p, "pull request 7 carries the hold-deploy label", "label",
                                         pr=7)
    assert cli.main(["poll"]) == 0
    assert ("homelab/deploy/sample/hold/state", "ON", 1, True) in cli_world.client.sent


def test_cli_hold_and_release_publish_the_hold_state(cli_world, capsys):
    assert cli.main(["hold", "sample", "--reason", "vendor outage"]) == 0
    assert hold_msgs(cli_world) == [("homelab/deploy/sample/hold/state", "ON", 1, True)]
    assert cli.main(["release", "sample"]) == 0
    assert [m[1] for m in hold_msgs(cli_world)] == ["ON", "OFF"]
    assert cli.main(["release", "sample"]) == 0                       # nothing to release: state still sent
    assert [m[1] for m in hold_msgs(cli_world)] == ["ON", "OFF", "OFF"]


def test_cli_hold_works_when_the_broker_is_away(cli_world, monkeypatch, capsys):
    def down(env):
        raise ConnectionRefusedError("no broker")

    monkeypatch.setattr(notify, "_paho_client", down)
    assert cli.main(["hold", "sample", "--reason", "r"]) == 0
    assert holds.get(cli_world.p) is not None                         # the hold itself is set
    assert "Home Assistant" in capsys.readouterr().err


def test_cli_hold_without_an_env_file_just_holds(world, monkeypatch, capsys):
    monkeypatch.setattr(cli, "ENV_FILE", str(world.tmp / "missing.env"))
    monkeypatch.setattr(cli.registry, "load", lambda path: world.projects)
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    assert cli.main(["hold", "sample", "--reason", "r"]) == 0
    assert holds.get(world.p) is not None and capsys.readouterr().err == ""


def test_cli_refused_hold_publishes_nothing(cli_world):
    assert cli.main(["hold", "sample", "--reason", "x" * 201]) == 2
    assert cli_world.factory_calls == []


# ---------------------------------------------------------------- what a job printed stays on the host

def _with_output(world):
    jobs.StateStore(world.p).update(last={"status": "failed", "action": "deploy", "error": "build exited 1",
                                          "log": ["$ sh deploy/build.sh", "  token=not-a-real-one"],
                                          "logfile": "/var/log/ha-deploy/sample/x.log"})


def _state(messages):
    return json.loads([body for t, body, *_ in messages if t == "homelab/deploy/sample/state"][-1])


@pytest.mark.parametrize("env", [{}, {"PUBLISH_LOG": "0"}, {"PUBLISH_LOG": ""}, {"PUBLISH_LOG": "true"}])
def test_job_output_is_not_published_unless_asked_for(world, env):
    _with_output(world)
    client = Recorder()
    assert notify.publish_state({**ENV, **env}, [world.p], lambda env: client) is True
    assert "not-a-real-one" not in repr(client.sent)
    st = _state(client.sent)
    assert st["log"] == [] and st["status"] == "failed"                 # templates that read `log` still work
    assert st["error"] == "build exited 1" and st["logfile"].endswith("x.log")


def test_job_output_is_published_when_asked_for(world):
    _with_output(world)
    client = Recorder()
    notify.publish_state({**ENV, "PUBLISH_LOG": "1"}, [world.p], lambda env: client)
    assert _state(client.sent)["log"][-1] == "  token=not-a-real-one"


def test_the_events_of_a_poll_run_carry_no_job_output(world):
    _with_output(world)
    client = Recorder()
    notify.publish(ENV, [], lambda env: client, projects=world.projects, republish=["sample"])
    assert _state(client.sent)["log"] == []


@pytest.mark.parametrize("value, lines", [("0", []), ("1", ["  token=not-a-real-one"])])
def test_the_listener_publishes_job_output_only_when_asked_for(world, lst, value, lines):
    lst.env["PUBLISH_LOG"] = value
    lst.publish_state(world.p, {"status": "running", "log": ["  token=not-a-real-one"]})
    assert _state(lst.client.sent)["log"] == lines


# ---------------------------------------------------------------- the listener and the hold switch

class Msg:
    def __init__(self, topic, payload, retain=False):
        self.topic, self.payload, self.retain = topic, payload, retain


@pytest.fixture
def lst(world, monkeypatch):
    monkeypatch.setattr(listener.registry, "load", lambda path: world.projects)
    monkeypatch.setattr(listener, "STATE_DIR", str(world.tmp / "state"))
    (world.tmp / "state").mkdir(exist_ok=True)
    l = listener.Listener({"MQTT_HOST": "192.0.2.10", "MQTT_USER": "ha-deploy", "MQTT_PASSWORD": "x"})
    l.client = Recorder()
    l.client._client_id = b"test"
    l.client.subscribe = lambda subs: l.client.sent.append(("SUBSCRIBE", subs, 0, False))
    world.l = l
    return l


def hold_cmd(lst, payload, retain=False, pid="sample"):
    lst.on_message(lst.client, None, Msg(f"homelab/deploy/{pid}/hold/set", payload, retain))


def last_hold_state(lst):
    return [(p, q, r) for t, p, q, r in lst.client.sent if t == "homelab/deploy/sample/hold/state"][-1]


def test_listener_on_sets_a_hold_by_ha_and_publishes_it(world, lst):
    hold_cmd(lst, b"ON")
    h = holds.get(world.p)
    assert (h["by"], h["reason"], h["pr"]) == ("ha", "Home Assistant switch", None)
    assert last_hold_state(lst) == ("ON", 1, True)
    state = json.loads([p for t, p, *_ in lst.client.sent if t == "homelab/deploy/sample/state"][-1])
    assert state["hold"] == h                                          # the sensors see it at once


def test_listener_off_clears_it(world, lst):
    hold_cmd(lst, b"ON")
    hold_cmd(lst, b"OFF")
    assert holds.get(world.p) is None and status.read(world.p)["hold"] is None
    assert last_hold_state(lst) == ("OFF", 1, True)


def test_listener_commands_are_idempotent(world, lst):
    hold_cmd(lst, b"ON")
    first = holds.get(world.p)
    hold_cmd(lst, b"ON")
    assert holds.get(world.p) == first
    hold_cmd(lst, b"OFF")
    hold_cmd(lst, b"OFF")
    assert holds.get(world.p) is None and last_hold_state(lst) == ("OFF", 1, True)


def test_on_does_not_overwrite_a_hold_that_already_says_why(world, lst):
    label = holds.set(world.p, "pull request 7 carries the hold-deploy label", "label", pr=7)
    hold_cmd(lst, b"ON")
    assert holds.get(world.p) == label and last_hold_state(lst) == ("ON", 1, True)


@pytest.mark.parametrize("by, pr", [("cli", None), ("label", 7)])
def test_the_switch_does_not_lift_a_hold_it_did_not_set(world, lst, by, pr):
    h = holds.set(world.p, "vendor outage", by, pr=pr)
    hold_cmd(lst, b"OFF")
    assert holds.get(world.p) == h
    assert last_hold_state(lst) == ("ON", 1, True)                     # the switch goes back
    state = json.loads([p for t, p, *_ in lst.client.sent if t == "homelab/deploy/sample/state"][-1])
    assert "ha-deploy release sample" in state["rejected"]["reason"] and state["hold"] == h


def test_the_switch_does_not_lift_a_hold_that_cannot_be_read(world, lst):
    path = world.tmp / "state" / "sample" / "hold.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{")
    hold_cmd(lst, b"OFF")
    assert path.exists() and last_hold_state(lst) == ("ON", 1, True)


def test_a_command_from_the_broker_is_judged_as_the_poll_would(world, lst, monkeypatch):
    made = []

    class Job:
        def __init__(self, p, action, request_id, publish, judge=None):
            made.append((action, judge))

        def execute(self):
            pass

    monkeypatch.setattr(listener.jobs, "Job", Job)
    monkeypatch.setattr(listener.poll, "judge", lambda p, env: (p.id, env["MQTT_USER"]))
    lst._run(world.p, listener.Command("sample", "deploy", "r", 0.0))
    action, judge = made[0]
    assert action == "deploy" and judge(world.p) == ("sample", "ha-deploy")


def test_a_retained_hold_command_is_dropped(world, lst):
    hold_cmd(lst, b"ON", retain=True)
    assert holds.get(world.p) is None
    state = json.loads([p for t, p, *_ in lst.client.sent if t == "homelab/deploy/sample/state"][-1])
    assert "retained" in state["rejected"]["reason"]


@pytest.mark.parametrize("payload", [b"on", b"TOGGLE", b"", b'{"action":"deploy"}'])
def test_a_bad_hold_payload_changes_nothing(world, lst, payload):
    hold_cmd(lst, b"ON")
    hold_cmd(lst, payload)
    assert holds.get(world.p) is not None
    hold_cmd(lst, b"OFF")
    hold_cmd(lst, payload)
    assert holds.get(world.p) is None


def test_hold_commands_for_unknown_and_recipe_projects_do_nothing(world, lst):
    recipe = registry.parse_line("plain name=Plain src=/srv/apps/p recipe=copy files=a service=p dest=/opt/p", 1)
    lst.projects = {**world.projects, "plain": recipe}
    hold_cmd(lst, b"ON", pid="ghost")
    hold_cmd(lst, b"ON", pid="plain")
    assert holds.get(recipe) is None
    assert not any("hold/state" in t for t, *_ in lst.client.sent)


def test_a_hold_during_a_running_job_does_not_overwrite_its_state(world, lst):
    lst.running["sample"] = "deploy"
    hold_cmd(lst, b"ON")
    assert last_hold_state(lst) == ("ON", 1, True)
    assert not any(t == "homelab/deploy/sample/state" for t, *_ in lst.client.sent)


def test_listener_subscribes_to_the_hold_topic_and_publishes_hold_state_on_connect(world, lst):
    recipe = registry.parse_line("plain name=Plain src=/srv/apps/p recipe=copy files=a service=p dest=/opt/p", 1)
    lst.projects = {**world.projects, "plain": recipe}
    holds.set(world.p, "vendor outage", "cli")
    lst.on_connect(lst.client, None, None, types.SimpleNamespace(is_failure=False), None)
    subs = [m for m in lst.client.sent if m[0] == "SUBSCRIBE"][0][1]
    assert ("homelab/deploy/+/hold/set", 1) in subs and ("homelab/deploy/+/set", 1) in subs
    assert [(t, p) for t, p, *_ in lst.client.sent if t.endswith("/hold/state")] == [
        ("homelab/deploy/sample/hold/state", "ON")]
    assert any(t == "homelab/deploy/plain/state" for t, *_ in lst.client.sent)


def test_hold_state_is_republished_when_home_assistant_comes_online_and_on_reload(world, lst):
    lst.on_message(lst.client, None, Msg("homeassistant/status", b"online"))
    assert last_hold_state(lst) == ("OFF", 1, True)
    holds.set(world.p, "vendor outage", "cli")
    lst.client.is_connected = lambda: True
    lst.reload()
    assert last_hold_state(lst) == ("ON", 1, True)


# ---------------------------------------------------------------- the outbox

T1, T2 = "2026-12-03T10:00:00Z", "2026-12-03T11:30:00Z"
EPOCH1 = 1_796_292_000.0                      # T1
DAY = 86400.0


def down(env):
    raise ConnectionRefusedError("no broker")


def outbox_path():
    return f"{jobs.STATE_DIR}/outbox.json"


def outbox():
    try:
        with open(outbox_path(), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return []


def at(monkeypatch, stamp):
    """Set both clocks to `stamp`: the one that dates an event and the one that ages the outbox. With
    only the first, these tests fail once the real date is 7 days past the stamps."""
    monkeypatch.setattr(status, "utcnow", lambda: stamp)
    monkeypatch.setitem(notify.publish.__kwdefaults__, "now", lambda: notify._epoch(stamp))


def event_msgs(w):
    return [(t, json.loads(p)) for t, p, _q, r in w.client.sent if t.endswith("/event")]


def test_an_event_that_fails_is_delivered_on_the_next_run_with_its_original_at(world, monkeypatch):
    at(monkeypatch, T1)
    e = ev("rollback_failed", sha=NEW, previous=OLD, step="restore", log=LOG)
    assert notify.publish(ENV, [e], down, projects=world.projects) == 0
    assert len(outbox()) == 1
    at(monkeypatch, T2)
    assert notify.publish(ENV, [], world.factory, projects=world.projects) == 1       # nothing new to say
    [(t, body)] = event_msgs(world)
    assert t == "homelab/deploy/sample/event" and body["at"] == T1 and body["kind"] == "rollback_failed"
    assert body["priority"] == "high" and body["sha7"] == NEW[:7]
    assert [r for _t, _p, _q, r in world.client.sent] == [False]                      # still unretained
    assert [q for _t, _p, q, _r in world.client.sent] == [1]
    assert outbox() == [] and not os.path.exists(outbox_path())


def test_an_unacknowledged_publish_is_queued_too(world, monkeypatch):
    at(monkeypatch, T1)
    world.client = Recorder(delivered=False)
    assert notify.publish(ENV, [ev("rolled_back", sha=NEW)], world.factory, projects=world.projects) == 0
    assert [o["payload"]["kind"] for o in outbox()] == ["rolled_back"]


def test_the_outbox_keeps_its_order_and_goes_before_new_events(world, monkeypatch):
    for i, stamp in enumerate(("2026-12-03T10:00:00Z", "2026-12-03T10:05:00Z", "2026-12-03T10:10:00Z")):
        at(monkeypatch, stamp)
        notify.publish(ENV, [ev("stuck", reason=f"r{i}")], down, projects=world.projects)
    at(monkeypatch, T2)
    assert notify.publish(ENV, [ev("stuck", reason="fresh")], world.factory, projects=world.projects) == 4
    assert [b["reason"] for _t, b in event_msgs(world)] == ["r0", "r1", "r2", "fresh"]
    assert [b["at"] for _t, b in event_msgs(world)][:3] == ["2026-12-03T10:00:00Z", "2026-12-03T10:05:00Z",
                                                            "2026-12-03T10:10:00Z"]
    assert outbox() == []


def test_a_second_failure_keeps_the_entry_once_with_its_original_time(world, monkeypatch):
    at(monkeypatch, T1)
    notify.publish(ENV, [ev("rolled_back", sha=NEW)], down, projects=world.projects)
    first = outbox()
    at(monkeypatch, T2)
    assert notify.publish(ENV, [], down, projects=world.projects) == 0
    assert outbox() == first and first[0]["payload"]["at"] == T1


def test_only_what_is_delivered_leaves_the_outbox(world, monkeypatch):
    at(monkeypatch, T1)
    for reason in ("a", "b"):
        notify.publish(ENV, [ev("stuck", reason=reason)], down, projects=world.projects)

    class Picky(Recorder):
        def publish(self, topic, payload, qos=0, retain=False):
            super().publish(topic, payload, qos, retain)
            ok = json.loads(payload).get("reason") != "b" if topic.endswith("/event") else True
            return types.SimpleNamespace(wait_for_publish=lambda timeout=None: None, is_published=lambda: ok)

    world.client = Picky()
    assert notify.publish(ENV, [], world.factory, projects=world.projects) == 1
    assert [o["payload"]["reason"] for o in outbox()] == ["b"]


def test_the_outbox_is_capped_at_fifty_dropping_the_oldest(world, monkeypatch, caplog):
    at(monkeypatch, T1)
    with caplog.at_level(logging.WARNING, logger="hadeploy.notify"):
        for i in range(52):
            notify.publish(ENV, [ev("stuck", reason=f"r{i}")], down, projects=world.projects)
    assert [o["payload"]["reason"] for o in outbox()] == [f"r{i}" for i in range(2, 52)]
    drops = [r.getMessage() for r in caplog.records if "dropped" in r.getMessage()]
    assert len(drops) == 2 and "50" in drops[0]
    notify.publish(ENV, [], world.factory, projects=world.projects)
    assert len(event_msgs(world)) == 50


def test_entries_older_than_seven_days_are_dropped_and_logged(world, monkeypatch, caplog):
    at(monkeypatch, "2026-11-25T10:00:00Z")                          # 8 days before EPOCH1
    notify.publish(ENV, [ev("stuck", reason="old")], down, projects=world.projects)
    at(monkeypatch, "2026-11-30T10:00:00Z")                          # 3 days before
    notify.publish(ENV, [ev("stuck", reason="recent")], down, projects=world.projects)
    with caplog.at_level(logging.WARNING, logger="hadeploy.notify"):
        n = notify.publish(ENV, [], world.factory, projects=world.projects, now=lambda: EPOCH1)
    assert n == 1 and [b["reason"] for _t, b in event_msgs(world)] == ["recent"]
    assert any("older than 7 days" in r.getMessage() and "stuck" in r.getMessage() for r in caplog.records)
    assert outbox() == []


def test_an_old_entry_is_dropped_even_when_the_broker_stays_down(world, monkeypatch):
    at(monkeypatch, "2026-11-25T10:00:00Z")
    notify.publish(ENV, [ev("stuck", reason="old")], down, projects=world.projects)
    notify.publish(ENV, [], down, projects=world.projects, now=lambda: EPOCH1)
    assert outbox() == []


def test_an_idle_run_with_an_empty_outbox_makes_no_connection(world):
    assert notify.publish(ENV, [], world.factory, projects=world.projects) == 0
    assert notify.publish(ENV, [ev("deployed", sha=NEW)], world.factory, projects=world.projects) == 0
    assert world.factory_calls == []


def test_the_outbox_file_holds_only_the_topic_and_the_listed_payload_keys(world, monkeypatch):
    at(monkeypatch, T1)
    e = ev("stuck", reason="github_unreachable", detail="token ghp_SECRETSECRET and hunter2-not-real",
           secret="x")
    notify.publish(ENV, [e, ev("rolled_back", sha=NEW, previous=OLD, step="verify", log=LOG)], down,
                   projects=world.projects)
    entries = outbox()
    assert len(entries) == 2
    for entry in entries:
        assert set(entry) == {"topic", "payload"} and set(entry["payload"]) == set(notify.PAYLOAD_KEYS)
        assert entry["topic"].endswith("/event")
    raw = open(outbox_path(), encoding="utf-8").read()
    assert "ghp_" not in raw and "hunter2" not in raw and "secret" not in raw
    assert oct(os.stat(outbox_path()).st_mode & 0o777) == "0o640"


def test_a_failed_retained_state_is_not_queued(world):
    assert notify.publish(ENV, [], down, projects=world.projects, republish=["sample"]) == 0
    assert outbox() == []


def test_a_damaged_outbox_is_discarded_entry_by_entry(world, caplog):
    os.makedirs(jobs.STATE_DIR, exist_ok=True)
    good = {"topic": "homelab/deploy/sample/event",
            "payload": notify.payload(ev("stuck", reason="x"), at=status.utcnow())}
    junk = [good, "text", {"topic": "homelab/deploy/sample/set", "payload": good["payload"]},
            {"topic": "t/event", "payload": {**good["payload"], "extra": "value"}},
            {"topic": "t/event", "payload": {**good["payload"], "at": "yesterday"}}]
    with open(outbox_path(), "w") as f:
        json.dump(junk, f)
    with caplog.at_level(logging.WARNING, logger="hadeploy.notify"):
        assert notify.publish(ENV, [], world.factory, projects=world.projects) == 1
    assert len(event_msgs(world)) == 1 and caplog.records
    with open(outbox_path(), "w") as f:
        f.write("{not json")
    assert notify.publish(ENV, [], world.factory, projects=world.projects) == 0       # nothing, no raise


def test_the_heartbeat_carries_mqtt_while_the_outbox_is_not_empty(world, monkeypatch):
    at(monkeypatch, T1)
    status.heartbeat(True, [])
    notify.publish(ENV, [ev("stuck", reason="x")], down, projects=world.projects, heartbeat=True)
    assert json.load(open(f"{status.STATUS_DIR}/heartbeat.json"))["problems"] == ["mqtt"]
    status.heartbeat(True, [])                                       # the next run's own heartbeat
    notify.publish(ENV, [], down, projects=world.projects, heartbeat=True)
    assert json.load(open(f"{status.STATUS_DIR}/heartbeat.json"))["problems"] == ["mqtt"]
    status.heartbeat(True, [])
    notify.publish(ENV, [], world.factory, projects=world.projects, heartbeat=True)
    hb = json.load(open(f"{status.STATUS_DIR}/heartbeat.json"))
    assert hb["ok"] is True and hb["problems"] == []                 # delivered: nothing to flag


def test_an_idle_poll_run_drains_the_outbox(cli_world, monkeypatch):
    at(monkeypatch, T1)
    notify.publish(ENV, [ev("rollback_failed", sha=NEW)], down, projects=cli_world.projects)
    assert cli.main(["poll"]) == 0                                    # run_once returns no events
    assert [b["kind"] for _t, b in event_msgs(cli_world)] == ["rollback_failed"]
    assert event_msgs(cli_world)[0][1]["at"] == T1 and outbox() == []


def test_a_poll_run_that_loses_the_broker_queues_its_events(cli_world, monkeypatch):
    monkeypatch.setattr(notify, "_paho_client", down)
    cli_world.events = [ev("rolled_back", sha=NEW, previous=OLD, step="verify")]
    status.heartbeat(True, [])
    assert cli.main(["poll"]) == 0
    assert [o["payload"]["kind"] for o in outbox()] == ["rolled_back"]
    monkeypatch.setattr(notify, "_paho_client", cli_world.factory)
    cli_world.events = []
    assert cli.main(["poll"]) == 0
    assert [b["kind"] for _t, b in event_msgs(cli_world)] == ["rolled_back"] and outbox() == []


# ---------------------------------------------------------------- the one client helper

@pytest.fixture
def tls_calls(monkeypatch):
    """Records every Client.tls_set call (args, kwargs) without touching a socket or a certificate."""
    import paho.mqtt.client as paho
    calls = []
    monkeypatch.setattr(paho.Client, "tls_set", lambda self, *a, **k: calls.append((a, k)))
    return calls


@pytest.fixture
def ca_pem(tmp_path):
    path = tmp_path / "broker-ca.pem"
    path.write_text("-----BEGIN CERTIFICATE-----\nnot a real certificate\n-----END CERTIFICATE-----\n")
    return str(path)


def test_the_client_helper_hands_tls_set_the_ca_file_when_both_keys_are_set(tls_calls, ca_pem):
    c = mqttclient.build_client({**ENV, "MQTT_TLS": "1", "MQTT_CA": ca_pem}, "sample-client")
    assert tls_calls == [((), {"ca_certs": ca_pem})]
    assert c._client_id == b"sample-client" and not c.is_connected()


def test_the_client_helper_uses_the_system_store_when_only_tls_is_set(tls_calls):
    mqttclient.build_client({**ENV, "MQTT_TLS": "1"}, "sample-client")
    assert tls_calls == [((), {})]
    mqttclient.build_client({**ENV, "MQTT_TLS": "1", "MQTT_CA": ""}, "sample-client")
    assert tls_calls == [((), {})] * 2                                # an empty MQTT_CA is unset


@pytest.mark.parametrize("extra", [{}, {"MQTT_TLS": "0"}, {"MQTT_TLS": "0", "MQTT_CA": "/nonexistent/ca.pem"}])
def test_the_client_helper_does_not_call_tls_set_without_mqtt_tls(tls_calls, extra):
    mqttclient.build_client({**ENV, **extra}, "sample-client")
    assert tls_calls == []


def test_the_client_helper_sets_the_login(tls_calls):
    c = mqttclient.build_client(ENV, "sample-client")
    assert c._username == b"ha-deploy" and c._password == b"hunter2-not-real"


@pytest.mark.parametrize("ca", ["/nonexistent/ca.pem", "relative/ca.pem", "ca.pem"])
def test_the_client_helper_raises_for_an_unusable_ca_file(tls_calls, ca):
    with pytest.raises(mqttclient.MqttConfigError, match="MQTT_CA"):
        mqttclient.build_client({**ENV, "MQTT_TLS": "1", "MQTT_CA": ca}, "sample-client")
    assert tls_calls == []                                            # never falls back to a plain tls_set()


def test_the_client_helper_raises_for_a_directory_as_the_ca_file(tls_calls, tmp_path):
    with pytest.raises(mqttclient.MqttConfigError, match="cannot be read"):
        mqttclient.build_client({**ENV, "MQTT_TLS": "1", "MQTT_CA": str(tmp_path)}, "sample-client")


def test_the_client_helper_raises_for_an_unreadable_ca_file(tls_calls, ca_pem, monkeypatch):
    real_open = open

    def deny(path, *a, **k):                    # root reads any file, so deny the open itself
        if path == ca_pem:
            raise PermissionError(13, "Permission denied")
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", deny)
    with pytest.raises(mqttclient.MqttConfigError, match="Permission denied"):
        mqttclient.build_client({**ENV, "MQTT_TLS": "1", "MQTT_CA": ca_pem}, "sample-client")
    assert tls_calls == []


def test_the_publisher_builds_its_client_with_the_helper(monkeypatch, ca_pem):
    seen = []

    def fake_build(env, client_id):
        seen.append((env, client_id))
        raise mqttclient.MqttConfigError("MQTT_CA 'x' cannot be read")

    monkeypatch.setattr(mqttclient, "build_client", fake_build)
    env = {**ENV, "MQTT_TLS": "1", "MQTT_CA": ca_pem}
    with pytest.raises(mqttclient.MqttConfigError):
        notify._paho_client(env)
    assert seen == [(env, f"ha-deploy-notify-{os.getpid()}")]
    assert notify._send_each(env, [("t", "p", False)]) == [False]     # logged, never raised into a poll


def test_the_listener_builds_its_client_with_the_helper(monkeypatch, tmp_path):
    seen = []
    sentinel = types.SimpleNamespace(will_set=lambda *a, **k: None, reconnect_delay_set=lambda *a: None)
    monkeypatch.setattr(mqttclient, "build_client", lambda env, cid: seen.append((env, cid)) or sentinel)
    reg = tmp_path / "projects.conf"
    reg.write_text(REL + "\n")
    monkeypatch.setattr(listener, "REGISTRY", str(reg))
    env = {**ENV, "MQTT_TLS": "1", "MQTT_CLIENT_ID": "sample-listener"}
    lst = listener.Listener(env)
    assert lst.client is sentinel and seen == [(env, "sample-listener")]
    listener.Listener(ENV)
    assert seen[-1][1] == "ha-deploy"


def test_tls_check_reports_the_plain_text_port_and_a_bad_ca(ca_pem):
    assert mqttclient.check({**ENV, "MQTT_TLS": "1", "MQTT_PORT": "8883", "MQTT_CA": ca_pem}) == ([], [])
    errors, warnings = mqttclient.check({**ENV, "MQTT_TLS": "1"})
    assert errors == [] and "MQTT_TLS=1 with MQTT_PORT=1883" in warnings[0]
    errors, _ = mqttclient.check({**ENV, "MQTT_TLS": "1", "MQTT_PORT": "8883", "MQTT_CA": "/nonexistent/ca.pem"})
    assert errors and "/nonexistent/ca.pem" in errors[0]
    local = {**ENV, "MQTT_HOST": "127.0.0.1"}
    assert mqttclient.check(local) == ([], [])
    errors, warnings = mqttclient.check({**local, "MQTT_CA": ca_pem})
    assert errors == [] and "ignored" in warnings[0]


SHIPPED_LINE = "1          # set with port 8883 if you move to TLS; the broker's certificate is always verified"


@pytest.mark.parametrize("value", ["true", "yes", "on", "2", "1 # comment", SHIPPED_LINE])
def test_a_tls_setting_that_is_not_0_or_1_is_refused_instead_of_connecting_in_plain_text(tls_calls, value):
    env = {**ENV, "MQTT_TLS": value}
    with pytest.raises(mqttclient.MqttConfigError, match="MQTT_TLS must be 0 or 1"):
        mqttclient.build_client(env, "sample-client")
    errors, _ = mqttclient.check(env)
    assert len(errors) == 1 and "MQTT_TLS must be 0 or 1" in errors[0]


def test_an_empty_tls_setting_is_the_default(tls_calls):
    mqttclient.build_client({**ENV, "MQTT_TLS": ""}, "sample-client")
    assert tls_calls == [] and mqttclient.check({**ENV, "MQTT_TLS": ""})[0] == []


def test_every_setting_in_the_shipped_env_file_works_when_its_line_is_uncommented(tmp_path):
    """load_env keeps everything after the `=`, so a comment on the same line becomes the value."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "conf", "ha-deploy.env.example"), encoding="utf-8") as f:
        lines = f.read().splitlines()
    path = tmp_path / "env"
    path.write_text("\n".join(re.sub(r"^# ([A-Z_]+=)", r"\1", ln) for ln in lines) + "\n")
    env = listener.load_env(str(path))
    assert env["MQTT_TLS"] == "1" and {"MQTT_CA", "MQTT_CLIENT_ID", "GITHUB_TOKEN"} <= set(env)
    assert [k for k, v in env.items() if "#" in v] == []


@pytest.mark.parametrize("host, warned", [("192.0.2.10", True), ("broker.example.com", True), ("::2", True),
                                          ("localhost", False), ("127.0.0.1", False), ("::1", False), ("", False)])
def test_check_warns_when_the_broker_password_crosses_the_network_in_plain_text(host, warned):
    errors, warnings = mqttclient.check({**ENV, "MQTT_HOST": host})
    assert errors == [] and [("plain text" in w and host in w) for w in warnings] == [True] * warned
    assert mqttclient.check({**ENV, "MQTT_HOST": host, "MQTT_TLS": "1", "MQTT_PORT": "8883"}) == ([], [])
# ---------------------------------------------------------------- what a rejected message writes

def rejected(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("REJECTED")]


@pytest.mark.parametrize("topic", ["homelab/deploy/{}/set", "homelab/deploy/{}/hold/set"])
def test_a_rejected_message_writes_a_short_line_whatever_the_topic(world, lst, caplog, topic):
    lst.on_message(lst.client, None, Msg(topic.format("x" * 60000), b"\x00" * 60000))
    [line] = rejected(caplog)
    assert len(line) < 1000 and "unknown project" in line


def test_a_rejected_topic_cannot_start_a_line_of_its_own(world, lst, caplog):
    lst.on_message(lst.client, None, Msg("homelab/deploy/x\nACCEPTED sample deploy/set", b""))
    [line] = rejected(caplog)
    assert "\n" not in line


def test_a_flood_of_rejections_is_counted_not_logged(world, lst, caplog, monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(listener, "time", types.SimpleNamespace(time=lambda: 0.0, monotonic=lambda: t[0]))

    def flood(n):
        caplog.clear()
        for _ in range(n):
            lst.on_message(lst.client, None, Msg("homelab/deploy/ghost/set", b""))
        return rejected(caplog)

    lines = flood(500)
    assert len(lines) == listener.REJECT_LINES
    assert "more than" in caplog.records[-1].getMessage() and len(caplog.records) == listener.REJECT_LINES + 1
    assert flood(500) == [] and caplog.records == []                  # the same minute
    t[0] += listener.REJECT_WINDOW
    assert len(flood(1)) == 1
    assert f"{1000 - listener.REJECT_LINES} rejected messages" in caplog.records[0].getMessage()
    t[0] += listener.REJECT_WINDOW
    assert len(flood(1)) == 1 and len(caplog.records) == 1            # the count starts again


def test_a_flood_of_commands_for_a_busy_project_is_not_logged_either(world, lst, caplog):
    lst.running["sample"] = "deploy"
    now = listener.time.time()
    for n in range(listener.REJECT_LINES + 50):
        body = json.dumps({"action": "restart", "request_id": f"r{n}", "ts": now}).encode()
        lst.on_message(lst.client, None, Msg("homelab/deploy/sample/set", body))
    assert len(rejected(caplog)) == listener.REJECT_LINES
    state = json.loads([p for t, p, *_ in lst.client.sent if t == "homelab/deploy/sample/state"][-1])
    assert state["rejected"]["request_id"] == f"r{listener.REJECT_LINES + 49}"   # still published
# ---------------------------------------------------------------- how often a command may run

@pytest.fixture
def cmds(world, lst, monkeypatch):
    """Commands through on_message; the job runs at once and only records itself."""
    c = types.SimpleNamespace(ran=[], t=[5000.0], n=0)
    monkeypatch.setattr(listener, "time", types.SimpleNamespace(time=lambda: 0.0, monotonic=lambda: c.t[0]))
    monkeypatch.setattr(listener.jobs, "Job", lambda p, action, rid, publish, judge=None: types.SimpleNamespace(
        execute=lambda: c.ran.append(action)))
    monkeypatch.setattr(lst, "pool", types.SimpleNamespace(submit=lambda fn, *a: fn(*a)))

    def send(action):
        """True when the command ran; else the reason it was refused."""
        c.n += 1
        before = len(c.ran)
        body = json.dumps({"action": action, "request_id": f"r{c.n}", "ts": 0.0}).encode()
        lst.on_message(lst.client, None, Msg("homelab/deploy/sample/set", body))
        if len(c.ran) > before:
            return True
        state = json.loads([p for t, p, *_ in lst.client.sent if t == "homelab/deploy/sample/state"][-1])
        assert state["rejected"]["request_id"] == f"r{c.n}"
        return state["rejected"]["reason"]

    c.send = send
    return c


@pytest.mark.parametrize("action", ["restart", "deploy", "rollback", "build", "pull"])
def test_the_same_action_is_refused_right_after_it_ran(cmds, action):
    assert cmds.send(action) is True
    cmds.t[0] += 20
    assert "try again in 40 s" in str(cmds.send(action))
    cmds.t[0] += 40
    assert cmds.send(action) is True


def test_another_action_is_not_held_up(cmds):
    assert [cmds.send(a) for a in ("deploy", "rollback", "restart")] == [True] * 3     # a bad deploy, undone


def test_status_may_be_asked_again_at_once(cmds):
    assert [cmds.send("status") for _ in range(50)] == [True] * 50


def test_a_project_takes_only_so_many_commands_an_hour(cmds):
    sent = []
    for n in range(100):
        sent.append(cmds.send(("restart", "deploy")[n % 2]))
        cmds.t[0] += 30
    assert sent.count(True) == listener.HOURLY_COMMANDS
    assert "in the last hour" in sent[listener.HOURLY_COMMANDS]
    cmds.t[0] += 3600
    assert cmds.send("restart") is True


def test_a_refused_command_does_not_push_the_next_one_back(cmds):
    assert cmds.send("restart") is True
    for _ in range(6):
        cmds.t[0] += 9
        assert cmds.send("restart") is not True
    cmds.t[0] += 6
    assert cmds.send("restart") is True
