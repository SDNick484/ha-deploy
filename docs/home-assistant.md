# Home Assistant: notifications

A successful deploy is silent. These events are what reach a phone, through one automation in
Home Assistant that listens on `homelab/deploy/+/event` (the base topic `homelab/deploy` is the
default; use your `BASE_TOPIC` if you changed it).

`ha-deploy poll` publishes an event for each of these, never retained, at QoS 1. An upgrade of a compose project
sends the first three as well, whoever started it:

| `kind` | when | `priority` |
|---|---|---|
| `rolled_back` | a deploy failed after the switch and the old release is running again | `normal` |
| `rollback_failed` | the rollback did not end healthy; the app is held for a person | `high` |
| `failed_before_switch` | a deploy failed before anything was switched (the build, usually); the old release never stopped | `normal` |
| `stale_hold` | an app has been held for 3 days while its branch has a newer commit, or a compose project while a newer image waits; repeated every 24 hours | `normal` |
| `image_available` | a tag that a compose project uses points at a newer image; once for each image and digest | `normal` |
| `stuck` | the deployer needs a person (GitHub unreachable for an hour, a rejected token, CI pending for 2 hours, a manifest outside its pins, a dirty checkout, a lock held for 30 minutes, an `auto=yes` upgrade that is refused); repeated at most every 24 hours per reason | `normal` |

The topic is `<base>/<id>/event`, or `<base>/deployer/event` when the problem is the deployer's
own (no project). The payload is JSON with exactly these keys:

| key | meaning |
|---|---|
| `kind` | one of the six kinds above |
| `project` | the project id, or `null` for the deployer |
| `name` | the project's display name, or `ha-deploy` |
| `sha7` | the first 7 characters of the commit concerned, or `null` |
| `previous7` | the first 7 characters of the release that was running before, or `null` |
| `step` | the step that failed (`build`, `verify`, ...; `pull`, `recreate`, or `verify` for a compose project), or `null` |
| `reason` | for `stuck`, a short name such as `github_unreachable`; for `stale_hold`, the hold's own reason; for an upgrade of a compose project, the service and what was wrong with it; else `null` |
| `log` | path of the job log on the deploy host, or `null` |
| `priority` | `normal` or `high` (only `rollback_failed` is `high`) |
| `at` | when the event was published, UTC, `2026-12-03T10:00:00Z` form |

An `image_available` payload has three more, and no other kind has them:

| key | meaning |
|---|---|
| `image` | the image reference as the compose file has it, for example `ghcr.io/example/app:latest` |
| `installed` | the digest that runs, as `sha256:` and 12 digits |
| `available` | the digest the tag points at now, in the same form |

No config value, token, or health response body is ever in a payload.

## The automation

Add it from Settings, Automations and scenes, Create automation, Create new automation, the three
dots menu, Edit in YAML (Home Assistant 2024.10 or newer for this syntax). `notify.mobile_app_phone`
is a placeholder: replace `phone` with the name of your own mobile app notify service (Developer
tools, Actions, search for `notify.mobile_app`).

