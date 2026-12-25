"""The one place an MQTT client is built: credentials, protocol, and TLS.

The listener, the one-shot publisher (notify.py), and `ha-deploy pub` all call `build_client`, so a
TLS setting applies to every one of them. Certificate verification is always on; there is no
setting that turns it off. `MQTT_TLS=1` verifies the broker against the system trust store, and
`MQTT_CA` (an absolute path to a PEM file) adds a private certificate authority to that.
"""
from __future__ import annotations

import ipaddress
import os

DEFAULT_PORT = 1883


class MqttConfigError(ValueError):
    """The MQTT settings in the env file cannot be used."""


def tls_enabled(env: dict) -> bool:
    """Raises MqttConfigError for a value that is neither 0 nor 1: whoever wrote `true`, or left a
    comment on the line, asked for TLS, and must not get a plain-text connection instead."""
    value = env.get("MQTT_TLS", "")
    if value not in ("", "0", "1"):
        raise MqttConfigError(f"MQTT_TLS must be 0 or 1 with nothing after it on the line, not {value[:60]!r}")
    return value == "1"


def _on_this_host(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def ca_file(env: dict) -> str | None:
    """The validated MQTT_CA path, or None when it is unset or empty. Only meaningful with MQTT_TLS=1.
    Raises MqttConfigError for a relative path, or a file that is missing or cannot be read."""
    path = env.get("MQTT_CA", "")
    if not path:
        return None
    if not os.path.isabs(path):
        raise MqttConfigError(f"MQTT_CA {path!r} must be an absolute path")
    try:
        with open(path, "rb") as f:
            f.read(1)
    except OSError as e:
        raise MqttConfigError(f"MQTT_CA {path!r} cannot be read: {e.strerror or e}") from e
    return path


def build_client(env: dict, client_id: str, *, clean_session: bool = True):
    """A configured paho client that is not connected yet. Raises MqttConfigError when MQTT_TLS is
    not 0 or 1, and when MQTT_CA is set (with MQTT_TLS=1) to a path that is not an absolute,
    readable file; it never falls back to a plain or an unverified connection."""
    import paho.mqtt.client as mqtt
    ca = ca_file(env) if tls_enabled(env) else None
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id,
                    clean_session=clean_session, protocol=mqtt.MQTTv311)
    c.username_pw_set(env["MQTT_USER"], env.get("MQTT_PASSWORD", ""))
    if tls_enabled(env):
        if ca:
            c.tls_set(ca_certs=ca)
        else:
            c.tls_set()
    return c


def check(env: dict) -> tuple[list[str], list[str]]:
    """What `ha-deploy check` reports about the broker's TLS settings: (errors, warnings)."""
    errors, warnings = [], []
    try:
        tls = tls_enabled(env)
    except MqttConfigError as e:
        return [str(e)], []
    if tls:
        try:
            ca_file(env)
        except MqttConfigError as e:
            errors.append(str(e))
        if env.get("MQTT_PORT", str(DEFAULT_PORT)).strip() == str(DEFAULT_PORT):
            warnings.append(f"MQTT_TLS=1 with MQTT_PORT={DEFAULT_PORT}: that is the plain-text port "
                            "(TLS brokers usually listen on 8883)")
        return errors, warnings
    if env.get("MQTT_CA"):
        warnings.append("MQTT_CA is set but MQTT_TLS is not 1, so it is ignored")
    host = env.get("MQTT_HOST", "")
    if host and not _on_this_host(host):
        warnings.append(f"MQTT_TLS is not 1: the broker password and every command cross the network to {host} "
                        "in plain text")
    return errors, warnings
