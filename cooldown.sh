#!/usr/bin/env bash
# cooldown.sh — thermal duty-cycle for the eDP panel / TCON.
#
# The 2017 MacBookPro14,1 panel's timing-controller (TCON) overheats after some
# uptime and corrupts the display. A brief suspend cools it enough to clear the
# garbage temporarily, but it always comes back — it's a hardware fault. This
# daemon pre-empts it: periodically power the panel fully DOWN for a cool window,
# then back ON for a run window, repeating, so the TCON never climbs to the
# corruption threshold — without suspending the whole machine.
#
# OFF = `xset dpms force off`:
#   - the transcoder stops clocking the panel  → the TCON idles and cools
#   - the panel power sequencer drops the backlight → screen goes fully dark
#   - the modeset is NOT torn down, so Cinnamon's fractional scale and the
#     fullscreen kiosk window survive untouched, and csd-xrandr (which would
#     re-enable the sole display on an `xrandr --off`) has nothing to react to.
# With COOLDOWN_BL=1 (default) the backlight rail is also hard-killed via sysfs
# as belt-and-suspenders, immune to anything that nudges DPMS back on.
#
# Three cadences:
#   cycle  — long, regular: run hot N min, dump M min. Calm.
#   glitch — short, RANDOMIZED on/off in seconds ("blank a bit, display a bit").
#            Discovered by accident, kept on purpose: the panel never settles at
#            a high temp, so it actually holds the TCON cooler than cycle does,
#            and looks like a malfunctioning Discovery One display while doing it.
#   hybrid — a long deep-cool macro cycle (RUN min ON / COOL min OFF) with the
#            glitch flicker layered INSIDE the ON window: short randomized blanks
#            (2-8s) punctuating longer on-stretches (12-100s). Every time the
#            panel returns from a blank it advances the HAL scene (xdotool key →
#            hal.html keydown handler), so the display type always changes on
#            return while the deep 5-min OFF still gives the TCON a real cooldown.
#
# Usage:
#   cooldown.sh [run_minutes] [cool_minutes]              # cycle (default 10/2)
#   cooldown.sh glitch [on_min on_max off_min off_max]    # randomized, seconds
#   cooldown.sh hybrid [run_minutes cool_minutes]         # deep cycle + glitch+scene
#   cooldown.sh stop                                      # end, force panel ON
#
# Coexists with launch.sh's keep-awake watchdog via the state file: while this
# writes "cool", that watchdog backs off instead of forcing the panel back on.
set -u

STATE_FILE="/tmp/discovery-cooldown.state"   # "cool" | "run"  (read by launch.sh)
PIDFILE="/tmp/discovery-cooldown.pid"
BL_DEV="/sys/class/backlight/acpi_video0/bl_power"   # only backlight on this box
export DISPLAY="${DISPLAY:-:0}"

log(){ echo "[cooldown] $(date '+%H:%M:%S') $*"; }

# Interruptible sleep: bash defers a trapped signal until a *foreground* command
# finishes, so a plain `sleep 600` would make `stop` hang up to 10 min mid-run.
# Backgrounding + `wait` lets INT/TERM break out immediately.
napped(){ sleep "$1" & wait $!; }

# random integer in [$1,$2] inclusive (glitch-mode interval picker)
rand(){ echo $(( $1 + RANDOM % ($2 - $1 + 1) )); }

# ---- stop subcommand: clear the cycle and guarantee the panel is back on ----
if [[ "${1:-}" == "stop" ]]; then
  [[ -f "$PIDFILE" ]] && kill "$(cat "$PIDFILE" 2>/dev/null)" 2>/dev/null
  echo run > "$STATE_FILE" 2>/dev/null || true
  echo 0 | sudo tee "$BL_DEV" >/dev/null 2>&1 || true
  xset +dpms 2>/dev/null; xset dpms force on 2>/dev/null || true
  rm -f "$PIDFILE"
  log "stopped; panel forced ON"
  exit 0
fi

MODE="${COOLDOWN_MODE:-cycle}"
if [[ "${1:-}" == "glitch" ]]; then MODE="glitch"; shift; fi
if [[ "${1:-}" == "hybrid" ]]; then MODE="hybrid"; shift; fi

BL="${COOLDOWN_BL:-1}"                 # 1 = also hard-kill backlight via sysfs
HOLD_SECS="${COOLDOWN_HOLD_SECS:-5}"   # re-assert OFF this often during cool
UNIT="${COOLDOWN_UNIT:-60}"            # seconds per "minute"; set to 1 for quick tests