```yaml
alias: Deploy events
description: Tell my phone when a deploy was rolled back, a rollback failed, a newer image is there, or the deployer is stuck.
mode: queued
max: 10
triggers:
  - trigger: mqtt
    topic: homelab/deploy/+/event
conditions:
  - condition: template
    value_template: >-
      {{ trigger.payload_json is mapping and trigger.payload_json.kind in
      ['rolled_back', 'rollback_failed', 'failed_before_switch', 'stale_hold', 'stuck', 'image_available'] }}
actions:
  - variables:
      e: "{{ trigger.payload_json }}"
      title: >-
        {% if e.kind == 'rolled_back' %}{{ e.name }} was rolled back
        {% elif e.kind == 'rollback_failed' %}{{ e.name }}: ROLLBACK FAILED
        {% elif e.kind == 'failed_before_switch' %}{{ e.name }}: deploy failed, old release still running
        {% elif e.kind == 'stale_hold' %}{{ e.name }} has been held for days
        {% elif e.kind == 'image_available' %}{{ e.name }}: a newer image is available
        {% else %}{{ e.name }} needs attention{% endif %}
      message: >-
        {% set parts = [] %}
        {% if e.sha7 %}{% set parts = parts + ['commit ' ~ e.sha7] %}{% endif %}
        {% if e.previous7 %}{% set parts = parts + ['still on ' ~ e.previous7] %}{% endif %}
        {% if e.image %}{% set parts = parts + ['image ' ~ e.image] %}{% endif %}
        {% if e.step %}{% set parts = parts + ['failed at ' ~ e.step] %}{% endif %}
        {% if e.reason %}{% set parts = parts + ['reason: ' ~ e.reason] %}{% endif %}
        {{ parts | join(', ') if parts else 'see the deploy log' }}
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

Any login on the broker can publish to this topic, so an alert is a hint to look, not proof: check
`ha-deploy list` on the host before you act on one. The condition lets only the six known kinds
through, and no field is ever the whole message, because the Home Assistant app treats some message
texts, such as `clear_notification`, as commands.

`mode: queued` keeps two events that arrive together from replacing each other. The `tag` makes a
repeated event for the same app replace its earlier notification instead of stacking. The `ttl`,
`priority`, and `channel` keys are the Android way to break through Do Not Disturb on a high
priority event, and `push.interruption-level` is the iOS one; each app ignores the other's keys.
To see what a payload looks like, subscribe to `homelab/deploy/+/event` in Settings, Devices and
services, MQTT, Configure, Listen to a topic.

## Broker permissions

The `ha-deploy` login publishes the events and the retained state, so its ACL needs write access
to `<base>/+/event` and `<base>/+/state`; see `conf/mosquitto/accesscontrollist.example`. Home
Assistant's own login already reads everything. The update entity for ha-deploy itself
(`update.deploy_self`) uses `<base>/self/state`, which the same `<base>/+/state` rule covers.

When the broker is unreachable the poll logs it and finishes the run, and an event it could not
deliver waits in `outbox.json` under `/var/lib/ha-deploy` until a later run delivers it (every run
tries, oldest first). A late event keeps its original `at`, so the notification can say when it
happened. The outbox keeps at most 50 events and nothing older than 7 days, and while it is not
empty the heartbeat file has `mqtt` in its `problems`.

# Home Assistant: the hold switch and the result sensor

Each release-mode and each compose project shows up in the ha-deploy device with these two entities (the
registry line decides: a project in recipe mode does not get them):

| entity | what it is |
|---|---|
| `switch.deploy_<oid>_hold` | on while the project is held, which stops automatic deploys of it. Turn it on to pause one app, off to let it deploy again (a hold set elsewhere is lifted on the host). `<oid>` is the project id with `-` replaced by `_`. |
| `sensor.deploy_<oid>_result` | the last result: `deployed`, `rolled_back`, `rollback_failed`, `failed_before_switch`, `current`, or `adopted` (unknown before adoption). The attributes are the whole retained state: the state file's fields (`running`, `target`, `waiting`, `hold`, `failed_sha`, ...) beside the older job fields. |

Turning the switch on records a hold with the reason `Home Assistant switch`. If the project is
already held (by a pull request label, by `ha-deploy hold`, or after a failed rollback), turning
the switch on changes nothing, and the sensor attributes keep showing the original reason. Turning
the switch off lifts only a hold that the switch set. Any other hold is lifted on the host, with
`ha-deploy release <id>`, once you have dealt with its cause: any login of the broker can send what the
switch sends. The switch then goes back to on, and `rejected` in the attributes says why. Removing a
label or merging a newer commit never lifts a hold. The switch follows what `ha-deploy hold <id>` and
`ha-deploy release <id>` do.

The deploy button of a release-mode project deploys only what the poll would deploy itself, and at once
instead of within 5 minutes. While the project is held, or the commit is marked bad or not green, the job
fails with `refused:` and the reason in the status sensor's `error`. To deploy anyway, run
`ha-deploy run <id> deploy` on the host.

Topics, for the curious: the switch publishes to `<base>/<id>/hold/set` (`ON` or `OFF`, not
retained) and reads `<base>/<id>/hold/state` (retained). A retained or malformed command is ignored.
After the listener restarts, or when Home Assistant restarts, both are republished.

Give the entities the `deploy` label like the buttons and add them to your dashboard. A hold
reminder (`stale_hold`) comes through the automation above after 3 days, and every 24 hours after.

# Home Assistant: compose projects

A project in `mode=compose` (see the README, "Compose projects") has these two entities, the hold switch and the
result sensor above, and no buttons. Rollback is not offered here: it is `ha-deploy run <id> rollback` on the host.

| entity | what it is |
|---|---|
| `update.deploy_<oid>` | on when the tag of an image points at a newer one. `installed_version` and `latest_version` are digests, `sha256:` and 12 digits; with several services, those of the first one that is behind. **Install** pulls the newer images of the project, recreates what changed, and puts the previous images back when that is not healthy; the entity shows it as in progress meanwhile. A held project refuses it. It is unavailable while the images could not be compared, for example because the registry did not answer: the reason is in the status sensor's attributes. |
| `sensor.deploy_<oid>_status` | the containers: `running`, `unhealthy`, or `stopped`; unknown when the project could not be inspected, and `error` then says why |

**Install runs whatever the tag points at**, with everything the compose file grants (README, "Trust model").
Home Assistant sends a fixed text for it, `{"action": "upgrade", "request_id": "ha-install", "offer": "..."}`,
on `<base>/<id>/set`. The `offer` names the update that waits, so a late or repeated message does nothing. When
the listener refuses one, `rejected` in the attributes says why; press it again once the entity was updated. In an
automation, use the action `update.install` with this entity.

All of them but the switch have the whole retained state (`<base>/<id>/state`) as attributes: `image_state` (`behind`, `current`,
`pinned`, or `unknown`), `health` (the HTTP status of the registry line's `health=`, or `no answer`) and
`healthy`, `error`, and `services`, a list with the `name`, `image`, `state`, `reason`, `note`, `installed`,
`local`, and `available` digest, `container` state, and container `health` of each service, and whether the
compose file was `edited` for it since. A `note` on a version tag says that only a change of that tag is reported,
not a newer version, and on any image that it failed here before. About upgrades there are `auto`, `blocked` (why
one would be refused), `unfinished`, `in_progress`, `result`, `result_at`, `failed_step`, `hold`, and `job` (the last
job: `action`, `status`, `request_id`, `started`, `finished`, `error`, and `logfile`). A poll run republishes the
state when something in it changed, and the listener does when it or Home Assistant starts.

The new image also arrives as an `image_available` event through the automation above; paste it again if you
added it before this kind existed. A card for one project:

```yaml
type: vertical-stack
cards:
  - type: entities
    title: Sample
    entities:
      - entity: sensor.deploy_sample_status
      - entity: update.deploy_sample
      - entity: sensor.deploy_sample_result
      - entity: switch.deploy_sample_hold
  - type: markdown
    content: >-
      {% for s in state_attr('sensor.deploy_sample_status', 'services') or [] %}

      **{{ s.name }}** {{ s.image }}: {{ s.state }}{{ ' (' ~ s.reason ~ ')' if s.reason else '' }}

      {% endfor %}
