"""The MQTT listener (OpenRC service `ha-deploy`, runs as user deploy)."""
from __future__ import annotations

import json
import logging
import os
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import paho.mqtt.client as mqtt

from . import ENV_FILE, REGISTRY, STATE_DIR, VERSION, discovery, holds, jobs, notify, registry, status
from .validate import Command, HoldCommand, Rejection, is_hold_topic, validate, validate_hold

log = logging.getLogger("ha-deploy")


def load_env(path: str = ENV_FILE) -> dict[str, str]:
    env: dict[str, str] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


class Listener:
    def __init__(self, env: dict[str, str]):
        self.base = env.get("BASE_TOPIC", "homelab/deploy").rstrip("/")
        self.disc_prefix = env.get("DISCOVERY_PREFIX", "homeassistant")
        self.max_age = float(env.get("MAX_COMMAND_AGE", "30"))
        self.avail_t = f"{self.base}/availability"
        self.device_id, self.device_name = discovery.identity(env)
        self.disc_t = discovery.config_topic(self.disc_prefix, self.device_id)
        self.projects = registry.load(REGISTRY)
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="job")
        self.running: dict[str, str] = {}
        self.lock = threading.Lock()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id=env.get("MQTT_CLIENT_ID", "ha-deploy"),
                                  clean_session=True, protocol=mqtt.MQTTv311)
        self.client.username_pw_set(env["MQTT_USER"], env["MQTT_PASSWORD"])
        if env.get("MQTT_TLS", "0") == "1":
            self.client.tls_set()
        self.client.will_set(self.avail_t, "offline", qos=1, retain=True)
        self.client.reconnect_delay_set(1, 60)
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message
        self.client.on_disconnect = lambda *a: log.warning("disconnected from broker (%s)", a[3])
        self.host, self.port = env["MQTT_HOST"], int(env.get("MQTT_PORT", "1883"))

    # ---------------------------------------------------------------- mqtt
    def on_connect(self, client, _ud, _flags, reason, _props):
        if reason.is_failure:
            log.error("broker refused connection: %s", reason)
            return
        log.info("connected to %s:%s as %s", self.host, self.port, client._client_id.decode())
        client.subscribe([(f"{self.base}/+/set", 1), (f"{self.base}/+/hold/set", 1),
                          (f"{self.disc_prefix}/status", 1)])
        try:
            self.publish_discovery()
        except Exception:  # noqa: BLE001  # discovery must not keep the device unavailable
            log.exception("could not publish discovery")
        self.publish_everything()
        client.publish(self.avail_t, "online", qos=1, retain=True)

    def on_message(self, _client, _ud, msg):
        try:
            self._on_message(msg)
        except Exception:  # noqa: BLE001  # one bad message must not end the network loop
            log.exception("could not handle a message on %s", getattr(msg, "topic", "?"))

    def _on_message(self, msg):
        if msg.topic == f"{self.disc_prefix}/status":
            if msg.payload == b"online":
                log.info("Home Assistant came online; republishing discovery and state")
                self.publish_discovery()
                self.publish_everything()
            return
        if is_hold_topic(msg.topic, self.base):
            held = validate_hold(msg.topic, msg.payload, bool(msg.retain), self.projects, self.base)
            if isinstance(held, Rejection):
                self.reject(held, msg)
            else:
                self.hold(held)
            return
        result = validate(msg.topic, msg.payload, bool(msg.retain), self.projects, time.time(),
                          self.base, self.max_age)
        if isinstance(result, Rejection):
            self.reject(result, msg)
            return
        self.dispatch(result)

    def hold(self, cmd: HoldCommand) -> None:
        """The Home Assistant hold switch. ON holds the project (a hold that already exists is left
        as it is, so a label's reason and PR survive), OFF releases it; both are idempotent, and the
        retained hold state is republished whatever happened so the switch cannot stay wrong."""
        p = self.projects[cmd.project]
        try:
            if cmd.on:
                if holds.get(p) is None:
                    holds.set(p, "Home Assistant switch", "ha")
                    log.info("HOLD %s set from Home Assistant", p.id)
            elif holds.clear(p):
                log.info("HOLD %s released from Home Assistant", p.id)
        except (OSError, ValueError) as e:
            log.error("hold command for %s failed: %r", p.id, e)
        self.publish_hold(p)
        if p.id not in self.running:       # a running job publishes its own state, with the hold in it
            self.publish_state(p, jobs.snapshot(p))

    def publish_hold(self, p) -> None:
        if p.mode == "release":
            self.client.publish(discovery.hold_state_topic(self.base, p.id), notify.hold_payload(p),
                                qos=1, retain=True)

    def publish_everything(self) -> None:
        for p in self.projects.values():
            try:
                if p.id not in self.running:
                    self.publish_state(p, jobs.snapshot(p))
                self.publish_hold(p)
            except Exception:  # noqa: BLE001  # one project's trouble must not hide the others
                log.exception("could not publish state for %s", p.id)

    def reject(self, r: Rejection, msg) -> None:
        log.warning("REJECTED topic=%s retain=%s reason=%s payload=%r",
                    msg.topic, int(msg.retain), r.reason, msg.payload[:200])
        if r.project and r.project not in self.running:
            p = self.projects[r.project]
            st = jobs.snapshot(p)
            st["rejected"] = {"reason": r.reason, "request_id": r.request_id, "at": jobs.utcnow()}
            self.publish_state(p, st)

    def dispatch(self, cmd: Command) -> None:
        p = self.projects[cmd.project]
        with self.lock:
            if cmd.project in self.running:
                busy = Rejection(f"busy: {self.running[cmd.project]} already running",
                                 cmd.project, cmd.request_id)
                log.warning("REJECTED %s %s (%s): %s", cmd.project, cmd.action, cmd.request_id, busy.reason)
                self._publish_busy(p, busy)
                return
            self.running[cmd.project] = cmd.action
        log.info("ACCEPTED %s %s (%s)", cmd.project, cmd.action, cmd.request_id)
        self.pool.submit(self._run, p, cmd)

    def _publish_busy(self, p, r: Rejection) -> None:
        # Don't overwrite the running job's state; publish it with the rejection noted.
        try:
            with open(os.path.join(jobs.project_dir(p), "live.json"), encoding="utf-8") as f:
                st = json.load(f)
        except (OSError, ValueError):
            st = jobs.snapshot(p)
        st["rejected"] = {"reason": r.reason, "request_id": r.request_id, "at": jobs.utcnow()}
        self.publish_state(p, st, remember=False)

    def _run(self, p, cmd: Command) -> None:
        try:
            jobs.Job(p, cmd.action, cmd.request_id, self.publish_state).execute()
        except jobs.Busy as e:   # a job started outside the listener (ha-deploy run)
            self._publish_busy(p, Rejection(f"busy: {e}", p.id, cmd.request_id))
        except Exception:  # noqa: BLE001
            log.exception("job %s %s crashed", p.id, cmd.action)
        finally:
            with self.lock:
                self.running.pop(cmd.project, None)

    # ---------------------------------------------------------------- publish
    def publish_state(self, p, state: dict, remember: bool = True) -> None:
        state = notify.merge_state(p, state)      # a release project's state file rides along
        payload = json.dumps(state, separators=(",", ":"))
        self.client.publish(discovery.state_topic(self.base, p.id), payload, qos=1, retain=True)
        if remember:
            try:
                tmp = os.path.join(jobs.project_dir(p), "live.json.tmp")
                os.makedirs(os.path.dirname(tmp), exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(payload)
                os.replace(tmp, tmp[:-4])
            except OSError:
                pass

    def publish_discovery(self) -> None:
        prev_path = os.path.join(STATE_DIR, "discovery.json")
        try:
            with open(prev_path, encoding="utf-8") as f:
                previous = json.load(f)
        except (OSError, ValueError):
            previous = {}
        payload = discovery.device_payload(self.projects, self.base, previous,
                                           device_id=self.device_id, device_name=self.device_name)
        self.client.publish(self.disc_t, json.dumps(payload, separators=(",", ":")), qos=1, retain=True)
        current = {k: v["p"] for k, v in payload["cmps"].items() if len(v) > 1}
        try:
            with open(prev_path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(current, f)
            os.replace(prev_path + ".tmp", prev_path)
        except OSError as e:
            log.error("could not save %s: %r", prev_path, e)
        log.info("published discovery: %d projects, %d components", len(self.projects), len(current))

    def reload(self) -> None:
        try:
            new = registry.load(REGISTRY)
        except (OSError, registry.RegistryError) as e:
            log.error("reload failed, keeping current registry: %s", e)
            return
        self.projects = new
        log.info("registry reloaded: %s", ", ".join(sorted(new)))
        self.write_summary()
        if self.client.is_connected():
            self.publish_discovery()
            self.publish_everything()

    def write_summary(self) -> None:
        try:
            status.registry_summary(self.projects)
        except (OSError, ValueError) as e:
            log.error("could not write the registry summary: %r", e)

    # ---------------------------------------------------------------- main loop
    def serve(self) -> None:
        stop = self.stop = threading.Event()

        def shutdown(*_):
            stop.set()
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGHUP, lambda *_: threading.Thread(target=self.reload).start())
            signal.signal(signal.SIGTERM, shutdown)
            signal.signal(signal.SIGINT, shutdown)
        self.write_summary()
        self.client.connect_async(self.host, self.port, keepalive=30)
        self.client.loop_start()
        log.info("ha-deploy %s listening on %s/+/set (%d projects)", VERSION, self.base, len(self.projects))
        stop.wait()
        log.info("shutting down")
        try:
            self.client.publish(self.avail_t, "offline", qos=1, retain=True).wait_for_publish(5)
        except (RuntimeError, ValueError):
            pass   # not connected; the broker's LWT covers it
        self.client.disconnect()
        self.client.loop_stop()
        self.pool.shutdown(wait=False, cancel_futures=True)
