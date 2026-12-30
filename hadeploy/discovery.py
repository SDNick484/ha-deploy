"""Home Assistant MQTT discovery: one device-based payload for this host's deployer.

Per project: 6 buttons, a status sensor (attributes = the state JSON),
a commit sensor, a last-run timestamp sensor and an update-available
binary sensor. A release-mode project also gets a hold switch and a result sensor
(`result` from the state file, which the retained state carries; the whole state as
attributes). Entity IDs are fixed via default_entity_id so dashboards
and automations can rely on them: button.deploy_<oid>_<action>,
sensor.deploy_<oid>_status|commit|last_run, binary_sensor.deploy_<oid>_update,
and for release mode switch.deploy_<oid>_hold and sensor.deploy_<oid>_result.

A compose project (mode=compose) gets no buttons: sensor.deploy_<oid>_status is the state of its containers,
and update.deploy_<oid> shows when a newer image is available and can install it. It has the hold switch and the
result sensor as well.

The device also has one `update` entity for ha-deploy itself, update.deploy_self: it shows when
`main` has a green commit that is not installed, and it has no command topic, so Home Assistant
offers no Install button (see hadeploy/selfupdate.py).

The device id (DEVICE_ID in the env file) names the discovery topic and prefixes every
unique_id, so it is what Home Assistant knows the entities by: changing it on a running install
makes Home Assistant create a second set. DEVICE_NAME is only the device's display name.
"""
from __future__ import annotations

import json
import re

from . import ACTIONS, VERSION, compose, status
from .registry import Project

ICONS = {"status": "mdi:information-outline", "pull": "mdi:source-pull", "build": "mdi:hammer-wrench",
         "restart": "mdi:restart", "deploy": "mdi:rocket-launch", "rollback": "mdi:undo-variant"}
SELF_KEY = "self_update"       # no project's components can use it: the id `self` is reserved
STATUSES = ["idle", "running", "succeeded", "failed"]

DEVICE_ID = "ha_deploy"
DEVICE_NAME = "HA Deploy"
_DEVICE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")

# Rendered by HA when the button is pressed. now() is HA's clock; the listener
# drops anything older than 30 s, so a press that sat in a queue can't fire late.
# (No range()/random: HA's template sandbox rejects ranges over 100000 items.)
CMD_TEMPLATE = ('{{"action":"{action}","request_id":"ha-{{{{ now().timestamp() | int }}}}-'
                '{{{{ now().microsecond }}}}","ts":{{{{ now().timestamp() }}}}}}')


def identity(env: dict[str, str]) -> tuple[str, str]:
    """(device id, device name) from the env file, or the defaults. The id becomes an MQTT topic
    level and a unique_id prefix, so anything but letters, digits, `_` and `-` is refused."""
    dev_id = env.get("DEVICE_ID") or DEVICE_ID
    if not _DEVICE_ID_RE.fullmatch(dev_id):
        raise ValueError(f"DEVICE_ID {dev_id!r}: use 1 to 64 letters, digits, _ or -")
    return dev_id, env.get("DEVICE_NAME") or DEVICE_NAME


def config_topic(prefix: str, device_id: str = DEVICE_ID) -> str:
    """The retained discovery payload of the device."""
    return f"{prefix}/device/{device_id}/config"


def state_topic(base: str, pid: str) -> str:
    """The retained JSON state of a project: published by the listener and by notify."""
    return f"{base}/{pid}/state"


def self_state_topic(base: str) -> str:
    """The retained JSON state of the `update` entity for ha-deploy itself (the id `self` is reserved)."""
    return f"{base}/self/state"


def hold_state_topic(base: str, pid: str) -> str:
    """Retained ON or OFF: whether the project is held. Published by the listener and by notify."""
    return f"{base}/{pid}/hold/state"


def hold_command_topic(base: str, pid: str) -> str:
    return f"{base}/{pid}/hold/set"


