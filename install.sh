#!/bin/sh
# Install or upgrade ha-deploy on an Alpine host (OpenRC). Run as root from a checkout:
#   git clone https://github.com/SDNick484/ha-deploy /usr/local/src/ha-deploy
#   sh /usr/local/src/ha-deploy/install.sh
# The checkout must belong to root: it refuses one that the deploy user, or anyone else, could change.
# Safe to re-run: keeps /etc/ha-deploy/{ha-deploy.env,projects.conf}, state and logs.
#
# Layout:
#   /opt/ha-deploy/{lib,bin,venv}      code (root:root, read-only to deploy)
#   /opt/ha-deploy/COMMIT              the commit this install came from: SHA, checkout path, owner/name
#                                      (root 0644; none when the checkout is dirty or not on GitHub)
#   /etc/ha-deploy/                    env (root:deploy 0640), projects.conf (root 0644), keys/
#   /etc/doas.d/ha-deploy.conf         generated from projects.conf (root 0400)
#   /var/lib/ha-deploy/                deploy's state, artifacts, locks (deploy 0750)
#   /var/lib/ha-deploy-root/           root-only promote and request staging (0700)
#   /var/lib/ha-deploy-build/          release-mode build scratch (root 0711; per job root:deploy-build-<id> 0750)
#   /var/lib/ha-deploy-fetch/          root's own copies of release-mode repos (root 0711; per project deploy-fetch 0700)
#   /var/lib/ha-deploy-status/         release-mode public state files (deploy 0755)
#   /var/backups/ha-deploy/<id>/       pre-deploy data snapshots, last 5 (root 0700)
#   /var/log/ha-deploy/                listener.log, poll.log, and <id>/<time>-<action>.log
#   /etc/crontabs/deploy               the poll, every 5 minutes (created once, never overwritten)
#
# Not installed here: the broker ACL lives on the HA host. Copy
# conf/mosquitto/{accesscontrollist,acl.conf}.example to the names without .example and
# follow conf/mosquitto/README.md.
set -eu
umask 022

