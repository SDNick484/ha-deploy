#!/bin/sh
# Phase 2c: install MCP servers on this host with their own deploy/alpine/install.sh, configure
# them like the servers already running here, and register them with ha-deploy.
#
#   export HA_DEPLOY_LAN_IP=192.0.2.10 HA_DEPLOY_PUBLIC_HOST=mcp.example.com   # required
#   sh onboard-mcp.sh onkyo shieldtv misterfpga batocera pixelcade steam-backlog
#   ARCADE_HOST=192.0.2.20 sh onboard-mcp.sh batocera pixelcade      # sets BATOCERA_/PIXELCADE_URL
#
# HA_DEPLOY_LAN_IP       this host's LAN address; the servers bind to it
# HA_DEPLOY_PUBLIC_HOST  public hostname the Cloudflare routes live under (summary hint only)
#
# Per server:
#   1. pull /srv/mcp/mcp-server-<name> (as deploy) so the installer matches main
#   2. run its installer as root: code from GitHub main into /opt/mcp-server-<name>/venv
#   3. env: bind $HA_DEPLOY_LAN_IP (cloudflared reaches the servers over the LAN) and copy the
#      Cloudflare Access settings from mcp-server-sofabaton when they're not set yet
#   4. doctor (read-only). Start + enable the service only if doctor passes and the server needs
#      no pairing; otherwise print the remaining hand steps
#   5. once running: enable its line in /etc/ha-deploy/projects.conf and record the baseline
# Safe to re-run (installers keep settings; edits only fill empty values).
set -u
usage() {
	echo "usage: HA_DEPLOY_LAN_IP=<lan ip> HA_DEPLOY_PUBLIC_HOST=<public host> sh $0 <server>..." >&2
	echo "  e.g. HA_DEPLOY_LAN_IP=192.0.2.10 HA_DEPLOY_PUBLIC_HOST=mcp.example.com sh $0 onkyo" >&2
	exit 2
}
[ -n "${HA_DEPLOY_LAN_IP:-}" ] || { echo "HA_DEPLOY_LAN_IP is not set" >&2; usage; }
[ -n "${HA_DEPLOY_PUBLIC_HOST:-}" ] || { echo "HA_DEPLOY_PUBLIC_HOST is not set" >&2; usage; }
LAN_IP=$HA_DEPLOY_LAN_IP
PUBLIC_HOST=$HA_DEPLOY_PUBLIC_HOST
REF_ENV=/etc/mcp-server-sofabaton/env
LOGINS=/root/mqtt-new-logins.txt
REG=/etc/ha-deploy/projects.conf
STARTED=""

say() { printf '\n==> %s\n' "$*"; }
note() { printf '    %s\n' "$*"; }
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
cd /

svc_user() {
	case $1 in
	onkyo) echo mcp-onkyo ;; shieldtv) echo mcp-shieldtv ;; misterfpga) echo mcp-mister ;;
	batocera) echo mcp-batocera ;; pixelcade) echo mcp-pixelcade ;; steam-backlog) echo mcp-steam-backlog ;;
	*) return 1 ;;
	esac
}

# setkv FILE KEY VALUE: set KEY only if it's missing, commented out, or still the example default
setkv() {
	f=$1 k=$2 v=$3
	if grep -q "^$k=" "$f"; then
		cur=$(sed -n "s/^$k=//p" "$f" | head -n1)
		case "$cur" in ""|127.0.0.1|change-me|*example*|*batocera.local*) ;; *) return 0 ;; esac
		sed -i "s|^$k=.*|$k=$v|" "$f"
	else
		printf '%s=%s\n' "$k" "$v" >> "$f"
	fi
	case $k in *PASSWORD*|*AUD*) note "set $k" ;; *) note "set $k=$v" ;; esac
}

