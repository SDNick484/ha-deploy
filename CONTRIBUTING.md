# Contributing

Read the README first. This file says what must pass, what must be updated with a change, and how a
version is cut.

## The verification gate

A change is done when CI is green. The checks below are the ones in `.github/workflows/ci.yml`. Run
them before you open a pull request.

1. **test** (Python 3.12, 3.13, and 3.14, in `python:<version>-alpine`, as root, with git and
   mosquitto installed). The end-to-end tests exercise the root helper and skip without mosquitto:

   ```sh
   python -m pytest tests -q
   sh -n install.sh
   ```

2. **lint** (ruff settings are in `pyproject.toml`; shellcheck runs on the shell scripts):

   ```sh
   pipx run ruff==0.17.6 check .
   shellcheck install.sh tests/container/run.sh tests/container/rc-service bin/ha-deploy
   shellcheck -s sh --exclude=SC2034 openrc/ha-deploy.initd
   ```

3. **container** (the release-mode rehearsal in Alpine: install, adopt, deploy, and a rolled-back
   deploy). It must end with `ALL OK`:

   ```sh
   docker run --rm -v "$PWD":/src:ro alpine:3.24 sh /src/tests/container/run.sh
   ```

On a workstation, `.venv/bin/python -m pytest tests -q` is a quick check, but tests skip without
mosquitto or root there. Only the CI run counts. A skipped test is not a pass, and a test is never
loosened to get green.

## Every change updates the changelog

Add one line under `## [Unreleased]` in `CHANGELOG.md`, in the Added, Changed, or Fixed group. One
bullet per line, one sentence, no version heading. Do not edit a released version's section.

## Changes that must be updated together

- **A contract** needs a note in the document that states it, in the same change:
  - the manifest format (`deploy/app.toml`): `docs/contract.md`. A field is never added, renamed, or
    dropped without a new `schema` number;
  - the state file schema and the status files: the README section that describes the file (see
    "Files on the host" and "Registry summary");
  - the MQTT event payload keys: the README "Events over MQTT" section, and the payload keys in
    `docs/home-assistant.md`.
- **A new command** goes in the module docstring of `hadeploy/cli.py` and in README "Local commands".
- **A new env key** goes in `conf/ha-deploy.env.example` and in the README.
- **A new file on the host** goes in README "Files on the host".

## Privacy: this repository is public

Its history is public too, so a name or address that is removed in a later commit is still visible.
Before you commit, check the staged diff for anything that identifies a person, a network, or a host.

- Names: placeholders such as `Alex`, `Sam`, or `Jordan`. The copyright holder in `LICENSE`, the
  author field, and the copyright line are the only real names.
- IP addresses: only from `192.0.2.0/24`, `198.51.100.0/24`, or `203.0.113.0/24`.
- Hostnames and domains: `example.com` and names under it. The example project id is `sample`.
- No LAN addresses, MAC addresses, tailnet names, tokens, passwords, or keys. Site-specific values go
  in `/etc/ha-deploy/` on the host, or in a git-ignored file such as the ones under `conf/mosquitto/`.

## Releasing

The version is the `VERSION` constant in `hadeploy/__init__.py`. Home Assistant shows it as the
device's software version, and `install.sh` prints it at the end of an install. Tags are `v<version>`.

1. On a branch, set `VERSION` to the next version, for example `0.7.4`.
2. In `CHANGELOG.md`, move the `[Unreleased]` bullets under a new heading `## [<version>] - YYYY-MM-DD`
   with the date of the change. Leave an empty `## [Unreleased]` above it with the Added, Changed,
   and Fixed headings. Update the link references at the bottom of the file.
3. Run the gate above, open one pull request against `main`, and merge it once CI is green.
4. The owner tags `v<version>` on `main` and publishes the GitHub release. Neither a session nor a
   workflow does this, and no workflow in this repository publishes anything.

Installing a tagged version is described in the README under "Install / upgrade".