def compose_components(p: Project, base: str, device_id: str = DEVICE_ID) -> dict[str, dict]:
    """Both entities read the one retained state and have all of it as attributes. Home Assistant refuses an
    update message with a null version or a key it does not know, so the template picks the three it takes,
    and it cannot be told that a version is not known any more: while the state is unknown the update entity
    is unavailable, which is never "up to date". The Install button sends `pl_inst` as it is here, so it names
    the update that waits (compose.offer), and this payload is published again whenever that changes."""
    state_t = state_topic(base, p.id)
    return {
        f"{p.oid}_status": {
            "p": "sensor", "name": f"{p.name} status", "icon": "mdi:docker",
            "unique_id": f"{device_id}_{p.oid}_status",
            "default_entity_id": f"sensor.deploy_{p.oid}_status",
            "dev_cla": "enum", "ops": list(status.CONTAINER_STATUSES),
            # "None" is the MQTT sensor's own marker for "no value" (could not be inspected) -> unknown
            "stat_t": state_t, "val_tpl": "{{ value_json.status if value_json.status else 'None' }}",
            "json_attr_t": state_t,
        },
        # not <oid>_update, which is a binary sensor's while a project is in another mode
        f"{p.oid}_image_update": {
            "p": "update", "name": f"{p.name} image", "icon": "mdi:docker",
            "unique_id": f"{device_id}_{p.oid}_image_update",
            "default_entity_id": f"update.deploy_{p.oid}",
            "stat_t": state_t, "json_attr_t": state_t,
            "val_tpl": "{% if value_json.installed_version and value_json.latest_version %}"
                       "{{ {'installed_version': value_json.installed_version, "
                       "'latest_version': value_json.latest_version, 'title': value_json.title, "
                       "'in_progress': value_json.in_progress} | to_json }}"
                       "{% else %}{}{% endif %}",
            "avty": [{"t": f"{base}/availability"},
                     {"t": state_t, "val_tpl": "{{ 'online' if value_json.installed_version and "
                                               "value_json.latest_version else 'offline' }}"}],
            "avty_mode": "all",
            "cmd_t": f"{base}/{p.id}/set", "qos": 1, "retain": False,
            "pl_inst": json.dumps({"action": "upgrade", "request_id": "ha-install", "offer": compose.offer(p) or "none"}),
        },
        **hold_and_result(p, base, device_id),
    }


def hold_and_result(p: Project, base: str, device_id: str = DEVICE_ID) -> dict[str, dict]:
    state_t = state_topic(base, p.id)
    return {
        f"{p.oid}_hold": {
            "p": "switch", "name": f"{p.name} hold", "icon": "mdi:pause-octagon-outline",
            "unique_id": f"{device_id}_{p.oid}_hold",
            "default_entity_id": f"switch.deploy_{p.oid}_hold",
            "cmd_t": hold_command_topic(base, p.id), "pl_on": "ON", "pl_off": "OFF",
            "stat_t": hold_state_topic(base, p.id), "stat_on": "ON", "stat_off": "OFF",
            "qos": 1, "retain": False,
        },
        f"{p.oid}_result": {
            "p": "sensor", "name": f"{p.name} result", "icon": "mdi:clipboard-check-outline",
            "unique_id": f"{device_id}_{p.oid}_result",
            "default_entity_id": f"sensor.deploy_{p.oid}_result",
            "dev_cla": "enum", "ops": list(status.RESULTS),
            "stat_t": state_t, "json_attr_t": state_t,
            # "None" is the MQTT sensor's own marker for "no value" (not adopted yet) -> unknown
            "val_tpl": "{{ value_json.result if value_json.result else 'None' }}",
        },
    }


