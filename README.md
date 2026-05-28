# discovery-saver

A flat, instrument-grid screensaver in the style of the cockpit and centrifuge
displays from *2001: A Space Odyssey* — the readouts HAL ran on Discovery One.
Twelve fixed panels on pure black, one stat each, ALL-CAPS three-letter labels,
saturated flat colors, no gradients, no smooth tweens. Updates are discrete on
a one-second tick.

This is a companion to `gibson-saver`. Same `/proc` + Anthropic OAuth feeder,
different aesthetic: where gibson-saver is the data city from *Hackers*, this
one is the pod cockpit — restrained, instrument-panel feel, no HAL eye.

## Panels (4 × 3 grid)

| col   | row 1 | row 2 | row 3 |
|-------|-------|-------|-------|
| **1** | `CPU`     polar plot, wedge per core (orange)         | `LOAD`    1m / 5m / 15m bars (green)                      | `CLD · 5H` vertical bar gauge (HAL red)        |
| **2** | `MEM`     stacked horizontal bar, used / total (cyan) | `DSK`     read & write rates, big numerics (cyan)         | `CLD · 7D O` weekly Opus quota gauge (HAL red) |
| **3** | `NET`     rolling 60-sample line of total throughput (magenta) | `PROC` top processes by CPU (orange) | `CLD · 7D S` weekly Sonnet quota gauge (HAL red) |
| **4** | `TMP`     sorted hwmon sensors, °C (yellow)           | `CON`     established TCP count + 60s sparkline (green)   | `UPT`     mission-elapsed `DDD · HH:MM:SS` clock (white) |

Each panel has a small blinking square in the bottom-right, the way the
on-screen instruments in the film all carry a tiny pulse indicating "active".

## Quick start

### kiosk + web at once (default)

```bash
~/discovery-saver/launch.sh
```

Requires `google-chrome` on `$PATH`. Starts the feeder, an http server bound to
`0.0.0.0`, opens Chrome in `--kiosk` mode against `http://127.0.0.1:8732/`, and
prints every LAN/Tailscale URL the same instance is reachable on. One server
feeds both the local kiosk and any phone/tablet on your network. SIGTERM the
launcher (or quit Chrome) and the trap cleans everything up.

For local-only (no LAN exposure):

```bash
DISCOVERY_BIND=127.0.0.1 ~/discovery-saver/launch.sh
```

### web only (no Chrome on this host)

```bash
~/discovery-saver/serve.sh
```

Same feeder, no Chrome. Useful on a headless server you want to view from a
phone. The layout reflows to a 2 × 6 grid in portrait.

**No auth, plaintext HTTP.** `data.json` exposes `/proc`-derived system stats
and Claude quota percentages — no credentials, no secrets — but assume anything
on your network can read it. For internet exposure, front it with Tailscale,
Cloudflare Access, or an SSH tunnel rather than port-forwarding 8732.

Common env overrides:

| var               | default     | meaning                              |
|-------------------|-------------|--------------------------------------|
| `DISCOVERY_PORT`  | `8732`      | http port                            |
| `DISCOVERY_BIND`  | `0.0.0.0`   | bind address (set `127.0.0.1` for local-only) |

## Driving it from an idle daemon

The `gibson-saver/idle-watcher.py` is backend-agnostic — it launches a bash
script after N seconds of X11 idle. Point it at this one:

```bash
GIBSON_BACKEND_LAUNCH=~/discovery-saver/launch.sh GIBSON_IDLE_SEC=300 \
  ~/gibson-saver/idle-watcher.py
```

(The current `idle-watcher.py` picks the launcher from a fixed map. Easiest
override: copy it next to `launch.sh` and adjust the `LAUNCH` resolution, or
just symlink `~/gibson-saver/launch-rust.sh → ~/discovery-saver/launch.sh`
in a fork.)

## Data

`feeder.py` is identical to `gibson-saver/feeder.py` except it adds
`stats.uptime.seconds` so the `UPT` panel can tick locally between feeder
polls. Schema lives in the feeder's module docstring.

Claude quota panels read OAuth credentials from `~/.claude/.credentials.json`
and call `https://api.anthropic.com/api/oauth/usage` (cached 5 minutes — that
endpoint rate-limits aggressively). If OAuth is unavailable, the feeder falls
back to a transcript-based estimate scanned from `~/.claude/projects/**/*.jsonl`.

## Typography

The film uses Eurostile Bold Extended (Microgramma). Free analog:
**Michroma** (Vernon Adams), loaded from Google Fonts. Numerics use
**Major Mono Display** so tabular columns align.

## Files

```
.
├── feeder.py     — /proc + OAuth → data.json (1 Hz)
├── index.html    — SVG instrument grid, responsive (desktop 4×3, phone 2×6)
├── launch.sh     — feeder + http.server (0.0.0.0) + chrome --kiosk (default)
├── serve.sh      — feeder + http.server (0.0.0.0), no chrome (headless hosts)
└── README.md
```

## License

Personal project. No license attached — ask before using.
