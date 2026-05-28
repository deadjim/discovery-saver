#!/usr/bin/env bash
# Launch discovery-saver: feeder + http server (LAN-accessible) + chrome kiosk.
# Same instance serves both the local kiosk and any phone/tablet on the network.
# Exits cleanly when chrome quits (so it can be hooked to an idle daemon).
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
PORT="${DISCOVERY_PORT:-8732}"
BIND="${DISCOVERY_BIND:-0.0.0.0}"
URL="http://127.0.0.1:${PORT}/index.html"
PROFILE_DIR="${HOME}/.cache/discovery-chrome-profile"

CHROME_LIMITS=(
  --js-flags=--max-old-space-size=512
  --renderer-process-limit=1
  --disable-gpu-process-crash-limit
)

cleanup() {
  trap - EXIT INT TERM
  if [[ -n "${PROFILE_DIR:-}" ]]; then
    pkill -KILL -f "user-data-dir=${PROFILE_DIR}" 2>/dev/null || true
  fi
  kill -TERM 0 2>/dev/null || true
  sleep 0.3
  kill -KILL 0 2>/dev/null || true
}
trap cleanup EXIT INT TERM
set -m

cd "$HERE"

# 1. metrics feeder (writes data.json)
python3 feeder.py >/tmp/discovery-feeder.log 2>&1 &
FEEDER_PID=$!

# 2. tiny static server scoped to this dir
python3 -m http.server "$PORT" --bind "$BIND" >/tmp/discovery-server.log 2>&1 &
SERVER_PID=$!

# wait for port to bind
for _ in {1..40}; do
  if (echo >/dev/tcp/127.0.0.1/"$PORT") 2>/dev/null; then break; fi
  sleep 0.05
done

# announce reachable URLs (LAN, Tailscale, etc.) when bound to all interfaces
if [[ "$BIND" == "0.0.0.0" || "$BIND" == "::" ]]; then
  echo "[discovery] reachable from:"
  ip -4 -o addr show 2>/dev/null \
    | awk -v p="$PORT" '$2!="lo"{split($4,a,"/"); printf "  http://%s:%s/\n", a[1], p}'
fi

# 3. chrome kiosk
mkdir -p "$PROFILE_DIR"
pkill -KILL -f "user-data-dir=${PROFILE_DIR}" 2>/dev/null || true
sleep 0.3

google-chrome \
  --user-data-dir="$PROFILE_DIR" \
  --kiosk \
  --no-first-run \
  --no-default-browser-check \
  --disable-translate \
  --disable-features=TranslateUI,OutdatedBuildDetector,InfobarsForOutdatedBuildDetector \
  --disable-session-crashed-bubble \
  --disable-infobars \
  --noerrdialogs \
  --disable-component-update \
  --disable-background-networking \
  --disable-default-apps \
  --disable-sync \
  --no-pings \
  --no-service-autorun \
  --simulate-outdated-no-au="Tue, 31 Dec 2099 23:59:59 GMT" \
  --check-for-update-interval=315360000 \
  --autoplay-policy=no-user-gesture-required \
  "${CHROME_LIMITS[@]}" \
  --app="$URL" \
  >/tmp/discovery-chrome.log 2>&1