# cycle-mode timings (minutes * UNIT)
RUN_MIN="${1:-${COOLDOWN_RUN_MIN:-10}}"
COOL_MIN="${2:-${COOLDOWN_COOL_MIN:-2}}"

# glitch-mode timings (seconds; a fresh value is rolled in [min,max] each step)
G_ON_MIN="${1:-${GLITCH_ON_MIN:-2}}";  G_ON_MAX="${2:-${GLITCH_ON_MAX:-7}}"
G_OFF_MIN="${3:-${GLITCH_OFF_MIN:-2}}"; G_OFF_MAX="${4:-${GLITCH_OFF_MAX:-5}}"

# hybrid-mode timings: macro deep cycle (minutes) with glitch flicker inside ON.
H_RUN_MIN="${1:-${COOLDOWN_RUN_MIN:-10}}"     # ON run window, minutes
H_COOL_MIN="${2:-${COOLDOWN_COOL_MIN:-5}}"    # deep OFF window, minutes
H_ON_MIN="${HYBRID_ON_MIN:-12}";  H_ON_MAX="${HYBRID_ON_MAX:-100}"   # on-stretch, seconds
H_OFF_MIN="${HYBRID_OFF_MIN:-2}"; H_OFF_MAX="${HYBRID_OFF_MAX:-8}"   # glitch blank, seconds
KIOSK_KEY="${COOLDOWN_SCENE_KEY:-n}"          # key hal.html listens for to advance scene

# nightly blackout: hold the panel fully OFF overnight for a long deep cool.
# The TCON runs coolest of all when it's just dark for hours, and nobody's
# watching at 3am anyway. Window crosses midnight (default 22:00 → 07:00).
NIGHT="${COOLDOWN_NIGHT:-1}"                   # 1 = enable nightly blackout
NIGHT_START="${COOLDOWN_NIGHT_START:-22}"     # hour (0-23) the panel goes dark
NIGHT_END="${COOLDOWN_NIGHT_END:-7}"          # hour (0-23) the panel wakes

# Advance the HAL scene by sending KIOSK_KEY to the focused kiosk window. Chrome
# ignores synthetic XSendEvent keys (xdotool --window), so use XTEST (no --window)
# into the focused window — the fullscreen kiosk is what holds focus.
advance_scene(){
  command -v xdotool >/dev/null 2>&1 || return 0
  local wid
  wid=$(xdotool search --onlyvisible --class chrome 2>/dev/null | head -1)
  [[ -n "$wid" ]] && xdotool windowactivate "$wid" 2>/dev/null
  xdotool key --clearmodifiers "$KIOSK_KEY" 2>/dev/null || true
}

bl_set(){ # $1 = 0 (powered) | 4 (FB_BLANK_POWERDOWN)
  [[ "$BL" == 1 && -e "$BL_DEV" ]] || return 0
  echo "$1" | sudo tee "$BL_DEV" >/dev/null 2>&1 || true
}

panel_on(){
  echo run > "$STATE_FILE"
  bl_set 0
  xset +dpms 2>/dev/null; xset dpms force on 2>/dev/null || true
}

panel_off_hold(){   # hold the panel off for $1 seconds, re-asserting periodically
  local secs="$1" waited=0 chunk
  echo cool > "$STATE_FILE"
  while (( waited < secs )); do
    bl_set 4
    xset +dpms 2>/dev/null; xset dpms force off 2>/dev/null || true
    # clamp the nap to what's left so short (glitch) offs don't overshoot
    chunk=$(( secs - waited < HOLD_SECS ? secs - waited : HOLD_SECS ))
    napped "$chunk"
    (( waited += chunk ))
  done
}

