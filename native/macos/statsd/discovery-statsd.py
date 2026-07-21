#!/usr/bin/env python3
"""discovery-statsd — out-of-sandbox stats sidecar for DiscoverySaver.saver (macOS).

The macOS saver runs inside Apple's sandboxed legacyScreenSaver.appex, where
proc_listpids(), socket enumeration and IOKit block-storage stats all come back
empty — so the PROC / CON / DSK panels and the CLD quota panels go dark. This
daemon runs as a normal LaunchAgent (unsandboxed, as the login user), collects
exactly those four things, and serves a small "sidecar" JSON over localhost HTTP
(127.0.0.1:PORT). DiscoverySaverView fetches it each tick and overlays the keys
onto its own native CPU/MEM/NET/LOAD/UPT snapshot (see native/SCHEMA.md).

We serve over HTTP rather than dropping a file in the saver's container because
on macOS 26 an outside process can't write into another app's sandbox container
(TCC "Operation not permitted"), whereas outbound/localhost network works fine
from inside the sandbox (the same path ClaudeUsage uses for the usage API).

Panels the saver still computes itself (host_* Mach calls work in the sandbox):
CPU (incl. per-core ticks), MEM, NET, LOAD, UPTIME. This daemon supplies only
the sandbox-blocked keys, so the two never fight over the same field.

Quota: the OAuth token lives in the login Keychain (not a file on this box), and
Claude Code keeps it fresh. A launchd agent can't read the *locked* login
keychain, so we unlock it first with the box password (env HAL_KEYCHAIN_PW),
then hit the same usage endpoint the in-app ClaudeUsage.swift uses.
"""
import json, os, re, ssl, subprocess, sys, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.expanduser("~")
PORT = 17624          # localhost port the saver fetches the sidecar from
KEYCHAIN = os.path.join(HOME, "Library/Keychains/login.keychain-db")
KC_PW = os.environ.get("HAL_KEYCHAIN_PW", "")
NCPU = max(1, os.cpu_count() or 1)

QUOTA_EVERY = 300.0   # usage endpoint is rate-limited → refresh every 5 min
TICK = 1.0

def human_bps(b):
    if b >= 1e9: return f"{b/1e9:.1f}G/s"
    if b >= 1e6: return f"{b/1e6:.1f}M/s"
    if b >= 1e3: return f"{b/1e3:.1f}K/s"
    return f"{int(b)}B/s"

# ── disk (ioreg cumulative byte counters → per-second deltas) ─────────────────
_prev_disk = None  # (read_bytes, write_bytes, t)

def disk_stats():
    global _prev_disk
    r = w = 0
    try:
        out = subprocess.run(
            ["ioreg", "-c", "IOBlockStorageDriver", "-r", "-w0"],
            capture_output=True, text=True, timeout=4).stdout
        for m in re.finditer(r'"Bytes \(Read\)"=(\d+)', out):
            r += int(m.group(1))
        for m in re.finditer(r'"Bytes \(Write\)"=(\d+)', out):
            w += int(m.group(1))
    except Exception:
        return {}
    now = time.time()
    rps = wps = 0.0
    if _prev_disk:
        dt = max(0.1, now - _prev_disk[2])
        rps = max(0.0, (r - _prev_disk[0]) / dt)
        wps = max(0.0, (w - _prev_disk[1]) / dt)
    _prev_disk = (r, w, now)
    return {
        "disk.r": {"value": min(1.0, rps / 5e7), "raw": human_bps(rps)},
        "disk.w": {"value": min(1.0, wps / 5e7), "raw": human_bps(wps)},
    }

# ── tcp sockets (netstat) → counts + dense CONN table ─────────────────────────
def tcp_stats():
    try:
        out = subprocess.run(["netstat", "-an", "-p", "tcp"],
                             capture_output=True, text=True, timeout=4).stdout
    except Exception:
        return {}, []
    est = tw = total = 0
    est_rows, lsn_rows, tw_rows = [], [], []
    for line in out.splitlines():
        if not line.startswith("tcp"):
            continue
        parts = line.split()
        if len(parts) < 6:
            continue
        total += 1
        local, foreign, state = parts[3], parts[4], parts[5]
        if state == "ESTABLISHED":
            est += 1
            est_rows.append("EST " + fmt_addr(foreign))
        elif state == "LISTEN":
            lsn_rows.append("LSN " + fmt_addr(local))
        elif state == "TIME_WAIT":
            tw += 1
            tw_rows.append("TW " + fmt_addr(foreign))
    conn = (est_rows + lsn_rows + tw_rows)[:48]
    stats = {
        "tcp.est": {"raw": str(est)},
        "tcp.tw": {"raw": str(tw)},
        "tcp.total": {"raw": str(total)},
    }
    return stats, conn

