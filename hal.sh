#!/usr/bin/env bash
# hal.sh — start/stop the HAL discovery-saver (WM-less mode).
# Usage: hal.sh {start|stop|restart|status}
#
# Pieces it manages:
#   feeder.py            — writes data.json from /proc + Anthropic quota
#   python http.server   — serves *.html + data.json on :$PORT
#   google-chrome --app  — kiosk window pointed at hal.html
#
# For a full Cinnamon-session kiosk with screensaver watchdog, use launch.sh.
set -u

# Resolve symlinks ($0 may be ~/.local/bin/hal.sh) so feeder.py + the http.server
# cwd always point at the repo, not at wherever the symlink lives.
HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
PORT="${DISCOVERY_PORT:-8732}"
BIND="${DISCOVERY_BIND:-0.0.0.0}"
URL="http://127.0.0.1:${PORT}/hal.html?v=$(date +%s)"
PROFILE_DIR="${HOME}/.cache/discovery-chrome-profile"

is_server_up() { (echo >/dev/tcp/127.0.0.1/"$PORT") 2>/dev/null; }
is_feeder_up() { pgrep -f "python3 .*feeder\.py"         >/dev/null; }
is_chrome_up() { pgrep -f "user-data-dir=${PROFILE_DIR}" >/dev/null; }

start_server() {
  if is_feeder_up && is_server_up; then
    echo "[hal] server already up on :${PORT}"
    return
  fi
  echo "[hal] starting feeder + http on ${BIND}:${PORT}"
  if ! is_feeder_up; then
    nohup python3 "${HERE}/feeder.py" >/tmp/discovery-feeder.log 2>&1 &
    disown
  fi
  if ! is_server_up; then
    ( cd "$HERE" && exec nohup python3 -m http.server "$PORT" --bind "$BIND" \
        >/tmp/discovery-server.log 2>&1 ) &
    disown
  fi
  for _ in {1..40}; do
    is_server_up && return
    sleep 0.1
  done
  echo "[hal] WARNING: server didn't bind to :${PORT}"
}

start_chrome() {
  if is_chrome_up; then
    echo "[hal] chrome already up"
    return
  fi
  export DISPLAY="${DISPLAY:-:0}"
  # Preflight: chrome silently dies with "Missing X server or $DISPLAY" if there's
  # no X server. Fail loudly instead of pretending we launched something.
  if ! xset -q >/dev/null 2>&1; then
    echo "[hal] ERROR: no X server reachable on DISPLAY=${DISPLAY}."
    echo "[hal]        Nothing can paint to the local screen. Start a graphical"
    echo "[hal]        session first (lightdm may be masked from display debugging:"
    echo "[hal]        'sudo systemctl unmask --now lightdm', or run an X session)."
    return 1
  fi
  # Reset fractional scaling — Cinnamon enlarges the framebuffer otherwise,
  # and without a WM chrome can't honor --kiosk against a scaled buffer.
  xrandr --output eDP-1 --mode 2560x1600 --scale 1x1 2>/dev/null || true
  # If cinnamon-screensaver is around, make sure it isn't sitting on top.
  command -v cinnamon-screensaver-command >/dev/null 2>&1 \
    && cinnamon-screensaver-command -d >/dev/null 2>&1 || true
  echo "[hal] launching chrome → ${URL}"
  nohup google-chrome \
    --user-data-dir="${PROFILE_DIR}" \
    --force-device-scale-factor=1 \
    --window-position=0,0 --window-size=2560,1600 \
    --no-first-run --no-default-browser-check \
    --disable-translate \
    --disable-features=TranslateUI,OutdatedBuildDetector,InfobarsForOutdatedBuildDetector \
    --disable-session-crashed-bubble --disable-infobars --noerrdialogs \
    --disable-component-update --disable-background-networking \
    --disable-default-apps --disable-sync --no-pings --no-service-autorun \
    --autoplay-policy=no-user-gesture-required \
    --js-flags=--max-old-space-size=512 \
    --renderer-process-limit=1 --disable-gpu-process-crash-limit \
    --app="${URL}" \
    >/tmp/discovery-chrome.log 2>&1 &
  disown
  # Verify it actually survived — don't report success for a chrome that bailed.
  sleep 1
  if is_chrome_up; then
    echo "[hal] chrome up"
  else
    echo "[hal] ERROR: chrome exited immediately. Last log lines:"
    tail -n 3 /tmp/discovery-chrome.log | sed 's/^/[hal]   /'
    return 1
  fi
}

stop_chrome() {
  if is_chrome_up; then
    echo "[hal] stopping chrome"
    pkill -f "user-data-dir=${PROFILE_DIR}" 2>/dev/null || true
    sleep 0.4
    pkill -KILL -f "user-data-dir=${PROFILE_DIR}" 2>/dev/null || true
  fi
}

stop_server() {
  if is_feeder_up || is_server_up || pgrep -f "bash .*serve\.sh"  >/dev/null \
                                  || pgrep -f "bash .*launch\.sh" >/dev/null; then
    echo "[hal] stopping feeder + http"
    pkill -f "bash .*serve\.sh"    2>/dev/null || true
    pkill -f "bash .*launch\.sh"   2>/dev/null || true
    pkill -f "python3 .*feeder\.py" 2>/dev/null || true
    pkill -f "http.server ${PORT}" 2>/dev/null || true
  fi
}

status() {
  is_feeder_up && echo "feeder : up"          || echo "feeder : down"
  is_server_up && echo "server : up :${PORT}" || echo "server : down"
  is_chrome_up && echo "chrome : up"          || echo "chrome : down"
}

case "${1:-}" in
  start)   start_server; start_chrome ;;
  stop)    stop_chrome;  stop_server ;;
  restart) stop_chrome;  stop_server; sleep 0.3; start_server; start_chrome ;;
  status)  status ;;
  *) echo "usage: $0 {start|stop|restart|status}"; exit 2 ;;
esac
