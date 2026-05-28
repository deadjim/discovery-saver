# Discovery Saver — macOS (.saver)

A true macOS screensaver: a `ScreenSaverView` subclass hosts a `WKWebView`
rendering the same `hal.html`, and native Swift (`Stats.swift`) pushes a stats
snapshot into the page every second via `window.HALsetData`. Self-contained —
no Python, no server.

## Prerequisites

- macOS 11+
- Xcode **Command Line Tools** (`xcode-select --install`) — full Xcode not required.

## Build & install

```bash
cd native/macos
make            # builds DiscoverySaver.saver for your arch (uname -m)
make install    # copies it to ~/Library/Screen Savers/
# make universal   # arm64 + x86_64 fat binary for distribution
```

Then open *System Settings → Screen Saver* and pick **DiscoverySaver**. The
build copies the repo-root `hal.html` into the bundle's `Resources/` (single
source of truth).

> First-load tip: after `make install`, fully quit and reopen System Settings so
> it reloads the bundle.

## How it works

`Makefile` compiles `Sources/*.swift` with `swiftc -emit-library -Xlinker -bundle`
linking `ScreenSaver`, `WebKit`, `AppKit`, assembles the `.saver` bundle, and
sets `NSPrincipalClass = DiscoverySaverView` (matched by `@objc(DiscoverySaverView)`).
The view loads `hal.html` from `Resources/` and pushes data in `animateOneFrame`
(1 Hz).

## Known limitations (v1)

- **Disk I/O** and the **TCP socket table** are stubbed (`disk.*` show `—`, the
  CONN scene shows a TODO line). Their macOS APIs — IOKit `IOBlockStorageDriver`
  stats and `libproc` socket enumeration — are sizeable; tracked as follow-ups.
  CPU, memory, network, **real load average**, uptime, processes, and Claude
  quota are all native.
- **Process CPU %** assumes `proc_taskinfo` times are nanoseconds; if it reads
  high/low on first build, that's the scaling constant to check.
- **WKWebView in a screensaver** runs in the sandboxed `legacyScreenSaver`
  process. On some macOS versions it can render blank, and outbound network may
  be restricted — which would (a) drop the Claude quota to `—` and (b) fall back
  web fonts (Michroma/Orbitron load from Google Fonts). The layout still works
  with system fallback fonts. If you want guaranteed fonts offline, bundle them
  into `Resources/` and add `@font-face` rules to `hal.html`.

## Signing & notarization (for distribution)

Unsigned `.saver` bundles trip Gatekeeper. To distribute:

```bash
codesign --deep --force --options runtime \
  --sign "Developer ID Application: YOUR NAME (TEAMID)" DiscoverySaver.saver
# then notarize:
ditto -c -k --keepParent DiscoverySaver.saver DiscoverySaver.zip
xcrun notarytool submit DiscoverySaver.zip --apple-id you@example.com \
  --team-id TEAMID --password APP_SPECIFIC_PW --wait
xcrun stapler staple DiscoverySaver.saver
```

Requires an Apple Developer account ($99/yr). For personal use you can skip
this and right-click → Open / approve in *Privacy & Security*.

## If `swiftc` linking complains

The bundle link uses `-emit-library -Xlinker -bundle`. If your toolchain errors
on undefined symbols, try adding `-Xlinker -undefined -Xlinker dynamic_lookup`
to the `swiftc` line in the `Makefile`.