```

# Home Assistant: a dashboard card

Two cards that use only the cards built into Home Assistant (no custom cards). The examples use
the project id `sample` for a recipe-mode project and `sample-app` for a release-mode project. The
entity ids are `<oid>` = the project id with `-` replaced by `_`, so `sample-app` gives
`sample_app`. Replace the ids with your own.

Every entity id below comes from the discovery payload (`hadeploy/discovery.py`). The buttons
are `button.deploy_<oid>_<action>` for the six actions `status`, `pull`, `build`, `restart`,
`deploy`, and `rollback`.

### A recipe-mode project

Recipe mode has the status, commit, last-run, and update entities and the six buttons. It has no
hold switch and no result sensor.

```yaml
type: vertical-stack
cards:
  - type: entities
    title: Sample
    entities:
      - entity: sensor.deploy_sample_status
      - entity: sensor.deploy_sample_commit
      - entity: sensor.deploy_sample_last_run
      - entity: binary_sensor.deploy_sample_update
  - type: grid
    columns: 3
    square: false
    cards:
      - type: button
        name: Status
        icon: mdi:information-outline
        tap_action:
          action: perform-action
          perform_action: button.press
          target:
            entity_id: button.deploy_sample_status
      - type: button
        name: Pull
        icon: mdi:source-pull
        tap_action:
          action: perform-action
          perform_action: button.press
          target:
            entity_id: button.deploy_sample_pull
      - type: button
        name: Build
        icon: mdi:hammer-wrench
        tap_action:
          action: perform-action
          perform_action: button.press
          target:
            entity_id: button.deploy_sample_build
      - type: button
        name: Restart
        icon: mdi:restart
        tap_action:
          action: perform-action
          perform_action: button.press
          target:
            entity_id: button.deploy_sample_restart
      - type: button
        name: Deploy
        icon: mdi:rocket-launch
        tap_action:
          action: perform-action
          perform_action: button.press
          target:
            entity_id: button.deploy_sample_deploy
      - type: button
        name: Rollback
        icon: mdi:undo-variant
        tap_action:
          action: perform-action
          perform_action: button.press
          target:
            entity_id: button.deploy_sample_rollback
