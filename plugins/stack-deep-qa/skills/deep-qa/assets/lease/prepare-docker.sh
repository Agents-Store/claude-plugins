#!/usr/bin/env bash
# Runs on a leased Ubuntu 24.04 (noble) machine, as its login user, over ssh: `lease.py prepare --purpose docker-host` copies this one file here and runs it. Nothing else of the
# plugin is copied (remote.py is the only thing that does that).
#
# It makes the machine a Docker host and nothing more:
#   - Docker Engine and the Compose plugin from Docker's own apt repository, at the versions pinned below, after the repository's key has been checked against the pinned fingerprint;
#   - python3 (3.10 at least) and git;
#   - the login user in the docker group;
#   - ufw on, with ssh the only port that is open.
# The Docker daemon is left on its local socket. This script never gives it a network address, never writes its configuration file and never starts it by hand.
#
# Pins: the lines below and the `docker-engine` entry of tools.lock.json must say the same (tests/test_lease.py checks it). A pin changes in both places or in neither.
# Every command that needs root is `sudo -n`: a machine that asks for a password fails here, it does not wait.
# The group the login joins is seen only by a session that starts later: lease.py opens a new ssh session and runs `docker version` there.
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive

ETC=/etc
KEYRING_DIR="$ETC/apt/keyrings"
KEYRING="$KEYRING_DIR/docker.gpg"
SOURCES_FILE="$ETC/apt/sources.list.d/docker.sources"

ENGINE_VERSION='5:29.10.2-1~ubuntu.24.04~noble'
CONTAINERD_VERSION='2.4.3-1~ubuntu.24.04~noble'
BUILDX_VERSION='0.39.1-1~ubuntu.24.04~noble'
COMPOSE_VERSION='5.8.1-1~ubuntu.24.04~noble'
KEY_FINGERPRINT='9DC858229FC7DD38854AE2D88D81803C0EBFCD88'
REPOSITORY='https://download.docker.com/linux/ubuntu'
KEY_URL='https://download.docker.com/linux/ubuntu/gpg'
SUITE='noble'
COMPONENT='stable'

fail() {
  printf 'prepare-docker: %s\n' "$*" >&2
  exit 1
}

# ---- the machine is the one this script was written for (the path is a variable so that a test can point it at a fixture)
os_release="${DEEP_QA_OS_RELEASE:-$ETC/os-release}"
# shellcheck source=/dev/null
os_id="$(. "$os_release" && printf '%s' "${ID:-}")"
# shellcheck source=/dev/null
os_codename="$(. "$os_release" && printf '%s' "${VERSION_CODENAME:-}")"
[ "$os_id" = ubuntu ] && [ "$os_codename" = "$SUITE" ] || fail "this script is for Ubuntu 24.04 ($SUITE); this machine is ${os_id:-unknown} ${os_codename:-unknown}"

# ---- what the script itself needs, from the distribution
sudo -n apt-get update -qq
sudo -n apt-get install -y -qq --no-install-recommends ca-certificates curl gnupg git python3 ufw
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || fail "python3 is older than 3.10"

# ---- the repository key: exactly one primary key, with exactly the pinned fingerprint, before anything trusts it
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
export GNUPGHOME="$work/gnupg"
mkdir -m 700 "$GNUPGHOME"
curl -fsSL --proto '=https' --tlsv1.2 --max-time 60 "$KEY_URL" -o "$work/docker.asc"
key_lines="$(gpg --batch --show-keys --with-colons "$work/docker.asc")"
primary_keys="$(printf '%s\n' "$key_lines" | grep -c '^pub:' || true)"
[ "$primary_keys" -eq 1 ] || fail "the repository key file holds $primary_keys primary keys, not one"
found_fingerprint="$(printf '%s\n' "$key_lines" | awk -F: '/^fpr:/ { print $10; exit }')"
[ "$found_fingerprint" = "$KEY_FINGERPRINT" ] || fail "the repository key has the fingerprint ${found_fingerprint:-none}, not the pinned one"
gpg --batch --dearmor --output "$work/docker.gpg" "$work/docker.asc"
sudo -n install -d -m 0755 "$KEYRING_DIR"
sudo -n install -m 0644 "$work/docker.gpg" "$KEYRING"

