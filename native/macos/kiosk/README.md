# HAL kiosk (macOS)

An always-on fullscreen Chrome kiosk that renders `hal.html`, as an alternative
to the native `DiscoverySaver.saver` screensaver.

## Why a kiosk instead of the screensaver

On the Mac mini that drives a TV, the machine **AirPlays its own screen out** to
the TV. An *active* AirPlay session holds a `PreventUserIdleDisplaySleep` power
assertion, and macOS suppresses **any** screensaver while that assertion is held
— so the `.saver` can never appear on the mirrored display. A kiosk is ordinary
fullscreen window content, immune to that assertion, and rides the mirror to the
TV. (The `.saver` in `../` still works fine on machines that don't mirror.)

## Pieces

- **`hal-kiosk-feed.py`** — serves `hal.html` + `/data.json` on
  `127.0.0.1:8733`. A browser kiosk is *not* sandboxed like `legacyScreenSaver.appex`,
  so it reads host stats directly: CPU per-core (Mach `host_processor_info` via
  ctypes), MEM (`vm_stat`), NET (`netstat -ib`), LOAD, UPTIME. For the rest it
  **reuses the running `discovery-statsd` sidecar** (`../statsd`, `127.0.0.1:17624`)
  — disk / tcp / procs / conn table / Claude quota — so the quota + keychain logic
  lives in exactly one place. `discovery-statsd` must be running.
- **`hal-kiosk.sh {run|start|stop|restart|status}`** — `run` foreground-`exec`s
  Chrome `--app --kiosk --start-fullscreen`; the other verbs control it.
- **`com.deadjim.hal-kiosk-feed.plist`** — LaunchAgent (KeepAlive) for the feeder.
- **`com.deadjim.hal-kiosk.plist`** — LaunchAgent (KeepAlive, RunAtLoad) that runs
  `hal-kiosk.sh run`. Chrome MUST be foreground-`exec`'d: a launchd job that
  backgrounds Chrome and exits gets its whole process group reaped.

## Install

```sh
cp hal-kiosk-feed.py hal-kiosk.sh ~/.local/bin/ && chmod +x ~/.local/bin/hal-kiosk*.{py,sh}
cp com.deadjim.hal-kiosk*.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.deadjim.hal-kiosk-feed.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.deadjim.hal-kiosk.plist
defaults -currentHost write com.apple.screensaver idleTime -int 0   # disable the .saver
```

## Control

```sh
hal-kiosk.sh status     # kiosk + feeder state
hal-kiosk.sh stop       # dismiss to the desktop (held until resume)
hal-kiosk.sh start      # bring HAL back
```

Escape inside the page (`window.close()` + `/__quit__`, a 15-min pause) also
dismisses from a real keyboard/VNC. `--kiosk` is required for reliable
always-on-top fullscreen. Chrome single-instances per `--user-data-dir`, so kill
any stray chrome on `/tmp/hal-kiosk-profile` before a clean `start`.

> Reboot survival needs macOS autologin, which FileVault blocks; with FileVault on,
> log in once after a reboot and the LaunchAgents take over.