copy_access() {  # copy the Cloudflare Access settings the running servers use
	f=$1
	[ -r "$REF_ENV" ] || { note "no $REF_ENV to copy Access settings from"; return 0; }
	for k in MCP_PUBLIC_HOSTS CF_ACCESS_TEAM_DOMAIN CF_ACCESS_AUD MCP_ALLOWED_EMAILS; do
		v=$(sed -n "s/^$k=//p" "$REF_ENV" | head -n1)
		[ -n "$v" ] && setkv "$f" "$k" "$v"
	done
}

doctor() {  # doctor NAME USER -> exit status of the server's own read-only check
	n=$1 u=$2
	su -s /bin/sh "$u" -c "cd /var/lib/mcp-server-$n && set -a && . /etc/mcp-server-$n/env && set +a && \
		export ONKYO_CONFIG_DIR=\${ONKYO_CONFIG_DIR:-/etc/mcp-server-onkyo} && \
		/opt/mcp-server-$n/venv/bin/mcp-server-$n doctor" > "/tmp/doctor-$n.txt" 2>&1
	rc=$?
	tail -n 12 "/tmp/doctor-$n.txt" | sed 's/^/    | /'
	return $rc
}

register() {  # enable the commented registry line and record the installed commit
	n=$1 id=mcp-$1
	if grep -q "^#$id " "$REG"; then sed -i "s|^#$id |$id |" "$REG"; note "enabled $id in $REG"; fi
	grep -q "^$id " "$REG" || { note "no '$id' line in $REG; add it by hand (see conf/projects.conf.example)"; return; }
	su -s /bin/sh deploy -c "cd / && ha-deploy baseline $id" | sed 's/^/    /'
	STARTED="$STARTED $id"
}