# ---- the repository, signed by that key and no other
sudo -n tee "$SOURCES_FILE" >/dev/null <<EOF
Types: deb
URIs: $REPOSITORY
Suites: $SUITE
Components: $COMPONENT
Architectures: $(dpkg --print-architecture)
Signed-By: $KEYRING
EOF
sudo -n apt-get update -qq

# ---- the pinned versions, held so that an upgrade of the machine cannot move them
sudo -n apt-get install -y -qq --no-install-recommends \
  "docker-ce=$ENGINE_VERSION" "docker-ce-cli=$ENGINE_VERSION" "containerd.io=$CONTAINERD_VERSION" \
  "docker-buildx-plugin=$BUILDX_VERSION" "docker-compose-plugin=$COMPOSE_VERSION"
sudo -n apt-mark hold docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin >/dev/null

# ---- the login may use the engine; the group is seen from the next session on (the package starts the daemon itself)
sudo -n groupadd -f docker
sudo -n usermod -aG docker "$(id -un)"

# ---- the firewall: everything in is refused, ssh is allowed before the firewall is switched on
# (a port that Docker publishes is not filtered by ufw: the plugin publishes only on the machine's loopback, and the check below looks at what listens)
sudo -n ufw --force reset >/dev/null
sudo -n ufw default deny incoming
sudo -n ufw default allow outgoing
sudo -n ufw allow 22/tcp
sudo -n ufw --force enable
firewall="$(sudo -n ufw status verbose)"
printf '%s\n' "$firewall" | grep -q '^Status: active' || fail "the firewall is not active"
open_rules="$(printf '%s\n' "$firewall" | grep 'ALLOW' | grep -v '^22/tcp' || true)"
[ -z "$open_rules" ] || fail "the firewall allows more than ssh"

# ---- the engine answers, and what it says is what is pinned
for _ in $(seq 1 30); do
  sudo -n docker info >/dev/null 2>&1 && break
  sleep 2
done
sudo -n docker info >/dev/null || fail "the Docker daemon does not answer"
want_engine="${ENGINE_VERSION#*:}"
want_engine="${want_engine%%-*}"
want_compose="${COMPOSE_VERSION%%-*}"
for package in docker-ce docker-ce-cli; do
  have="$(dpkg-query -W -f='${Version}' "$package")"
  [ "$have" = "$ENGINE_VERSION" ] || fail "$package is $have, pinned $ENGINE_VERSION"
done
have="$(dpkg-query -W -f='${Version}' docker-compose-plugin)"
[ "$have" = "$COMPOSE_VERSION" ] || fail "docker-compose-plugin is $have, pinned $COMPOSE_VERSION"
server="$(sudo -n docker version --format '{{.Server.Version}}')"
client="$(sudo -n docker version --format '{{.Client.Version}}')"
compose="$(sudo -n docker compose version --short)"
compose="${compose#v}"
[ "$server" = "$want_engine" ] || fail "the Docker server is ${server:-unknown}, pinned $want_engine"
[ "$client" = "$want_engine" ] || fail "the Docker client is ${client:-unknown}, pinned $want_engine"
[ "$compose" = "$want_compose" ] || fail "Docker Compose is ${compose:-unknown}, pinned $want_compose"

# ---- no Docker process listens on a network address (the engine answers on its local socket only)
if sudo -n ss -ltnp | grep -q '"docker'; then       # a listener whose process is named docker-anything
  fail "the Docker daemon listens on a network port"
fi

printf 'docker engine %s, compose %s, %s, ssh the only open port; docker is ready\n' "$server" "$compose" "$(python3 -V)"