HERE=$(cd "$(dirname "$0")" && pwd)
PREFIX=/opt/ha-deploy
ETC=/etc/ha-deploy
PAHO_VERSION=2.1.0
say() { printf '==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run as root"
[ -f /etc/alpine-release ] || die "this installer is for Alpine"
[ -f "$HERE/hadeploy/__init__.py" ] || die "run from an ha-deploy checkout"
[ -x /sbin/rc-service ] || die "/sbin/rc-service not found"
# What is here becomes the code doas runs as root. This cannot protect a run whose install.sh was
# already changed; it is here so that such a checkout is never the one in use.
untrusted() {
	die "$1 can be changed by a user other than root, so root must not install from here. Use a checkout of root's own:
    git clone https://github.com/SDNick484/ha-deploy /usr/local/src/ha-deploy && sh /usr/local/src/ha-deploy/install.sh"
}
bad=$(find "$HERE" \( ! -user root -o ! -type l \( -perm -0020 -o -perm -0002 \) \) | head -n 1)
[ -z "$bad" ] || untrusted "$bad"
up=$HERE
while [ "$up" != / ]; do
	up=$(dirname "$up")
	# In a sticky directory, such as /tmp, only its owner can rename or remove what root made.
	[ -n "$(find "$up" -maxdepth 0 -user root \( -perm -1000 -o ! -perm -0020 ! -perm -0002 \))" ] || untrusted "$up"
done
cd /   # what runs as deploy below must start somewhere deploy can enter (not /root)

say "Packages"
apk add --no-cache python3 py3-pip git doas sqlite openssh-client su-exec logrotate >/dev/null </dev/null
python3 -c 'import sys; assert sys.version_info >= (3, 12)' || die "need Python 3.12+ (tarfile data filter)"

say "User deploy"
grep -q '^deploy:' /etc/group || addgroup -S deploy
id deploy >/dev/null 2>&1 || adduser -S -D -H -h /var/lib/ha-deploy -s /sbin/nologin -G deploy deploy

say "User deploy-fetch"
# Runs root's own git fetches of release-mode repos and nothing else. It is not deploy and no
# build user, so neither can change what root builds a release from.
grep -q '^deploy-fetch:' /etc/group || addgroup -S deploy-fetch
id deploy-fetch >/dev/null 2>&1 || adduser -S -D -H -h /var/empty -s /sbin/nologin -G deploy-fetch deploy-fetch

say "Directories"
install -d -m 0755 -o root -g root "$PREFIX" "$PREFIX/bin" /srv/apps /srv/mcp /srv/steam /srv/ops
install -d -m 0750 -o root -g deploy "$ETC" "$ETC/keys"
install -d -m 0750 -o deploy -g deploy /var/lib/ha-deploy /var/lib/ha-deploy/artifacts /var/log/ha-deploy
install -d -m 0700 -o root -g root /var/lib/ha-deploy-root /var/backups/ha-deploy
install -d -m 0711 -o root -g root /var/lib/ha-deploy-build /var/lib/ha-deploy-fetch
install -d -m 0755 -o deploy -g deploy /var/lib/ha-deploy-status
for d in /srv/apps /srv/mcp /srv/steam /srv/ops; do chown deploy:deploy "$d"; done

say "Code -> $PREFIX"
# Releases before 0.7.0 had the Home Assistant device id and name fixed in the code. Home
# Assistant knows the entities by that id, and a new one would create a second set, so an upgrade
# keeps it: read it from the installed copy and append it to the env file. This happens before
# the code is replaced, so a run that stops later cannot lose it.
OLD_DISC=$PREFIX/lib/hadeploy/discovery.py
if [ -f "$OLD_DISC" ] && [ -f "$ETC/ha-deploy.env" ] && ! grep -q '^DEVICE_ID = ' "$OLD_DISC" \
		&& ! grep -q '^DEVICE_ID=' "$ETC/ha-deploy.env"; then
	OLD_ID=$(sed -n 's/.*"dev": {"ids": \["\([A-Za-z0-9_-]\{1,64\}\)"\].*/\1/p' "$OLD_DISC" | head -n1)
	OLD_NAME=$(sed -n 's/.*"dev": {"ids": \[[^]]*\], "name": "\([^"]*\)".*/\1/p' "$OLD_DISC" | head -n1)
	if [ -n "$OLD_ID" ]; then
		# The grep only reads the file before the append lands, so there is no race.
		# shellcheck disable=SC2094
		{
			echo "# Kept by install.sh on the upgrade to 0.7.0: the identity Home Assistant already knows."
			echo "DEVICE_ID=$OLD_ID"
			if [ -n "$OLD_NAME" ] && ! grep -q '^DEVICE_NAME=' "$ETC/ha-deploy.env"; then
				echo "DEVICE_NAME=\"$OLD_NAME\""
			fi
		} >> "$ETC/ha-deploy.env"
		echo "    kept DEVICE_ID from the installed release in $ETC/ha-deploy.env"
	fi
fi
# What is installed is about to change, so a record of the old install must not outlive it.
rm -f "$PREFIX/COMMIT" "$PREFIX/COMMIT.new"
rm -rf "$PREFIX/lib.new"
mkdir -p "$PREFIX/lib.new"
cp -r "$HERE/hadeploy" "$PREFIX/lib.new/"
find "$PREFIX/lib.new" -name __pycache__ -prune -exec rm -rf {} +
rm -rf "$PREFIX/lib.old"; [ -d "$PREFIX/lib" ] && mv "$PREFIX/lib" "$PREFIX/lib.old"
mv "$PREFIX/lib.new" "$PREFIX/lib"; rm -rf "$PREFIX/lib.old"
install -m 0755 "$HERE/bin/ha-deploy" "$HERE/bin/ha-deploy-root" "$PREFIX/bin/"
ln -sf "$PREFIX/bin/ha-deploy" /usr/local/bin/ha-deploy
chown -R root:root "$PREFIX/lib" "$PREFIX/bin"
chmod -R go-w "$PREFIX/lib"
# compile as root so deploy never needs to write __pycache__ next to the code
python3 -m compileall -q "$PREFIX/lib"

say "Installed commit"
# Home Assistant shows when main has a green commit that is not this one (notify only: nothing
# installs ha-deploy but you, running this script). A checkout that is dirty, not a git repository,
# or not from GitHub records nothing, and the feature then reports "unknown" instead of guessing.
# Written here, as root, after the code is in place, so the deploy user can never put a commit in it.
record_commit() {
	gitc() { git -c "safe.directory=$HERE" -c core.fsmonitor=false -C "$HERE" "$@"; }
	sha=$(gitc rev-parse --verify HEAD 2>/dev/null) || { echo "    not a git checkout: no commit recorded"; return 0; }
	case $sha in *[!0-9a-f]*) sha= ;; esac
	[ "${#sha}" = 40 ] || { echo "    no 40 character commit id: none recorded"; return 0; }
	changes=$(gitc status --porcelain 2>/dev/null) || { echo "    cannot read the checkout's status: no commit recorded"; return 0; }
	[ -z "$changes" ] || { echo "    checkout has local changes: no commit recorded"; return 0; }
	url=$(gitc config --get remote.origin.url 2>/dev/null) || url=
	case $url in
		https://github.com/*|ssh://git@github.com/*|git@github.com:*) repo=${url#*github.com[:/]} ;;
		*) echo "    origin is not a plain GitHub URL: no commit recorded"; return 0 ;;
	esac
	repo=${repo%/}; repo=${repo%.git}
	printf '%s\n' "$repo" | grep -Eq '^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$' || { echo "    origin is not owner/name: no commit recorded"; return 0; }
	printf '%s\n%s\n%s\n' "$sha" "$HERE" "$repo" > "$PREFIX/COMMIT.new"
	chown root:root "$PREFIX/COMMIT.new"; chmod 0644 "$PREFIX/COMMIT.new"
	mv "$PREFIX/COMMIT.new" "$PREFIX/COMMIT"
	echo "    recorded $(printf '%.7s' "$sha") from $HERE"
}
record_commit

