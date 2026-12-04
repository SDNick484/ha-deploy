# Home Assistant: notifications

A successful deploy is silent. These events are what reach a phone, through one automation in
Home Assistant that listens on `homelab/deploy/+/event` (the base topic `homelab/deploy` is the
default; use your `BASE_TOPIC` if you changed it).

`ha-deploy poll` publishes an event for each of these, never retained, at QoS 1:

| `kind` | when | `priority` |
|---|---|---|
| `rolled_back` | a deploy failed after the switch and the old release is running again | `normal` |
| `rollback_failed` | the rollback did not end healthy; the app is held for a person | `high` |
| `failed_before_switch` | a deploy failed before anything was switched (the build, usually); the old release never stopped | `normal` |
| `stale_hold` | an app has been held for 3 days while its branch has a newer commit; repeated every 24 hours | `normal` |
| `stuck` | the deployer needs a person (GitHub unreachable for an hour, a rejected token, CI pending for 2 hours, a manifest outside its pins, a dirty checkout, a lock held for 30 minutes); repeated at most every 24 hours per reason | `normal` |

The topic is `<base>/<id>/event`, or `<base>/deployer/event` when the problem is the deployer's
own (no project). The payload is JSON with exactly these keys, and nothing else is ever added:

| key | meaning |
|---|---|
| `kind` | one of the five kinds above |
| `project` | the project id, or `null` for the deployer |
| `name` | the project's display name, or `ha-deploy` |
| `sha7` | the first 7 characters of the commit concerned, or `null` |
| `previous7` | the first 7 characters of the release that was running before, or `null` |
| `step` | the step that failed (`build`, `verify`, ...), or `null` |
| `reason` | for `stuck`, a short name such as `github_unreachable`; for `stale_hold`, the hold's own reason; else `null` |
| `log` | path of the job log on the deploy host, or `null` |
| `priority` | `normal` or `high` (only `rollback_failed` is `high`) |
| `at` | when the event was published, UTC, `2026-12-03T10:00:00Z` form |

No config value, token, or health response body is ever in a payload.

## The automation

Add it from Settings, Automations and scenes, Create automation, Create new automation, the three
dots menu, Edit in YAML (Home Assistant 2024.10 or newer for this syntax). `notify.mobile_app_phone`
is a placeholder: replace `phone` with the name of your own mobile app notify service (Developer
tools, Actions, search for `notify.mobile_app`).

```yaml
alias: Deploy events
description: Tell my phone when a deploy was rolled back, a rollback failed, or the deployer is stuck.
mode: queued
max: 10
triggers:
  - trigger: mqtt
    topic: homelab/deploy/+/event
conditions: []
actions:
  - variables:
      e: "{{ trigger.payload_json }}"
      title: >-
        {% if e.kind == 'rolled_back' %}{{ e.name }} was rolled back
        {% elif e.kind == 'rollback_failed' %}{{ e.name }}: ROLLBACK FAILED
        {% elif e.kind == 'failed_before_switch' %}{{ e.name }}: deploy failed, old release still running
        {% elif e.kind == 'stale_hold' %}{{ e.name }} has been held for days
        {% else %}{{ e.name }} needs attention{% endif %}
      message: >-
        {% set parts = [] %}
        {% if e.sha7 %}{% set parts = parts + ['commit ' ~ e.sha7] %}{% endif %}
        {% if e.previous7 %}{% set parts = parts + ['still on ' ~ e.previous7] %}{% endif %}
        {% if e.step %}{% set parts = parts + ['failed at ' ~ e.step] %}{% endif %}
        {% if e.reason %}{% set parts = parts + [e.reason] %}{% endif %}
        {{ parts | join(', ') if parts else e.kind }}
  - choose:
      - conditions:
          - condition: template
            value_template: "{{ e.priority == 'high' }}"
        sequence:
          - action: notify.mobile_app_phone
            data:
              title: "{{ title }}"
              message: "{{ message }}"
              data:
                tag: "deploy-{{ e.project or 'deployer' }}"
                ttl: 0
                priority: high
                channel: deploy-alerts
                push:
                  interruption-level: time-sensitive
    default:
      - action: notify.mobile_app_phone
        data:
          title: "{{ title }}"
          message: "{{ message }}"
          data:
            tag: "deploy-{{ e.project or 'deployer' }}"
```

`mode: queued` keeps two events that arrive together from replacing each other. The `tag` makes a
repeated event for the same app replace its earlier notification instead of stacking. The `ttl`,
`priority`, and `channel` keys are the Android way to break through Do Not Disturb on a high
priority event, and `push.interruption-level` is the iOS one; each app ignores the other's keys.
To see what a payload looks like, subscribe to `homelab/deploy/+/event` in Settings, Devices and
services, MQTT, Configure, Listen to a topic.

## Broker permissions

The `ha-deploy` login publishes the events and the retained state, so its ACL needs write access
to `<base>/+/event` and `<base>/+/state`; see `conf/mosquitto/accesscontrollist.example`. Home
Assistant's own login already reads everything.

When the broker is unreachable the poll logs it and finishes the run, and an event it could not
deliver waits in `outbox.json` under `/var/lib/ha-deploy` until a later run delivers it (every run
tries, oldest first). A late event keeps its original `at`, so the notification can say when it
happened. The outbox keeps at most 50 events and nothing older than 7 days, and while it is not
empty the heartbeat file has `mqtt` in its `problems`.

# Home Assistant: the hold switch and the result sensor

Each release-mode project shows up in the ha-deploy device with two extra entities (the
registry line decides: a project in `mode=release` gets them, the others do not):

| entity | what it is |
|---|---|
| `switch.deploy_<oid>_hold` | on while the project is held, which stops automatic deploys of it. Turn it on to pause one app, off to let it deploy again. `<oid>` is the project id with `-` replaced by `_`. |
| `sensor.deploy_<oid>_result` | the last result: `deployed`, `rolled_back`, `rollback_failed`, `failed_before_switch`, `current`, or `adopted` (unknown before adoption). The attributes are the whole retained state: the state file's fields (`running`, `target`, `waiting`, `hold`, `failed_sha`, ...) beside the older job fields. |

Turning the switch on records a hold with the reason `Home Assistant switch`. If the project is
already held (by a pull request label, by `ha-deploy hold`, or after a failed rollback), turning
the switch on changes nothing, and the sensor attributes keep showing the original reason. The
switch is also what turns a hold off once you have dealt with its cause; removing a label or
merging a newer commit never does. Change it from the shell with `ha-deploy hold <id>` and
`ha-deploy release <id>` and the switch follows.

Topics, for the curious: the switch publishes to `<base>/<id>/hold/set` (`ON` or `OFF`, not
retained) and reads `<base>/<id>/hold/state` (retained). A retained or malformed command is ignored.
After the listener restarts, or when Home Assistant restarts, both are republished.

Give the entities the `deploy` label like the buttons and add them to your dashboard. A hold
reminder (`stale_hold`) comes through the automation above after 3 days, and every 24 hours after.
