#!/bin/bash
# Make a new Debian 13 container that runs the manager. On the Proxmox host, from
# the unpacked files:   bash deploy/proxmox.sh
# To change something, put it in front, like:   MEMORY=4096 JAVA=1 bash deploy/proxmox.sh
set -euo pipefail
command -v pct >/dev/null || { echo "Run this on the Proxmox host" >&2; exit 1; }
src=$(cd "$(dirname "$0")/.." && pwd)

CTID=${CTID:-$(pvesh get /cluster/nextid)}
STORAGE=${STORAGE:-$(pvesm status --content rootdir | awk 'NR > 1 && $3 == "active" && !s {s = $1} END {print s}')}
TEMPLATES=${TEMPLATES:-$(pvesm status --content vztmpl | awk 'NR > 1 && $3 == "active" && !s {s = $1} END {print s}')}
[ "$STORAGE" ] && [ "$TEMPLATES" ] || { echo "Found no storage. Set STORAGE and TEMPLATES" >&2; exit 1; }

pveam update >/dev/null
template=$(pveam available --section system | awk '$2 ~ /^debian-13-standard/ {t = $2} END {print t}')
[ "$template" ] || { echo "Proxmox offers no Debian 13 template" >&2; exit 1; }
pveam list "$TEMPLATES" | grep "$template" >/dev/null || pveam download "$TEMPLATES" "$template"

echo "Making container $CTID on $STORAGE"
pct create "$CTID" "$TEMPLATES:vztmpl/$template" \
  --hostname "${NAME:-minecraft}" --unprivileged 1 --features nesting=1 \
  --cores "${CORES:-2}" --memory "${MEMORY:-2048}" --swap 512 --rootfs "$STORAGE:${DISK:-16}" \
  --net0 "name=eth0,bridge=${BRIDGE:-vmbr0},ip=dhcp" --onboot 1 --startup down=150
pct start "$CTID"
for _ in $(seq 60); do
  pct exec "$CTID" -- getent hosts deb.debian.org >/dev/null 2>&1 && online=1 && break
  sleep 1
done
[ "${online:-}" ] || { echo "Container $CTID has no internet. Check BRIDGE" >&2; exit 1; }

pct exec "$CTID" -- mkdir -p /root/kellex
tar -C "$src" --exclude=.git --exclude=__pycache__ -cf - . | pct exec "$CTID" -- tar -xf - -C /root/kellex
pct exec "$CTID" -- env JAVA="${JAVA:-0}" bash /root/kellex/deploy/install.sh