def fmt_addr(a):
    # macOS netstat prints host.port with '.' — turn the trailing .PORT into :PORT
    m = re.match(r"^(.*)\.(\d+|\*)$", a)
    return (m.group(1) + ":" + m.group(2)) if m else a

# ── processes (ps, real outside the sandbox) ──────────────────────────────────
def proc_stats():
    try:
        out = subprocess.run(
            ["ps", "-A", "-r", "-o", "pid=,rss=,pcpu=,comm="],
            capture_output=True, text=True, timeout=4).stdout
    except Exception:
        return {}, []
    rows, count = [], 0
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        count += 1
        pid, rss, pcpu, comm = parts
        try:
            rss_mb = int(rss) // 1024
            pc = float(pcpu)               # percent of ONE core
        except ValueError:
            continue
        name = comm.rsplit("/", 1)[-1]     # basename of the exec path
        cpu_frac = min(1.0, (pc / 100.0) / NCPU)
        if len(rows) < 24:
            rows.append({
                "label": name, "cpu": cpu_frac, "mem_mb": rss_mb,
                "sub": f"pid {pid}  {rss_mb}M  cpu {pc:.1f}%",
            })
    stats = {"procs.running": {"sub": f"{count} procs"}}
    return stats, rows

# ── Claude quota (unlock keychain → read token → usage API) ────────────────────
_quota = {}
_quota_at = 0.0

def read_token():
    if KC_PW:
        subprocess.run(["security", "unlock-keychain", "-p", KC_PW, KEYCHAIN],
                       capture_output=True, timeout=6)
    try:
        raw = subprocess.run(
            ["security", "find-generic-password", "-w",
             "-s", "Claude Code-credentials"],
            capture_output=True, text=True, timeout=6).stdout.strip()
        return json.loads(raw)["claudeAiOauth"]["accessToken"]
    except Exception:
        return None

def refresh_quota():
    global _quota, _quota_at
    _quota_at = time.time()
    token = read_token()
    if not token:
        return
    req = urllib.request.Request(
        "https://api.anthropic.com/api/oauth/usage",
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "claude-cli/2.1.143",
            "Accept": "application/json",
        })
    try:
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=8, context=ctx) as r:
            root = json.loads(r.read())
    except Exception:
        return
    def util(key):
        try:
            return float(root[key]["utilization"]) / 100.0
        except Exception:
            return 0.0
    def reset_in(key):
        try:
            s = root[key]["resets_at"]
            when = time.mktime(time.strptime(s.split("+")[0].split(".")[0],
                                             "%Y-%m-%dT%H:%M:%S"))
            # resets_at is UTC; strptime treats it as local → correct with offset
            when -= time.timezone if not time.daylight else time.altzone
            secs = max(0.0, when - time.time())
        except Exception:
            return "—"
        if secs >= 86400:
            return f"{int(secs//86400)}d {int(secs%86400//3600)}h"
        if secs >= 3600:
            return f"{int(secs//3600)}h {int(secs%3600//60):02d}m"
        return f"{int(secs//60)}m"
    s = util("five_hour")
    _quota = {
        "claude.session_pct": {"value": s, "raw": f"{int(s*100)}%",
                               "sub": f"reset in {reset_in('five_hour')} · live",
                               "kind": "urgent"},
        "claude.opus_week_pct": {"value": util("seven_day_opus"),
                                 "raw": f"{int(util('seven_day_opus')*100)}%",
                                 "sub": "7d opus · live", "kind": "urgent"},
        "claude.sonnet_week_pct": {"value": util("seven_day_sonnet"),
                                   "raw": f"{int(util('seven_day_sonnet')*100)}%",
                                   "sub": "7d sonnet · live", "kind": "urgent"},
    }

# ── localhost HTTP server (serves the latest payload to the saver) ────────────
_latest = b'{"ts":0,"stats":{},"procs":[],"streams":{"conn":[]}}'
_latest_lock = threading.Lock()

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        with _latest_lock:
            body = _latest
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a):
        pass  # quiet

def serve():
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()

# ── main loop ─────────────────────────────────────────────────────────────────
def main():
    global _latest
    threading.Thread(target=serve, daemon=True).start()
    while True:
        stats = {}
        stats.update(disk_stats())
        tcp, conn = tcp_stats()
        stats.update(tcp)
        pstats, procs = proc_stats()
        stats.update(pstats)
        if time.time() - _quota_at >= QUOTA_EVERY:
            refresh_quota()
        stats.update(_quota)
        payload = {"ts": time.time(), "stats": stats, "procs": procs,
                   "streams": {"conn": conn}}
        with _latest_lock:
            _latest = json.dumps(payload).encode()
        time.sleep(TICK)

if __name__ == "__main__":
    main()
