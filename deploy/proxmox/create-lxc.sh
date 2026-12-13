#!/usr/bin/env bash
# Create a Debian LXC ready to run the trading bot with Docker.
# Run on the Proxmox VE host as root:
#   bash create-lxc.sh
# Override defaults with env vars, e.g.:
#   CTID=210 STORAGE=local-zfs MEMORY=2048 bash create-lxc.sh
# Safe to re-run: it finds the container it made before and finishes setting that one up.
# To create a second, separate container:
#   NEW=1 bash create-lxc.sh
set -euo pipefail

MARKER="cindertick-lxc"                    # written to the CT's notes so we recognise it
NEW="${NEW:-0}"
CTID="${CTID:-}"
CT_HOSTNAME="${CT_HOSTNAME:-cindertick}"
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

# (">/dev/null", not "grep -q": -q exits early, which pipefail reports as a failure.)
is_ours() { pct config "$1" 2>/dev/null | grep "^description:.*${MARKER}" >/dev/null; }

CREATE=1
if [ -n "$CTID" ]; then
  if pct status "$CTID" >/dev/null 2>&1; then
    is_ours "$CTID" || { echo "CT $CTID exists and was not made by this script. Pick another CTID."; exit 1; }
    [ "$NEW" = "1" ] && { echo "CT $CTID already exists. Drop NEW=1 to resume it, or pick another CTID."; exit 1; }
    CREATE=0
  fi
elif [ "$NEW" != "1" ]; then
  FOUND=()
  for id in $(pct list | awk 'NR > 1 {print $1}'); do
    if is_ours "$id"; then FOUND+=("$id"); fi
  done
  if [ "${#FOUND[@]}" -gt 1 ]; then
    echo "Several Cindertick containers exist: ${FOUND[*]}. Choose one with CTID=<id>."
    exit 1
  elif [ "${#FOUND[@]}" -eq 1 ]; then
    CTID="${FOUND[0]}"
    CREATE=0
  fi
fi

if [ "$CREATE" = "1" ]; then
  [ -n "$CTID" ] || CTID="$(pvesh get /cluster/nextid)"

  echo "==> Finding latest Debian standard template"
  pveam update >/dev/null
  TEMPLATE="$(pveam available --section system | awk '{print $2}' | grep -E '^debian-[0-9]+-standard' | sort -V | tail -1)"
  [ -n "$TEMPLATE" ] || { echo "No Debian template found"; exit 1; }
  if ! pveam list "$TEMPLATE_STORAGE" | grep "$TEMPLATE" >/dev/null; then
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
    --description "$MARKER" \
    --cores "$CORES" --memory "$MEMORY" --swap "$SWAP" \
    --rootfs "${STORAGE}:${DISK}" \
    --net0 "$NET" \
    --unprivileged 1 \
    --features nesting=1,keyctl=1 \
    --onboot 1 \
    --ostype debian \
    "${EXTRA[@]}"
else
  echo "==> Resuming CT $CTID, made by an earlier run (NEW=1 creates a separate one)"
fi

pct status "$CTID" | grep running >/dev/null || pct start "$CTID"

echo "==> Waiting for network"
ONLINE=0
for _ in $(seq 1 30); do
  if pct exec "$CTID" -- bash -c "getent hosts deb.debian.org >/dev/null"; then ONLINE=1; break; fi
  sleep 2
done
[ "$ONLINE" = "1" ] || { echo "CT $CTID has no network. Fix its network settings, then run this again."; exit 1; }

echo "==> Installing Docker + git inside the container"
pct exec "$CTID" -- bash -c "
  set -e
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq ca-certificates curl git >/dev/null
  command -v docker >/dev/null || curl -fsSL https://get.docker.com | sh >/dev/null
  systemctl enable --now docker
  docker --version
"

cat <<MSG

Done. CT $CTID is running with Docker installed.

Next:
  pct enter $CTID
  git clone <your-repo-url> /opt/cindertick     # or copy the folder in (see README)
  cd /opt/cindertick
  bash deploy/install.sh
MSG
