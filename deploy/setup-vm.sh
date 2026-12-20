#!/usr/bin/env bash
# One-time setup of the Oracle VM (Ubuntu 24.04). Safe to run again: every step checks first.
#   sudo bash setup-vm.sh            (run from the folder holding the deploy/ files)
#
# 1. 2 GB swap (the Micro node has 1 GB RAM)
# 2. packages: git, python3-venv, sqlite3, curl
# 3. the old app: service stopped and disabled, folder MOVED aside (not deleted) to /kmkdata1/dhan/old-app-<time>
# 4. users: "dhan" runs the app (no login), "deploy" is the GitHub Actions login (key-only, one command)
# 5. fresh clone of the dev branch + virtualenv + requirements
# 6. systemd service + the 15:40 IST parked-deploy timer, deploy scripts, sudo rule for "deploy",
#    and the outgoing-IP guard (dhan-src-route; inactive until SRC_IP is set in /etc/default/dhan-src-route)
# 7. if github_deploy.pub sits next to this script: GitHub's key, locked to dhan-deploy-gate
#
# The service is enabled but NOT started: copy the data and config.yaml first (deploy/install-data.sh).
set -euo pipefail

[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd)
BASE=/kmkdata1/dhan
APP=$BASE/dhan-illusion-dashboard
REPO=https://github.com/kmkkmk24/dhan-illusion-dashboard.git
STAMP=$(date +%Y%m%d-%H%M%S)
say() { printf '\n== %s\n' "$*"; }

mountpoint -q /kmkdata1 || { echo "/kmkdata1 is not mounted"; exit 1; }
for f in dhan-dashboard.service dhan-deploy dhan-deploy-gate dhan-deploy-pending.service dhan-deploy-pending.timer \
         dhan-src-route dhan-src-route.service dhan-src-route.timer; do
    [ -f "$HERE/$f" ] || { echo "missing $HERE/$f"; exit 1; }
done

say "swap"
if [ -n "$(swapon --show --noheadings)" ]; then
    echo "swap already on"
else
    fallocate -l 2G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile >/dev/null
    swapon /swapfile
    grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
    echo 'vm.swappiness=10' > /etc/sysctl.d/90-dhan-swap.conf
    sysctl -q -p /etc/sysctl.d/90-dhan-swap.conf
    echo "2 GB swap added"
fi

say "packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq git python3-venv python3-pip sqlite3 curl >/dev/null
echo "ok"

say "old app"
if [ -d "$APP" ] && [ ! -f "$APP/.dhan-fresh-install" ]; then
    systemctl stop dhan-dashboard 2>/dev/null || true
    systemctl disable dhan-dashboard 2>/dev/null || true
    mv "$APP" "$BASE/old-app-$STAMP"
    echo "old app stopped; folder moved to $BASE/old-app-$STAMP (delete it once you are happy)"
else
    echo "nothing to move"
fi

say "users"
id dhan >/dev/null 2>&1 || useradd --system --create-home --home-dir /home/dhan --shell /usr/sbin/nologin dhan
if ! id deploy >/dev/null 2>&1; then
    useradd --create-home --shell /bin/bash deploy
    passwd -l deploy >/dev/null
fi
echo "dhan (runs the app), deploy (GitHub Actions, key only)"

say "code"
if [ ! -d "$APP/.git" ]; then
    install -d -o dhan -g dhan "$APP"
    sudo -u dhan -H git clone --quiet --branch dev "$REPO" "$APP"
    touch "$APP/.dhan-fresh-install"
    chown dhan:dhan "$APP/.dhan-fresh-install"
fi
echo "at $(sudo -u dhan -H git -C "$APP" log -1 --format='%h %s')"

say "python environment (a few minutes on the Micro node)"
[ -x "$APP/venv/bin/python" ] || sudo -u dhan -H python3 -m venv "$APP/venv"
sudo -u dhan -H "$APP/venv/bin/pip" install --quiet --disable-pip-version-check --upgrade pip
sudo -u dhan -H "$APP/venv/bin/pip" install --quiet --disable-pip-version-check -r "$APP/requirements.txt"
echo "ok"

say "service, timer, deploy scripts"
install -d -m 750 "$BASE/deploy" "$BASE/deploy/backups"
install -m 644 "$HERE/dhan-dashboard.service" /etc/systemd/system/dhan-dashboard.service
install -m 644 "$HERE/dhan-deploy-pending.service" /etc/systemd/system/dhan-deploy-pending.service
install -m 644 "$HERE/dhan-deploy-pending.timer" /etc/systemd/system/dhan-deploy-pending.timer
install -m 755 "$HERE/dhan-deploy" /usr/local/bin/dhan-deploy
install -m 755 "$HERE/dhan-deploy-gate" /usr/local/bin/dhan-deploy-gate
install -m 755 "$HERE/dhan-src-route" /usr/local/sbin/dhan-src-route
install -m 644 "$HERE/dhan-src-route.service" /etc/systemd/system/dhan-src-route.service
install -m 644 "$HERE/dhan-src-route.timer" /etc/systemd/system/dhan-src-route.timer
# SRC_IP stays empty (the guard does nothing) until set: see DEPLOYMENT_DOC.md, "Outgoing IP"
[ -f /etc/default/dhan-src-route ] || printf 'SRC_IP=\n' > /etc/default/dhan-src-route
echo 'deploy ALL=(root) NOPASSWD: /usr/local/bin/dhan-deploy' > /etc/sudoers.d/dhan-deploy
chmod 440 /etc/sudoers.d/dhan-deploy
visudo -cf /etc/sudoers.d/dhan-deploy >/dev/null
systemctl daemon-reload
systemctl enable dhan-dashboard >/dev/null 2>&1
systemctl enable --now dhan-deploy-pending.timer >/dev/null 2>&1
systemctl enable --now dhan-src-route.timer >/dev/null 2>&1
echo "ok"

say "GitHub deploy key"
if [ -f "$HERE/github_deploy.pub" ]; then
    install -d -m 700 -o deploy -g deploy /home/deploy/.ssh
    printf 'command="/usr/local/bin/dhan-deploy-gate",restrict %s\n' "$(tr -d '\r\n' < "$HERE/github_deploy.pub")" \
        > /home/deploy/.ssh/authorized_keys
    chown deploy:deploy /home/deploy/.ssh/authorized_keys
    chmod 600 /home/deploy/.ssh/authorized_keys
    echo "installed (it can only run: deploy <sha> [force] | status)"
else
    echo "no github_deploy.pub next to this script: skipped (run again once you have it)"
fi

say "done"
echo "Next: copy your data and config with deploy/install-data.sh, then the service starts."