```

### A release-mode project

Release mode adds the hold switch and the result sensor. The markdown card reads three attributes
of the result sensor: `waiting` (null, or `{reason, since}`), `target` (a commit SHA or null), and
`hold` (null, or `{reason, by, at, pr}`). Its `reason` says why the project is held.

```yaml
type: vertical-stack
cards:
  - type: entities
    title: Sample App
    entities:
      - entity: sensor.deploy_sample_app_result
      - entity: switch.deploy_sample_app_hold
      - entity: sensor.deploy_sample_app_commit
  - type: markdown
    content: >-
      {% set w = state_attr('sensor.deploy_sample_app_result', 'waiting') %}
      {% set t = state_attr('sensor.deploy_sample_app_result', 'target') %}
      {% set h = state_attr('sensor.deploy_sample_app_result', 'hold') %}
      **Waiting:** {{ w.reason if w else 'nothing' }}

      **Target:** {{ t[:7] if t else 'none' }}

      **Held:** {{ h.reason if h else 'no' }}
  - type: grid
    columns: 2
    square: false
    cards:
      - type: button
        name: Deploy
        icon: mdi:rocket-launch
        tap_action:
          action: perform-action
          perform_action: button.press
          target:
            entity_id: button.deploy_sample_app_deploy
          confirmation:
            text: Deploy sample-app now?
      - type: button
        name: Rollback
        icon: mdi:undo-variant
        tap_action:
          action: perform-action
          perform_action: button.press
          target:
            entity_id: button.deploy_sample_app_rollback
          confirmation:
            text: Roll sample-app back to the previous release?
```

### Confirming the deploy and rollback buttons

`confirmation` is a key of `tap_action`, which is the card's own option. Set it to `true` for the
default dialog, or to a map with `text`, `title`, `confirm_text`, `dismiss_text`, or `exemptions`
(a list of `user` IDs that skip the dialog). It is set on this card's `tap_action`, so the dialog
appears only for taps on this card. The button entity has no confirmation of its own.
