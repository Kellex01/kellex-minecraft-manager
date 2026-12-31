#!/bin/bash
# Install the manager as a service on Debian 13, or update it. Run as root from
# the unpacked files:   bash deploy/install.sh   (JAVA=1 also adds Java servers)
# Worlds and settings live in /data, which an update does not touch.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run this as root" >&2; exit 1; }
src=$(cd "$(dirname "$0")/.." && pwd)
app=/opt/kellex

export DEBIAN_FRONTEND=noninteractive
apt-get update -q
packages="python3 python3-venv ca-certificates curl"
[ "${JAVA:-0}" = 1 ] && packages="$packages openjdk-25-jre-headless"
apt-get install -yq --no-install-recommends $packages

id kellex >/dev/null 2>&1 || useradd --system --home-dir /data --shell /usr/sbin/nologin kellex
install -d -o kellex -g kellex -m 750 /data

# Everything is made ready beside the running copy, so a failed download changes nothing.
rm -rf "$app.new"
mkdir -p "$app.new"
cp -r "$src"/*.py "$src"/*.html "$src/requirements.txt" "$src/LICENSE.txt" "$src/assets" "$app.new/"
python3 -m venv "$app.new/venv"
"$app.new/venv/bin/python" -m pip install -q -r "$app.new/requirements.txt"

install -m 755 "$src/deploy/update.sh" /usr/local/bin/kellex-update

cat > /etc/systemd/system/kellex.service <<'UNIT'
[Unit]
Description=Kellex Server Manager
After=network-online.target
Wants=network-online.target

[Service]
User=kellex
WorkingDirectory=/opt/kellex
Environment=HOME=/data PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 KSM_REQUIRE_SIGN_IN=1
ExecStart=/opt/kellex/venv/bin/python browser_gui.py --no-browser --resume
Restart=on-failure
# Only the manager is asked to stop. It then saves and stops each server itself.
KillMode=mixed
TimeoutStopSec=120
NoNewPrivileges=yes
ProtectSystem=full

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl stop kellex 2>/dev/null || true       # saves the worlds
rm -rf "$app.old"
[ -d "$app" ] && mv "$app" "$app.old"
mv "$app.new" "$app"
systemctl enable -q --now kellex

for _ in $(seq 60); do
  curl -fsS -o /dev/null http://127.0.0.1:8765/login 2>/dev/null && ready=1 && break
  sleep 1
done
[ "${ready:-}" ] || { journalctl -u kellex -n 30 --no-pager; echo "The manager did not start" >&2; exit 1; }
rm -rf "$app.old"

echo
echo "Ready: http://$(hostname -I | cut -d' ' -f1):8765"
code=$(find /data -name setup-code.txt -exec cat {} \;)
if [ "$code" ]; then echo "Setup code: $code"; fi
