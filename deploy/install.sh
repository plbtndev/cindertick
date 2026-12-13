#!/usr/bin/env bash
# Install or update the bot on a Linux host / LXC / VM. Run from the repo root:
#   bash deploy/install.sh                     # Tailscale sidecar (default)
#   bash deploy/install.sh host-tailscale      # Tailscale installed on the host
# Re-running it updates: it rebuilds the image and restarts the containers.
set -euo pipefail
cd "$(dirname "$0")/.."

MODE="${1:-sidecar}"
COMPOSE=(docker compose)
[ "$MODE" = "host-tailscale" ] && COMPOSE+=(-f docker-compose.host-tailscale.yml)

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
  echo "Now edit .env and fill in ALPACA_API_KEY, ALPACA_SECRET_KEY and TS_AUTHKEY:"
  echo "    nano .env"
  echo "then run this script again."
  exit 0
fi

# The container runs as uid 10001; it needs to own the data folder.
mkdir -p data
$SUDO chown -R 10001:10001 data

if git rev-parse --is-inside-work-tree >/dev/null 2>&1 && git remote get-url origin >/dev/null 2>&1; then
  echo "==> Pulling latest code"
  git pull --ff-only || echo "(git pull skipped — local changes or no network)"
fi

echo "==> Building and starting"
$SUDO "${COMPOSE[@]}" up -d --build
$SUDO "${COMPOSE[@]}" ps

if [ "$MODE" = "sidecar" ]; then
  echo
  echo "Waiting for Tailscale..."
  for _ in $(seq 1 20); do
    DNS="$($SUDO docker exec trading-bot-tailscale tailscale status --json 2>/dev/null | grep -o '"DNSName": *"[^"]*"' | head -1 | sed 's/.*"\([^"]*\)"$/\1/; s/\.$//')" || true
    [ -n "${DNS:-}" ] && break
    sleep 2
  done
  [ -n "${DNS:-}" ] && echo "Open: https://${DNS}" || echo "Check: docker logs trading-bot-tailscale"
else
  echo "Now run (once):  sudo tailscale serve --bg 8000"
fi
