#!/usr/bin/env bash
# Launch discovery-saver: feeder + http server (LAN-accessible) + chrome kiosk.
# Same instance serves both the local kiosk and any phone/tablet on the network.
# Exits cleanly when chrome quits (so it can be hooked to an idle daemon).
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
PORT="${DISCOVERY_PORT:-8732}"
BIND="${DISCOVERY_BIND:-0.0.0.0}"
PAGE="${DISCOVERY_PAGE:-index.html}"   # index.html = v1 (Mother), hal.html = v2 (HAL)
URL="http://127.0.0.1:${PORT}/${PAGE}?v=$(date +%s)"   # cache-bust so each launch loads fresh
PROFILE_DIR="${HOME}/.cache/discovery-chrome-profile"

CHROME_LIMITS=(
  --js-flags=--max-old-space-size=512
  --renderer-process-limit=1
  --disable-gpu-process-crash-limit
)

FEEDER_PID=""; SERVER_PID=""; WATCHDOG_PID=""; COOLDOWN_PID=""; QUITWATCH_PID=""
cleanup() {
  trap - EXIT INT TERM
  pkill -KILL -f "user-data-dir=${PROFILE_DIR}" 2>/dev/null || true
  for pid in $FEEDER_PID $SERVER_PID $WATCHDOG_PID $COOLDOWN_PID $QUITWATCH_PID; do kill "$pid" 2>/dev/null || true; done
  rm -f /tmp/discovery-cooldown.state 2>/dev/null || true
  # belt-and-suspenders: match by pattern in case PIDs were reparented
  pkill -f "http.server ${PORT}" 2>/dev/null || true
  pkill -f "${HERE}/feeder.py" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

# preflight: clear any stale instance still holding our port / profile, so a
# crashed previous launch can't orphan a server that blocks this one's bind.
pkill -KILL -f "user-data-dir=${PROFILE_DIR}" 2>/dev/null || true
pkill -f "http.server ${PORT}" 2>/dev/null || true
pkill -f "${HERE}/feeder.py" 2>/dev/null || true
sleep 0.3

cd "$HERE"

# 1. metrics feeder (writes data.json) — full path so cleanup can match it
python3 "${HERE}/feeder.py" >/tmp/discovery-feeder.log 2>&1 &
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

# 3. keep the display awake & unlocked for the kiosk's lifetime.
#    Lock / idle / lid / suspend are disabled in dconf, but cinnamon-screensaver
#    can still be forced active (e.g. a lock-on-resume). cinnamon-screensaver-command
#    has no --inhibit in this build, so a watchdog deactivates it on a short loop.
HAVE_CSS=0
command -v cinnamon-screensaver-command >/dev/null 2>&1 && HAVE_CSS=1
if [[ -n "${DISPLAY:-}" ]]; then
  xset s off s noblank -dpms 2>/dev/null || true
  xset dpms force on 2>/dev/null || true
  [[ $HAVE_CSS == 1 ]] && cinnamon-screensaver-command -d 2>/dev/null || true
fi

# watchdog — every 20s, dismiss any active lock and re-assert no-blank.
#  `-d` (--deactivate) is a harmless no-op when the screensaver is already off.
(
  while sleep 20; do
    # During a cooldown OFF window (see cooldown.sh) the panel is intentionally
    # powered down to cool the TCON — don't fight it by re-asserting no-blank.
    [[ "$(cat /tmp/discovery-cooldown.state 2>/dev/null)" == cool ]] && continue
    [[ $HAVE_CSS == 1 ]] && cinnamon-screensaver-command -d >/dev/null 2>&1
    [[ -n "${DISPLAY:-}" ]] && xset s off -dpms >/dev/null 2>&1 || true
  done
) &
WATCHDOG_PID=$!

# escape-to-quit: hal.html pings GET /__quit__ when Escape is pressed. The stock
# static server can't route it (404s), but it logs the request line — so watch the
# log and kill chrome on the first hit. Chrome exiting fires the cleanup trap, which
# tears the whole kiosk down. (window.close() in the page is the primary path; this
# is the deterministic backstop in case chrome blocks it.)
( tail -Fn0 /tmp/discovery-server.log 2>/dev/null | grep -qm1 "__quit__" \
    && pkill -KILL -f "user-data-dir=${PROFILE_DIR}" 2>/dev/null ) &
QUITWATCH_PID=$!

# Optional: thermal panel-cooling for the overheating TCON (off by default).
#   DISCOVERY_COOLDOWN=1       → cycle mode (COOLDOWN_RUN_MIN / COOLDOWN_COOL_MIN)
#   DISCOVERY_COOLDOWN=glitch  → randomized short on/off (GLITCH_* ranges)
#   DISCOVERY_COOLDOWN=hybrid  → deep 10m/5m cycle + glitch + scene-advance inside ON
case "${DISCOVERY_COOLDOWN:-0}" in
  hybrid)
    echo "[discovery] thermal cooldown: hybrid mode (deep cycle + glitch + scene-advance)"
    "${HERE}/cooldown.sh" hybrid >/tmp/discovery-cooldown.log 2>&1 &
    COOLDOWN_PID=$! ;;
  glitch)
    echo "[discovery] thermal cooldown: glitch mode (randomized short on/off)"
    "${HERE}/cooldown.sh" glitch >/tmp/discovery-cooldown.log 2>&1 &
    COOLDOWN_PID=$! ;;
  1)
    echo "[discovery] thermal cooldown: cycle ${COOLDOWN_RUN_MIN:-10}m on / ${COOLDOWN_COOL_MIN:-2}m off"
    "${HERE}/cooldown.sh" >/tmp/discovery-cooldown.log 2>&1 &
    COOLDOWN_PID=$! ;;
esac

# 4. chrome kiosk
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