def components(p: Project, base: str, device_id: str = DEVICE_ID) -> dict[str, dict]:
    if p.mode == "compose":
        return compose_components(p, base, device_id)
    state_t = state_topic(base, p.id)
    out: dict[str, dict] = {}
    for a in ACTIONS:
        out[f"{p.oid}_btn_{a}"] = {
            "p": "button", "name": f"{p.name} {a}", "icon": ICONS[a],
            "unique_id": f"{device_id}_{p.oid}_{a}",
            "default_entity_id": f"button.deploy_{p.oid}_{a}",
            "cmd_t": f"{base}/{p.id}/set", "cmd_tpl": CMD_TEMPLATE.format(action=a),
            "qos": 1, "retain": False,
        }
    out[f"{p.oid}_status"] = {
        "p": "sensor", "name": f"{p.name} status", "icon": "mdi:list-status",
        "unique_id": f"{device_id}_{p.oid}_status",
        "default_entity_id": f"sensor.deploy_{p.oid}_status",
        "dev_cla": "enum", "ops": STATUSES,
        "stat_t": state_t, "val_tpl": "{{ value_json.status }}", "json_attr_t": state_t,
    }
    out[f"{p.oid}_commit"] = {
        "p": "sensor", "name": f"{p.name} commit", "icon": "mdi:source-commit",
        "unique_id": f"{device_id}_{p.oid}_commit",
        "default_entity_id": f"sensor.deploy_{p.oid}_commit",
        "stat_t": state_t,
        "val_tpl": "{{ (value_json.deployed_sha or 'unknown')[:7] }}",
    }
    out[f"{p.oid}_last_run"] = {
        "p": "sensor", "name": f"{p.name} last run", "icon": "mdi:clock-check-outline",
        "unique_id": f"{device_id}_{p.oid}_last_run",
        "default_entity_id": f"sensor.deploy_{p.oid}_last_run",
        "dev_cla": "timestamp", "stat_t": state_t,
        # "None" is the MQTT sensor's own marker for "no value" -> state unknown
        "val_tpl": "{{ value_json.finished if value_json.finished else 'None' }}",
    }
    out[f"{p.oid}_update"] = {
        "p": "binary_sensor", "name": f"{p.name} update available", "dev_cla": "update",
        "unique_id": f"{device_id}_{p.oid}_update",
        "default_entity_id": f"binary_sensor.deploy_{p.oid}_update",
        "stat_t": state_t,
        "val_tpl": "{{ 'ON' if (value_json.remote_sha and value_json.deployed_sha "
                   "and value_json.remote_sha != value_json.deployed_sha) else 'OFF' }}",
    }
    if p.mode == "release":
        # `current` means the poll looked at the newer commits and found only ignore_paths in them, so
        # there is no update until it records a target again
        out[f"{p.oid}_update"]["val_tpl"] = (
            "{{ 'ON' if (value_json.remote_sha and value_json.deployed_sha "
            "and value_json.remote_sha != value_json.deployed_sha "
            "and (value_json.target or value_json.result != 'current')) else 'OFF' }}")
        out.update(hold_and_result(p, base, device_id))
    return out


def self_component(base: str, device_id: str = DEVICE_ID) -> dict:
    """The `update` entity for ha-deploy itself. Deliberately no cmd_t and no payload_install: it
    reports, and nothing in Home Assistant can make ha-deploy install itself."""
    return {
        "p": "update", "name": "Self update", "icon": "mdi:package-up",
        "unique_id": f"{device_id}_self_update",
        "default_entity_id": "update.deploy_self",
        "stat_t": self_state_topic(base),
    }


def device_payload(projects: dict[str, Project], base: str,
                   previous: dict[str, str] | None = None, *,
                   device_id: str = DEVICE_ID, device_name: str = DEVICE_NAME) -> dict:
    """previous: {component key: platform} from the last publish (for removals)."""
    cmps: dict[str, dict] = {}
    for p in sorted(projects.values(), key=lambda x: x.id):
        cmps.update(components(p, base, device_id))
    cmps[SELF_KEY] = self_component(base, device_id)
    # A component dropped from the registry is removed by sending it with its platform only.
    for key, platform in sorted((previous or {}).items()):
        if key not in cmps:
            cmps[key] = {"p": platform}
    return {
        "dev": {"ids": [device_id], "name": device_name, "mf": "SDNick484",
                "mdl": "ha-deploy", "sw": VERSION},
        "o": {"name": "ha-deploy", "sw": VERSION, "url": "https://github.com/SDNick484/ha-deploy"},
        "avty": [{"t": f"{base}/availability"}],
        "qos": 1,
        "cmps": cmps,
    }
