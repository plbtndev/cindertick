#!/usr/bin/env bash
# Create a Debian LXC ready to run the trading bot with Docker.
# Run on the Proxmox VE host as root:
#   bash create-lxc.sh
# Override defaults with env vars, e.g.:
#   CTID=210 STORAGE=local-zfs MEMORY=2048 bash create-lxc.sh
set -euo pipefail

CTID="${CTID:-$(pvesh get /cluster/nextid)}"
CT_HOSTNAME="${CT_HOSTNAME:-trading-bot}"
STORAGE="${STORAGE:-local-lvm}"            # rootfs storage
TEMPLATE_STORAGE="${TEMPLATE_STORAGE:-local}"
BRIDGE="${BRIDGE:-vmbr0}"
CORES="${CORES:-2}"
MEMORY="${MEMORY:-1024}"                   # MiB
SWAP="${SWAP:-512}"
DISK="${DISK:-8}"                          # GiB
IP="${IP:-dhcp}"                           # or e.g. 192.168.1.50/24 (then set GATEWAY)
GATEWAY="${GATEWAY:-}"
SSH_KEY_FILE="${SSH_KEY_FILE:-}"           # optional: path to a public key on this host

command -v pct >/dev/null || { echo "Run this on a Proxmox VE host."; exit 1; }

echo "==> Finding latest Debian standard template"
pveam update >/dev/null
TEMPLATE="$(pveam available --section system | awk '{print $2}' | grep -E '^debian-[0-9]+-standard' | sort -V | tail -1)"
[ -n "$TEMPLATE" ] || { echo "No Debian template found"; exit 1; }
if ! pveam list "$TEMPLATE_STORAGE" | grep -q "$TEMPLATE"; then
  pveam download "$TEMPLATE_STORAGE" "$TEMPLATE"
fi

NET="name=eth0,bridge=${BRIDGE},ip=${IP}"
[ -n "$GATEWAY" ] && NET="${NET},gw=${GATEWAY}"
EXTRA=()
[ -n "$SSH_KEY_FILE" ] && EXTRA+=(--ssh-public-keys "$SSH_KEY_FILE")

echo "==> Creating CT $CTID ($CT_HOSTNAME) from $TEMPLATE"
# nesting + keyctl are what Docker needs inside an unprivileged LXC.
pct create "$CTID" "${TEMPLATE_STORAGE}:vztmpl/${TEMPLATE}" \
  --hostname "$CT_HOSTNAME" \
  --cores "$CORES" --memory "$MEMORY" --swap "$SWAP" \
  --rootfs "${STORAGE}:${DISK}" \
  --net0 "$NET" \
  --unprivileged 1 \
  --features nesting=1,keyctl=1 \
  --onboot 1 \
  --ostype debian \
  "${EXTRA[@]}"

pct start "$CTID"

echo "==> Waiting for network"
for _ in $(seq 1 30); do
  pct exec "$CTID" -- bash -c "getent hosts deb.debian.org >/dev/null" && break
  sleep 2
done

echo "==> Installing Docker + git inside the container"
pct exec "$CTID" -- bash -c "
  set -e
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq ca-certificates curl git >/dev/null
  curl -fsSL https://get.docker.com | sh >/dev/null
  systemctl enable --now docker
  docker --version
"

cat <<MSG

Done. CT $CTID ($CT_HOSTNAME) is running with Docker installed.

Next:
  pct enter $CTID
  git clone <your-repo-url> /opt/alpaca-trading-bot     # or copy the folder in (see README)
  cd /opt/alpaca-trading-bot
  bash deploy/install.sh
MSG
