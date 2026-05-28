# Discovery Saver — Windows (.scr)

A true Windows screensaver: a WinForms host embeds a **WebView2** (Chromium)
control rendering the same `hal.html` UI, and a native C# collector
(`Stats.cs`) pushes a stats snapshot into the page every second via
`window.HALsetData`. No Python, no localhost server — fully self-contained.

## Prerequisites

- Windows 10/11 x64
- [.NET 8 SDK](https://dotnet.microsoft.com/download)
- **WebView2 Runtime** — preinstalled on Windows 11 and current Windows 10.
  If missing: https://developer.microsoft.com/microsoft-edge/webview2/
  (The Evergreen runtime is shared system-wide; we don't bundle it.)

## Build

```powershell
cd native\windows\DiscoverySaver
dotnet publish -c Release -r win-x64 --self-contained `
  -p:PublishSingleFile=true -p:IncludeNativeLibrariesForSelfExtract=true
```

Output lands in `bin\Release\net8.0-windows\win-x64\publish\`. The
`SyncWebUI` build target copies the repo-root `hal.html` into `web\` first, and
the `web\` folder is published alongside the exe.

> Single-file note: with `PublishSingleFile`, the `web\` folder is emitted next
> to the exe (it's `Content`, not embedded). Keep `DiscoverySaver.exe` and the
> `web\` folder **together** when installing. If you'd rather not manage a
> sidecar folder, drop `PublishSingleFile` and copy the whole `publish\` folder.

## Install

1. Rename `DiscoverySaver.exe` → `DiscoverySaver.scr`.
2. Right-click the `.scr` → **Install** (or **Test**), or copy it (plus the
   `web\` folder) to `C:\Windows\System32\` and pick it in
   *Settings → Personalization → Lock screen → Screen saver*.
3. The preview pane and "Settings" button are wired to the `/p` and `/c`
   screensaver verbs.

Because `web\` must travel with the exe, the System32 route is fussy; the
cleanest install is a folder under `%LOCALAPPDATA%\Programs\DiscoverySaver\`
containing `DiscoverySaver.scr` + `web\`, then point the screensaver setting at
that `.scr` via **Browse**.

## Behaviour

- `/s` — full screen on **every** monitor; exits on any mouse move (>8px),
  click, or keypress (low-level hooks in `InputWatch.cs`).
- `/p <hwnd>` — renders into the settings preview pane.
- `/c` — minimal config dialog (no options yet).

## What's collected (`Stats.cs`)

Per-core + total CPU, memory, net & disk throughput, TCP connections/listeners,
top processes, uptime, and Claude quota (`ClaudeUsage.cs` reads
`%USERPROFILE%\.claude\.credentials.json`). Matches `../SCHEMA.md`.

Divergences from Linux:
- **Load average** is synthesized (EWMA of CPU×cores over ~1/5/15 min) — Windows
  has no real loadavg.
- **Temperatures** are omitted (no standard API without a driver like
  LibreHardwareMonitor) — the `TMP` panel shows `NO SENSORS`.

## Signing (optional, for distribution)

Unsigned `.scr` files trip SmartScreen. For clean distribution, sign with an
Authenticode code-signing certificate:

```powershell
signtool sign /fd SHA256 /a /tr http://timestamp.digicert.com /td SHA256 DiscoverySaver.scr
```
