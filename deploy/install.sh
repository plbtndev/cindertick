#!/usr/bin/env bash
# Install or update the bot on a Linux host / LXC / VM. Run from the repo root:
#   bash deploy/install.sh                     # Tailscale sidecar (default)
#   bash deploy/install.sh host-tailscale      # Tailscale installed on the host
#   bash deploy/install.sh sidecar             # switch back to the sidecar
# Re-running it updates: it rebuilds the image and restarts the containers. Without an
# argument it keeps the mode you used last time (remembered in .deploy-mode).
set -euo pipefail
cd "$(dirname "$0")/.."

# deploy/updater/cindertick-update locks the same folder, so the two never run at the same time.
exec 9<"$PWD"
flock -n 9 || { echo "Waiting for the running update to finish..."; flock 9; }

# An interrupted cindertick-update leaves this file. Changing the code or the container now
# would mix up the version it goes back to.
PENDING=/var/lib/cindertick-update/pending
if [ -f "$PENDING" ]; then
  echo "An automatic update was interrupted. As root, run cindertick-update to settle it, then run this again."
  echo "If that keeps failing, delete $PENDING to give up on going back."
  exit 1
fi

MODE="${1:-$(cat .deploy-mode 2>/dev/null || echo sidecar)}"
COMPOSE=(docker compose)
case "$MODE" in
  sidecar) ;;
  host-tailscale) COMPOSE+=(-f docker-compose.host-tailscale.yml) ;;
  *) echo "Unknown mode '$MODE'. Use: sidecar or host-tailscale"; exit 1 ;;
esac

SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"

if ! command -v docker >/dev/null; then
  echo "==> Installing Docker"
  curl -fsSL https://get.docker.com | $SUDO sh
fi

if [ ! -f .env ]; then
  cp .env.example .env
  chmod 600 .env
  # random UI password + cookie secret so it is never left blank
  PW="$(head -c 18 /dev/urandom | base64 | tr -d '/+=' | head -c 20)"
  SK="$(head -c 48 /dev/urandom | base64 | tr -d '\n')"
  sed -i "s|^APP_PASSWORD=.*|APP_PASSWORD=${PW}|; s|^SECRET_KEY=.*|SECRET_KEY=${SK}|" .env
  echo
  echo "Created .env — generated UI password: ${PW}"
  if [ "$MODE" = "sidecar" ]; then
    echo "Now edit .env and fill in ALPACA_API_KEY, ALPACA_SECRET_KEY and TS_AUTHKEY:"
  else
    echo "Now edit .env and fill in ALPACA_API_KEY and ALPACA_SECRET_KEY:"
  fi
  echo "    nano .env"
  echo "then run this script again."
  echo "$MODE" > .deploy-mode
  exit 0
fi

# The bot runs as uid 10001; it needs to own the data folder.
mkdir -p data
$SUDO chown -R 10001:10001 data

if [ "$MODE" = "sidecar" ]; then
  # A joined device keeps its login profile here, so the auth key matters only before that.
  # (The file itself exists as soon as Tailscale has started once, joined or not.)
  if ! $SUDO grep -q '"profile-' tailscale-state/tailscaled.state 2>/dev/null && ! grep -Eq '^TS_AUTHKEY=[^[:space:]]' .env; then
    echo "Set TS_AUTHKEY in .env: this device has not joined your tailnet yet."
    exit 1
  fi
  mkdir -p tailscale-state
  $SUDO chown -R 1000:1000 tailscale-state
  $SUDO chmod 700 tailscale-state
fi

if git rev-parse --is-inside-work-tree >/dev/null 2>&1 && git remote get-url origin >/dev/null 2>&1; then
  if git symbolic-ref -q HEAD >/dev/null; then
    echo "==> Pulling latest code"
    git pull --ff-only || echo "(git pull skipped — local changes or no network)"
  else
    # cindertick-update checks out a release, not a branch, so there is nothing to pull.
    echo "==> Staying on $(git describe --tags --always). For a newer release: cindertick-update --now"
  fi
fi

echo "==> Building and starting"
$SUDO "${COMPOSE[@]}" up -d --build --remove-orphans
# Only now: cindertick-update reads this too, and must not pick up a switch that failed.
echo "$MODE" > .deploy-mode
$SUDO "${COMPOSE[@]}" ps

if [ "$MODE" = "sidecar" ]; then
  echo
  echo "Waiting for Tailscale..."
  for _ in $(seq 1 20); do
    DNS="$($SUDO docker exec cindertick-tailscale tailscale --socket=/tmp/tailscaled.sock status --json 2>/dev/null | grep -o '"DNSName": *"[^"]*"' | head -1 | sed 's/.*"\([^"]*\)"$/\1/; s/\.$//')" || true
    [ -n "${DNS:-}" ] && break
    sleep 2
  done
  [ -n "${DNS:-}" ] && echo "Open: https://${DNS}" || echo "Check: docker logs cindertick-tailscale"
else
  echo "Now run (once):  sudo tailscale serve --bg 8000"
fi