for n in "$@"; do
	u=$(svc_user "$n") || { echo "unknown server '$n'" >&2; continue; }
	src=/srv/mcp/mcp-server-$n
	env=/etc/mcp-server-$n/env
	say "mcp-server-$n"
	[ -d "$src/.git" ] || { note "no checkout at $src; clone it as deploy first (README: Add a project)"; continue; }
	su -s /bin/sh deploy -c "cd / && git -C $src pull -q --ff-only" && note "checkout $(su -s /bin/sh deploy -c "cd / && git -C $src rev-parse --short HEAD")"

	sh "$src/deploy/alpine/install.sh" > "/tmp/install-$n.txt" 2>&1 || {
		note "INSTALL FAILED; last lines of /tmp/install-$n.txt:"; tail -n 15 "/tmp/install-$n.txt" | sed 's/^/    | /'; continue; }
	note "installed from GitHub main (log: /tmp/install-$n.txt)"

	setkv "$env" MCP_HTTP_BIND "$LAN_IP"
	copy_access "$env"
	case $n in
	batocera) [ -n "${ARCADE_HOST:-}" ] && setkv "$env" BATOCERA_URL "http://$ARCADE_HOST:1234" ;;
	pixelcade) [ -n "${ARCADE_HOST:-}" ] && setkv "$env" PIXELCADE_URL "http://$ARCADE_HOST:8080" ;;
	misterfpga)
		host=$(sed -n 's#^SOFABATON_MQTT_URL=mqtts\{0,1\}://\([^@]*@\)\{0,1\}\([^:/]*\).*#\2#p' "$REF_ENV" 2>/dev/null | head -n1)
		pw=$(awk '$1=="mcp-misterfpga"{print $2}' "$LOGINS" 2>/dev/null)
		if [ -n "$host" ] && [ -n "$pw" ]; then
			setkv "$env" MISTERFPGA_MQTT_HOST "$host"
			setkv "$env" MISTERFPGA_MQTT_PORT 1883
			setkv "$env" MISTERFPGA_MQTT_USER mcp-misterfpga
			setkv "$env" MISTERFPGA_MQTT_PASSWORD "$pw"
		fi ;;
	esac

	case $n in
	shieldtv)
		note "NEXT (at the TV): pair, check, start, then re-run this script for shieldtv to register it:"
		note "  su -s /bin/sh $u -c 'set -a; . $env; /opt/mcp-server-shieldtv/venv/bin/mcp-server-shieldtv pair --host <shield ip>'"
		note "  rc-update add mcp-server-shieldtv default && rc-service mcp-server-shieldtv start" ;;
	esac
	if rc-service "mcp-server-$n" status >/dev/null 2>&1; then
		note "service already running; restarting on the new code"
		rc-service "mcp-server-$n" restart >/dev/null && register "$n"
		continue
	fi
	if doctor "$n" "$u" || { [ "${START_ANYWAY:-}" = 1 ] && note "doctor failed; starting anyway (START_ANYWAY=1)"; }; then
		rc-update add "mcp-server-$n" default >/dev/null 2>&1
		rc-service "mcp-server-$n" start >/dev/null 2>&1 && note "started and enabled at boot" && register "$n"
		[ "$n" = misterfpga ] && grep -q '^MISTERFPGA_MQTT_PASSWORD=.' "$env" && \
			rc-update add mcp-server-misterfpga-track default >/dev/null 2>&1 && \
			rc-service mcp-server-misterfpga-track start >/dev/null 2>&1 && note "play tracker started"
	else
		note "doctor did not pass (full output: /tmp/doctor-$n.txt); service NOT started."
		case $n in
		onkyo) note "Add receivers to /etc/mcp-server-onkyo/config.json (copy it from your PC, or see 'discover'):"
		       note "  su -s /bin/sh $u -c '/opt/mcp-server-onkyo/venv/bin/mcp-server-onkyo discover'" ;;
		misterfpga) note "As the service user: make its SSH key, add it to each MiSTer (password 1), then 'check':"
		       grep -E "mister_ed25519|check --host" "$src/deploy/alpine/install.sh" | sed -n 's/^echo "  \(.*\)"$/  \1/p' | sed "s/\$AS_SERVICE/su -s \/bin\/sh $u -c/; s/\$CMD/\/opt\/mcp-server-misterfpga\/venv\/bin\/mcp-server-misterfpga/; s/\$STATE/\/var\/lib\/mcp-server-misterfpga/g" | sed 's/^/    /' ;;
		batocera|pixelcade) grep -q '^[A-Z]*_URL=http://[0-9]' "$env" || \
			note "Set the cabinet address: ARCADE_HOST=<cabinet ip> sh $0 $n" ;;
		esac
		[ "$n" = pixelcade ] && grep -q 'x  pulse' "/tmp/doctor-$n.txt" && \
			[ "$(grep -c '^ *x ' "/tmp/doctor-$n.txt")" = 1 ] && \
			note "Only the Pulse LED strips failed. Power/connect them, turn LED strip support off in Pixelcade, or start without them: START_ANYWAY=1 sh $0 pixelcade"
		note "Then re-run: sh $0 $n"
	fi
done

if [ -n "$STARTED" ]; then
	say "Registering with ha-deploy:$STARTED"
	rc-service ha-deploy reload
fi
default_port() {
	case $1 in onkyo) echo 8711 ;; shieldtv) echo 8712 ;; misterfpga) echo 8716 ;;
	batocera) echo 8717 ;; pixelcade) echo 8718 ;; steam-backlog) echo 8486 ;; esac
}
say "Summary"
for n in "$@"; do
	p=$(sed -n 's/^MCP_HTTP_PORT=//p' /etc/mcp-server-$n/env 2>/dev/null)
	printf '    %-14s %s  port %s\n' "$n" "$(rc-service mcp-server-$n status 2>/dev/null | sed 's/.*: //' || echo '-')" \
		"${p:-$(default_port "$n") (default)}"
done
echo
echo "Cloudflare: each started server still needs a public route ($PUBLIC_HOST/<path> -> http://$LAN_IP:<port>)"
echo "and an Access application, like the running ones. Then add it as a connector in Claude."