# ---- nightly blackout --------------------------------------------------------
# Is the wall clock currently inside the blackout window? Handles the normal
# midnight-crossing case (start > end, e.g. 22→7) and the rare same-day case.
in_night(){
  [[ "$NIGHT" == 1 ]] || return 1
  local h=$((10#$(date +%H)))   # 10# forces base-10 (08/09 aren't octal)
  if (( NIGHT_START < NIGHT_END )); then
    (( h >= NIGHT_START && h < NIGHT_END ))
  else
    (( h >= NIGHT_START || h < NIGHT_END ))
  fi
}

# Hold the panel dark for the whole night window, re-asserting OFF every 30s
# (cheaper than the 5s cool cadence — it's a multi-hour hold). Returns once the
# window closes, leaving the panel ON so the normal duty-cycle resumes.
night_hold(){
  log "NIGHT BLACKOUT until ${NIGHT_END}:00 (panel dark)"
  echo cool > "$STATE_FILE"
  while in_night; do
    bl_set 4
    xset +dpms 2>/dev/null; xset dpms force off 2>/dev/null || true
    napped 30
  done
  log "NIGHT BLACKOUT ended; resuming ${MODE}"
  panel_on
}

# Nap $1 seconds in short chunks, returning early the moment the night window
# opens — so a long cycle-mode ON stretch can't blow past the blackout start.
awake_nap(){
  local left="$1" c
  while (( left > 0 )); do
    in_night && return 0
    c=$(( left < 20 ? left : 20 )); napped "$c"; (( left -= c ))
  done
}

cleanup(){
  trap - EXIT INT TERM   # clear first so an exit below can't re-enter this
  echo run > "$STATE_FILE" 2>/dev/null || true
  bl_set 0
  xset +dpms 2>/dev/null; xset dpms force on 2>/dev/null || true
  rm -f "$PIDFILE"
}
# On a signal, restore the panel AND actually terminate — otherwise the handler
# returns into the duty-cycle loop and the daemon keeps flickering the screen
# (exactly the bug that left a test instance cycling for hours on 2026-06-08).
on_signal(){ cleanup; exit 0; }

if ! xset -q >/dev/null 2>&1; then
  log "ERROR: no X server reachable on DISPLAY=$DISPLAY"; exit 1
fi

[[ "$NIGHT" == 1 ]] && log "nightly blackout ON: panel dark ${NIGHT_START}:00–${NIGHT_END}:00"

echo $$ > "$PIDFILE"
trap cleanup EXIT
trap on_signal INT TERM
if [[ "$MODE" == hybrid ]]; then
  log "hybrid start: ${H_RUN_MIN}m ON (glitch OFF ${H_OFF_MIN}-${H_OFF_MAX}s / ON ${H_ON_MIN}-${H_ON_MAX}s, scene-advance on return) + ${H_COOL_MIN}m DEEP OFF (backlight-kill=$BL)"
  while true; do
    if in_night; then night_hold; continue; fi
    run_secs=$(( H_RUN_MIN * UNIT )); on_used=0
    # ON run window, filled with glitch blanks; only ON time counts toward the
    # budget so the panel gets a true ~${H_RUN_MIN}m of display per macro cycle.
    while (( on_used < run_secs )); do
      panel_on; advance_scene
      on=$(rand "$H_ON_MIN" "$H_ON_MAX")
      (( on > run_secs - on_used )) && on=$(( run_secs - on_used ))   # don't overshoot
      log "ON  ${on}s (scene advanced)"; napped "$on"; (( on_used += on ))
      (( on_used >= run_secs )) && break
      off=$(rand "$H_OFF_MIN" "$H_OFF_MAX")
      log "glitch OFF ${off}s"; panel_off_hold "$off"
    done
    log "DEEP OFF ${H_COOL_MIN}m  (TCON cooldown)"
    panel_off_hold "$(( H_COOL_MIN * UNIT ))"
  done
elif [[ "$MODE" == glitch ]]; then
  log "glitch start: ON ${G_ON_MIN}-${G_ON_MAX}s / OFF ${G_OFF_MIN}-${G_OFF_MAX}s, randomized (backlight-kill=$BL)"
  while true; do
    if in_night; then night_hold; continue; fi
    on=$(rand "$G_ON_MIN" "$G_ON_MAX")
    panel_on;             log "ON  ${on}s"; napped "$on"
    off=$(rand "$G_OFF_MIN" "$G_OFF_MAX")
    log "OFF ${off}s"; panel_off_hold "$off"
  done
else
  log "duty-cycle start: ${RUN_MIN}m ON / ${COOL_MIN}m OFF (backlight-kill=$BL)"
  while true; do
    if in_night; then night_hold; continue; fi
    panel_on
    log "ON  for ${RUN_MIN}m"
    awake_nap "$((RUN_MIN * UNIT))"   # bails early if the night window opens
    in_night && continue
    log "OFF for ${COOL_MIN}m  (TCON cooldown)"
    panel_off_hold "$((COOL_MIN * UNIT))"
  done
fi
