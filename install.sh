#!/bin/sh
# Install or upgrade ha-deploy on an Alpine host (OpenRC). Run as root from a checkout:
#   cd /srv/ops/ha-deploy && sh install.sh
# Safe to re-run: keeps /etc/ha-deploy/{ha-deploy.env,projects.conf}, state and logs.
#
# Layout:
#   /opt/ha-deploy/{lib,bin,venv}      code (root:root, read-only to deploy)
#   /etc/ha-deploy/                    env (root:deploy 0640), projects.conf (root 0644), keys/
#   /etc/doas.d/ha-deploy.conf         generated from projects.conf (root 0400)
#   /var/lib/ha-deploy/                deploy's state, artifacts, locks (deploy 0750)
#   /var/lib/ha-deploy-root/           root-only promote and request staging (0700)
#   /var/lib/ha-deploy-build/          release-mode build scratch (root 0711; per job root:deploy-build 0750)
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
cd /   # every `su deploy` below must start somewhere deploy can enter (not /root)

say "Packages"
apk add --no-cache python3 py3-pip git doas sqlite openssh-client su-exec >/dev/null </dev/null
python3 -c 'import sys; assert sys.version_info >= (3, 12)' || die "need Python 3.12+ (tarfile data filter)"

say "User deploy"
grep -q '^deploy:' /etc/group || addgroup -S deploy
id deploy >/dev/null 2>&1 || adduser -S -D -H -h /var/lib/ha-deploy -s /sbin/nologin -G deploy deploy

say "User deploy-build"
# Runs release-mode repo build commands and nothing else: no home, no shell, its own group.
grep -q '^deploy-build:' /etc/group || addgroup -S deploy-build
id deploy-build >/dev/null 2>&1 || adduser -S -D -H -h /var/empty -s /sbin/nologin -G deploy-build deploy-build

say "Directories"
install -d -m 0755 -o root -g root "$PREFIX" "$PREFIX/bin" /srv/apps /srv/mcp /srv/steam /srv/ops
install -d -m 0750 -o root -g deploy "$ETC" "$ETC/keys"
install -d -m 0750 -o deploy -g deploy /var/lib/ha-deploy /var/lib/ha-deploy/artifacts /var/log/ha-deploy
install -d -m 0700 -o root -g root /var/lib/ha-deploy-root /var/backups/ha-deploy
install -d -m 0711 -o root -g root /var/lib/ha-deploy-build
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
setenv() {  # setenv KEY VALUE: only fills a key that is empty
	if grep -q "^$1=$" "$ETC/ha-deploy.env"; then
		awk -v k="$1" -v v="$2" 'BEGIN{FS=OFS="="} $1==k && $2=="" {$0=k"="v} {print}' \
			"$ETC/ha-deploy.env" > "$ETC/ha-deploy.env.new"
		cat "$ETC/ha-deploy.env.new" > "$ETC/ha-deploy.env"; rm -f "$ETC/ha-deploy.env.new"
		echo "    set $1"
	fi
}
# Broker address: reuse the one the Sofabaton MCP server already talks to.
HOST=$(sed -n 's#^SOFABATON_MQTT_URL=mqtts\{0,1\}://\([^@]*@\)\{0,1\}\([^:/]*\).*#\2#p' \
	/etc/mcp-server-sofabaton/env 2>/dev/null | head -n1)
[ -n "$HOST" ] && setenv MQTT_HOST "$HOST"
# Password generated in Phase 1 (never typed into chat); the line is removed once used.
LOGINS=/root/mqtt-new-logins.txt
if [ -f "$LOGINS" ] && grep -q '^ha-deploy ' "$LOGINS"; then
	setenv MQTT_PASSWORD "$(awk '$1=="ha-deploy"{print $2}' "$LOGINS")"
	sed -i '/^ha-deploy /d' "$LOGINS"
fi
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
	rotate 8
	compress
	missingok
	notifempty
	copytruncate
}
EOF
cat > /etc/periodic/daily/ha-deploy-cleanup <<'EOF'
#!/bin/sh
# ha-deploy: drop per-job logs older than 90 days
find /var/log/ha-deploy -mindepth 2 -name '*.log' -mtime +90 -delete 2>/dev/null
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
su -s /bin/sh deploy -c "cd / && HOME=/var/lib/ha-deploy $PREFIX/bin/ha-deploy check" || echo "    (fix the items above, then: rc-service ha-deploy restart)"

rc-update add ha-deploy default >/dev/null 2>&1 || true
if grep -q '^MQTT_PASSWORD=.' "$ETC/ha-deploy.env" && grep -q '^MQTT_HOST=.' "$ETC/ha-deploy.env"; then
	rc-service ha-deploy status >/dev/null 2>&1 && rc-service ha-deploy restart || rc-service ha-deploy start
	sleep 3; tail -n 5 /var/log/ha-deploy/listener.log
else
	echo "    MQTT_HOST / MQTT_PASSWORD not set in $ETC/ha-deploy.env yet; service not started"
fi
say "Done. Version $("$PREFIX/venv/bin/python3" -I -c 'import hadeploy; print(hadeploy.VERSION)')"
