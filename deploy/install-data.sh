#!/usr/bin/env bash
# Put a data package (made on the PC by deploy/pack-data.py) in place and start the app.
#   sudo bash install-data.sh /path/to/dhan-data.tgz
# Unpacks config.yaml and data/ into the app folder, locks the permissions down, starts the
# service and waits until it answers. Refuses to overwrite an existing database.
set -euo pipefail

[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
PKG=${1:?usage: sudo bash install-data.sh dhan-data.tgz}
APP=/kmkdata1/dhan/dhan-illusion-dashboard

[ -f "$PKG" ] || { echo "no such file: $PKG"; exit 1; }
[ -d "$APP/.git" ] || { echo "run setup-vm.sh first"; exit 1; }
if [ -f "$APP/data/trades.db" ]; then
    echo "$APP/data/trades.db already exists: not overwriting it."
    echo "Move it away first if you really want to replace it."
    exit 1
fi
LIST=$(tar -tzf "$PKG")
grep -qx 'config.yaml' <<< "$LIST" || { echo "the package has no config.yaml"; exit 1; }
OUTSIDE=$(grep -vE '^(config\.yaml|data/.*|data/?)$' <<< "$LIST" || true)
if [ -n "$OUTSIDE" ]; then
    echo "the package holds files outside config.yaml and data/: refusing"
    exit 1
fi

systemctl stop dhan-dashboard 2>/dev/null || true
tar -xzf "$PKG" -C "$APP" --no-same-owner
chown -R dhan:dhan "$APP/data" "$APP/config.yaml"
chmod 600 "$APP/config.yaml"
chmod 700 "$APP/data/settings" 2>/dev/null || true
find "$APP/data/settings" -type f -exec chmod 600 {} + 2>/dev/null || true

systemctl start dhan-dashboard
for _ in $(seq 1 30); do
    if curl -fsS -o /dev/null --max-time 5 http://127.0.0.1:8000/; then
        echo "dashboard is up: https://dhan-illusion-dashboard.duckdns.org/"
        exit 0
    fi
    sleep 3
done
echo "the dashboard did not answer within 90 s: journalctl -u dhan-dashboard -n 60"
exit 1
