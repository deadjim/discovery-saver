# data.json schema (the native/host contract)

Both native shells collect stats themselves and push a single JSON object into
the web UI by calling `window.HALsetData(json)` (Windows posts it via WebView2
`PostWebMessageAsJson`; macOS calls `evaluateJavaScript`). The Linux feeder
writes the same shape to `data.json`. The web UI is identical across all three —
it only cares about this shape.

```jsonc
{
  "ts": 1779990000.0,                 // epoch seconds (float)
  "stats": {
    // per-core CPU 0..N-1 — only .value (0..1) is used (CPU tick row)
    "cpu.0":  { "value": 0.14 },
    "cpu.N":  { "value": 0.03 },
    "cpu.total": { "label":"CPU AVG", "sub":"14% across 4c", "value":0.14, "raw":"14%", "kind":"gauge" },

    "mem.used": { "label":"MEM", "sub":"2.6G / 16.6G", "value":0.16, "raw":"2.6G", "kind":"gauge" },

    "net.up": { "raw":"21.7K/s", "value":0.02 },   // value = 0..1 normalized vs rolling peak
    "net.dn": { "raw":"1.6K/s",  "value":0.00 },

    // temperatures — optional; omit entirely if unavailable (TMP shows NO SENSORS)
    "temp.<chip>.<probe>": { "label":"CORETEMP CORE", "sub":"66.0°C", "value":0.55, "raw":"66°C", "kind":"temp" },

    "load.1m":  { "raw":"0.83", "value":0.20 },    // Windows: synthesized from CPU/queue
    "load.5m":  { "raw":"0.86", "value":0.21 },
    "load.15m": { "raw":"0.78", "value":0.19 },
    "procs.running": { "sub":"3 / 717 threads" },

    "disk.r": { "raw":"0B/s" },
    "disk.w": { "raw":"91.3K/s" },

    "tcp.est":   { "raw":"11" },
    "tcp.tw":    { "raw":"55" },
    "tcp.total": { "raw":"159" },

    // Claude subscription quota (read ~/.claude/.credentials.json → oauth usage API)
    "claude.session_pct":     { "value":0.05, "raw":"5%",  "sub":"reset in 4h 17m · live", "kind":"urgent" },
    "claude.opus_week_pct":   { "value":0.00, "raw":"0%",  "sub":"7d opus · live" },
    "claude.sonnet_week_pct": { "value":0.00, "raw":"0%",  "sub":"7d sonnet · live" },

    "uptime": { "label":"UPTIME", "sub":"3d 17h 52m", "value":0.12, "raw":"3d 17h", "kind":"count", "seconds": 322372.0 }
  },

  "procs": [   // top processes by CPU; PROC scene reads label + cpu
    { "label":"chrome", "cpu":0.132, "mem_mb":402, "sub":"pid 1234  402M  cpu 13.2%" }
  ],

  "streams": {
    // dense socket table for the CONN scene; first 3 chars = state (EST/LSN/TW/…)
    "conn": [ "EST 142.250.101.84:443", "LSN :443", "TW 127.0.0.1:41864" ]
  }
}
```

Notes for native collectors:
- `value` fields are 0..1 (gauge fill / normalized rate). `raw` is the human string shown.
- `net.*` and `disk.*` `value` are normalized against a rolling peak; if you don't track a peak, a fixed scale (e.g. `min(1, bytes/sec / 5e6)`) is fine — it only drives the NET line height.
- The CONN scene sorts/keys by row text, so keep ordering stable (EST first, then LSN, then TW) to make the per-row flicker meaningful.
- Reset-time `sub` is parsed by the regex `reset in (.+?)( · …)?` for the CLD panels; keep the `reset in <dur>` prefix.
- Temps are Linux-only via the feeder; Windows/macOS may omit the `temp.*` keys.
