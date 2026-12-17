#!/usr/bin/env bash
# Runs on a leased Debian-family machine (the pinned image is 24.04), as its login user, over ssh (lease.py prepare copies the plugin here and runs it).
# It installs what the Android emulator and the pinned tools need from the distribution, and puts the login in the kvm group.
# The group is seen only by a session that starts after this script: lease.py reconnects before it tests /dev/kvm.
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive

# Without the libx11 and xcb libraries the emulator fails on libX11-xcb; unzip and python3-venv serve provision.py.
PACKAGES=(
  libx11-xcb1 libxcb-cursor0 libxdamage1 libxcomposite1 libxcursor1 libxi6 libxtst6 libxkbfile1
  libxkbcommon0 libxkbcommon-x11-0 libnss3 libpulse0 libasound2t64 libgl1 libegl1 libdbus-1-3
  unzip python3-venv
)

sudo -n apt-get update -qq
sudo -n apt-get install -y -qq --no-install-recommends "${PACKAGES[@]}"

sudo -n groupadd -f kvm
sudo -n usermod -aG kvm "$(id -un)"