say "Python venv (paho-mqtt $PAHO_VERSION)"
[ -x "$PREFIX/venv/bin/python3" ] || python3 -m venv "$PREFIX/venv"
"$PREFIX/venv/bin/pip" install --quiet --disable-pip-version-check "paho-mqtt==$PAHO_VERSION" </dev/null
SITE=$("$PREFIX/venv/bin/python3" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')
echo "$PREFIX/lib" > "$SITE/ha-deploy.pth"
chown -R root:root "$PREFIX/venv"

say "Config"
if [ ! -f "$ETC/ha-deploy.env" ]; then
	install -m 0640 -o root -g deploy "$HERE/conf/ha-deploy.env.example" "$ETC/ha-deploy.env"
	echo "    created $ETC/ha-deploy.env"
fi
chown root:deploy "$ETC/ha-deploy.env"; chmod 0640 "$ETC/ha-deploy.env"
if [ ! -f "$ETC/projects.conf" ]; then
	install -m 0644 -o root -g root "$HERE/conf/projects.conf.example" "$ETC/projects.conf"
	echo "    created $ETC/projects.conf"
fi
chown root:root "$ETC/projects.conf"; chmod 0644 "$ETC/projects.conf"

say "Service"
install -m 0755 "$HERE/openrc/ha-deploy.initd" /etc/init.d/ha-deploy
cat > /etc/logrotate.d/ha-deploy <<'EOF'
/var/log/ha-deploy/listener.log /var/log/ha-deploy/poll.log {
	weekly
	maxsize 10M
	rotate 8
	compress
	missingok
	notifempty
	copytruncate
}
EOF
# An unparsable config leaves both logs growing without bound, with no sign of it.
logrotate -d /etc/logrotate.d/ha-deploy >/dev/null 2>&1 ||
	die "/etc/logrotate.d/ha-deploy does not parse: run logrotate -d /etc/logrotate.d/ha-deploy to see why"
cat > /etc/periodic/daily/ha-deploy-cleanup <<'EOF'
#!/bin/sh
# ha-deploy: drop per-job logs older than 90 days. As deploy, which owns the directories and could
# otherwise lead root's find somewhere else with a link.
cd / && su-exec deploy find /var/log/ha-deploy -mindepth 2 -name '*.log' -mtime +90 -delete 2>/dev/null
EOF
chmod 0755 /etc/periodic/daily/ha-deploy-cleanup

say "Poll (cron, as deploy)"
# Every 5 minutes: deploy the newest green commit of each adopted release-mode project. Written
# only when absent, so a line you commented out to pause polling, or changed, stays as it is.
# Needs busybox crond running (rc-update add crond default; rc-service crond start).
if [ ! -e /etc/crontabs/deploy ] && [ ! -L /etc/crontabs/deploy ]; then
	mkdir -p /etc/crontabs
	( umask 077
	  printf '%s\n' \
		'# ha-deploy poll: comment the next line out to pause all automatic deploys' \
		'*/5 * * * * /usr/local/bin/ha-deploy poll >>/var/log/ha-deploy/poll.log 2>&1' \
		> /etc/crontabs/deploy )
	echo "    created /etc/crontabs/deploy"
fi

say "doas rules"
"$PREFIX/bin/ha-deploy-root" sync-doas

say "Checks (as deploy)"
# In a session of its own, with no way to this terminal: what runs as deploy could otherwise type into
# root's shell, or read what root types next. The substitution keeps the exit status.
if CHECKED=$(HOME=/var/lib/ha-deploy setsid su-exec deploy "$PREFIX/bin/ha-deploy" check </dev/null 2>&1); then
	printf '%s\n' "$CHECKED"
else
	printf '%s\n' "$CHECKED" "    (fix the items above, then: rc-service ha-deploy restart)"
fi

rc-update add ha-deploy default >/dev/null 2>&1 || true
if grep -q '^MQTT_PASSWORD=.' "$ETC/ha-deploy.env" && grep -q '^MQTT_HOST=.' "$ETC/ha-deploy.env"; then
	# Restart if it runs, else start. A failed restart also falls through to start, which is intended.
	# shellcheck disable=SC2015
	rc-service ha-deploy status >/dev/null 2>&1 && rc-service ha-deploy restart || rc-service ha-deploy start
	sleep 3; tail -n 5 /var/log/ha-deploy/listener.log
else
	echo "    set MQTT_HOST and MQTT_PASSWORD in $ETC/ha-deploy.env, then: rc-service ha-deploy start"
fi
# The poll, the log rotation, and the daily cleanup all need busybox crond. The installer does not
# enable it: that stays the owner's step (see README).
pidof crond >/dev/null 2>&1 ||
	echo "NOTE: crond is not running. The poll, log rotation, and daily cleanup need it: rc-update add crond default && rc-service crond start"
say "Done. Version $("$PREFIX/venv/bin/python3" -I -c 'import hadeploy; print(hadeploy.VERSION)')"
