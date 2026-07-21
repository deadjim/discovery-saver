#!/bin/bash
# hal-kiosk — control the always-on HAL fullscreen Chrome kiosk (macOS).
# Usage: hal-kiosk.sh {run|start|stop|restart|status}
#
#   run      (LaunchAgent, KeepAlive) exec Chrome in the FOREGROUND so launchd
#            owns it and relaunches on exit; idles while stopped/paused
#   start    clear flags + (re)start the kiosk agent
#   stop     set stop-flag + kill Chrome (agent idles, no relaunch)
#   restart  start
#   status   report kiosk / feeder / flag state
#
# Chrome MUST run in the foreground here: a launchd job that backgrounds a child
# and exits gets its whole process group reaped, which kills Chrome instantly.
#
# Dismiss: press Escape in the kiosk -> hal.html closes the window AND pings
# /__quit__, which the feeder turns into a pause-flag; `run` then idles out
# PAUSE_MAX seconds on the desktop before HAL returns. `hal-kiosk.sh stop` holds
# the desktop indefinitely; `start` brings HAL back.

AGENT="com.deadjim.hal-kiosk"
CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
URL="http://127.0.0.1:8733/hal.html"
PROFILE="/tmp/hal-kiosk-profile"
PAUSE_FLAG="/tmp/hal-kiosk.pause"
STOP_FLAG="/tmp/hal-kiosk.stop"
PAUSE_MAX=900     # Escape gives you the desktop for 15 min, then HAL returns

is_running(){ pgrep -f "user-data-dir=$PROFILE" >/dev/null 2>&1; }

run(){
  # Honor explicit stop: idle so KeepAlive doesn't spin (re-checked hourly).
  if [ -f "$STOP_FLAG" ]; then sleep 3600; exit 0; fi
  # Honor a fresh Escape/pause: idle out the remainder, then let HAL return.
  if [ -f "$PAUSE_FLAG" ]; then
    age=$(( $(date +%s) - $(cat "$PAUSE_FLAG" 2>/dev/null || echo 0) ))
    if [ "$age" -lt "$PAUSE_MAX" ]; then sleep $(( PAUSE_MAX - age )); exit 0; fi
    rm -f "$PAUSE_FLAG"
  fi
  # Foreground exec — this process becomes Chrome; launchd relaunches on exit.
  # --kiosk is required for reliable always-on-top fullscreen (without it the HAL
  # window loses the screen to other windows). Dismiss via `hal-kiosk.sh stop`.
  exec "$CHROME" --app="$URL" --kiosk --start-fullscreen \
    --user-data-dir="$PROFILE" --no-first-run --no-default-browser-check \
    --use-mock-keychain --password-store=basic \
    --disable-infobars --disable-session-crashed-bubble --disable-translate \
    --disable-features=TranslateUI --autoplay-policy=no-user-gesture-required \
    --overscroll-history-navigation=0 --noerrdialogs
}

start(){
  rm -f "$STOP_FLAG" "$PAUSE_FLAG"
  launchctl kickstart -k "gui/$(id -u)/$AGENT" 2>/dev/null \
    && echo "kiosk (re)started" || echo "agent not loaded — bootstrap it first"
}

stop(){
  touch "$STOP_FLAG"; rm -f "$PAUSE_FLAG"
  pkill -f "user-data-dir=$PROFILE" 2>/dev/null
  echo "kiosk stopped; stop-flag set (run 'start' to resume)"
}

status(){
  is_running && echo "kiosk : RUNNING" || echo "kiosk : down"
  launchctl print "gui/$(id -u)/$AGENT" >/dev/null 2>&1 && echo "agent : loaded" || echo "agent : NOT loaded"
  [ -f "$STOP_FLAG" ] && echo "flags : STOP set"
  if [ -f "$PAUSE_FLAG" ]; then
    echo "flags : PAUSE ($(( $(date +%s) - $(cat "$PAUSE_FLAG" 2>/dev/null || echo 0) ))s / ${PAUSE_MAX}s)"
  fi
  curl -s -m2 -o /dev/null -w "feeder: HTTP %{http_code} on :8733\n" http://127.0.0.1:8733/data.json 2>/dev/null \
    || echo "feeder: DOWN"
}

case "$1" in
  run)     run ;;
  start)   start ;;
  stop)    stop ;;
  restart) start ;;
  status)  status ;;
  *) echo "usage: $0 {run|start|stop|restart|status}"; exit 2 ;;
esac
