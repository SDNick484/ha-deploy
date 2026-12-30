"""ha-deploy: MQTT-driven deploy control plane for the self-hosted apps on one host."""

VERSION = "0.7.4"

# Fixed filesystem layout. Nothing here is configurable on purpose: the root
# helper trusts these paths, so they must not come from a writable file.
PREFIX = "/opt/ha-deploy"
ETC = "/etc/ha-deploy"
REGISTRY = f"{ETC}/projects.conf"
ENV_FILE = f"{ETC}/ha-deploy.env"
STATE_DIR = "/var/lib/ha-deploy"          # deploy-owned: state, artifacts, locks
LOG_DIR = "/var/log/ha-deploy"            # deploy-owned: per-job logs
ROOT_TMP = "/var/lib/ha-deploy-root"      # root-owned 0700: promote staging
BACKUP_DIR = "/var/backups/ha-deploy"     # root-owned: pre-deploy DB snapshots
COMPOSE_DIR = "/var/lib/ha-deploy-compose" # root-owned 0700: what compose-upgrade did, and the way back
DOAS_RULES = "/etc/doas.d/ha-deploy.conf"
RC_SERVICE = "/sbin/rc-service"
DOCKER = "/usr/bin/docker"                # run by the root helper only (see hadeploy/rootcompose.py)
ROOT_HELPER = f"{PREFIX}/bin/ha-deploy-root"
# Written by install.sh, as root: the commit this install came from (see hadeploy/selfupdate.py).
COMMIT_FILE = f"{PREFIX}/COMMIT"
DEPLOY_USER = "deploy"

# Release mode (see hadeploy/rootrel.py).
BUILD_USER = "deploy-build"               # what a project's build runs, in either mode, runs as deploy-build-<id>
BUILD_DIR = "/var/lib/ha-deploy-build"    # root-owned 0711: per-job scratch owned by its build user
FETCH_USER = "deploy-fetch"               # runs root's own git fetches, nothing else
FETCH_DIR = "/var/lib/ha-deploy-fetch"    # root-owned 0711: <id>.git, owned by deploy-fetch
STATUS_DIR = "/var/lib/ha-deploy-status"  # deploy-owned 0755: public per-app state files (0644)
SU_EXEC = "/sbin/su-exec"
APK = "/sbin/apk"

ACTIONS = ("status", "pull", "build", "restart", "deploy", "rollback")
COMPOSE_ACTIONS = ("status", "upgrade", "rollback")      # of a compose project; over MQTT only upgrade
