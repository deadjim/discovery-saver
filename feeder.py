#!/usr/bin/env python3
"""Write live system metrics to data.json on a tight loop. Pure stdlib.

Schema (data.json):
  {
    ts: float,
    stats: {
      "<key>": {
        label: str, sub: str,
        value: float 0..1,   # normalized for tower height
        raw:   number|str,   # human-readable headline
        kind:  "gauge"|"temp"|"rate"|"load"|"count",
      }, ...
    },
    procs: [{label, value, sub}, ...]     # for the process-list tower
  }
"""
import json, os, time, pathlib, signal, sys, datetime, subprocess

HERE = pathlib.Path(__file__).resolve().parent
OUT  = HERE / "data.json"
INTERVAL = float(os.environ.get("GIBSON_FEED_HZ_SEC", "1.0"))
TOP_PROCS = 24

# ─── /proc readers ───────────────────────────────────────────────────────

def read_stat_cpus_and_counters():
    cpus, intr, ctxt, procs_new = [], 0, 0, 0
    with open("/proc/stat") as f:
        for line in f:
            if line.startswith("cpu"):
                parts = line.split()
                if parts[0] == "cpu":
                    continue
                vals = list(map(int, parts[1:]))
                idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
                total = sum(vals)
                cpus.append((total - idle, total))
            elif line.startswith("intr "):
                intr = int(line.split()[1])
            elif line.startswith("ctxt "):
                ctxt = int(line.split()[1])
            elif line.startswith("processes "):
                procs_new = int(line.split()[1])
    return cpus, intr, ctxt, procs_new

def read_meminfo():
    m = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, _, rest = line.partition(":")
            m[k.strip()] = int(rest.split()[0]) * 1024
    return m

def read_net_per_iface():
    out = {}
    with open("/proc/net/dev") as f:
        for line in f.readlines()[2:]:
            iface, _, rest = line.partition(":")
            iface = iface.strip()
            if iface == "lo" or iface.startswith(("docker","br-","veth","virbr")):
                continue
            v = rest.split()
            out[iface] = (int(v[0]), int(v[8]))  # rx, tx
    return out

def read_disk_per_dev():
    out = {}
    with open("/proc/diskstats") as f:
        for line in f:
            p = line.split()
            if len(p) < 14: continue
            name = p[2]
            if name.startswith(("loop","ram","dm-")): continue
            if name.startswith("nvme") and "p" in name: continue
            if not name.startswith("nvme") and name[-1].isdigit(): continue
            out[name] = (int(p[5]) * 512, int(p[9]) * 512)  # bytes r, w
    return out

def read_loadavg():
    with open("/proc/loadavg") as f:
        p = f.read().split()
    running, total = p[3].split("/")
    return float(p[0]), float(p[1]), float(p[2]), int(running), int(total)

def read_hwmon_temps():
    """Return dict {key: (label, celsius)}."""
    out = {}
    for h in sorted(pathlib.Path("/sys/class/hwmon").glob("hwmon*")):
        try:    chip = (h/"name").read_text().strip()
        except Exception: continue
        for ti in sorted(h.glob("temp*_input")):
            try:
                c = int(ti.read_text().strip()) / 1000.0
            except Exception: continue
            n = ti.name.replace("_input", "")  # e.g. temp2
            lbl_f = h / f"{n}_label"
            label = lbl_f.read_text().strip() if lbl_f.exists() else n
            key = f"temp.{chip}.{n}"
            out[key] = (f"{chip} {label}", c)
    return out

def read_tcp_counts():
    est = tw = tot = 0
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path) as f:
                for i, line in enumerate(f):
                    if i == 0: continue
                    tot += 1
                    state = line.split()[3]
                    if   state == "01": est += 1
                    elif state == "06": tw  += 1
        except FileNotFoundError:
            continue
    return est, tw, tot

# ─── text streams (refreshed less often than gauges) ─────────────────────

CLAUDE_DIR = pathlib.Path.home() / ".claude" / "projects"
_claude_cache = {"checked_at": 0, "lines": ["scanning…"], "file_sizes": {}, "totals": {}}
_claude_usage_cache = {"checked_at": 0, "summary": None}

CLAUDE_5H_LIMIT   = int(os.environ.get("GIBSON_CLAUDE_5H_LIMIT",  "5000000"))   # fallback if oauth unavailable
CLAUDE_WEEK_LIMIT = int(os.environ.get("GIBSON_CLAUDE_WEEK_LIMIT","100000000"))

_oauth_usage_cache = {"at": 0, "data": None}
CRED_PATH = pathlib.Path.home() / ".claude" / ".credentials.json"

def claude_oauth_usage():
    """Query Anthropic's real subscription usage. Cached 5 minutes.
    Anthropic rate-limits the usage endpoint; polling too often returns 429."""
    import urllib.request, urllib.error
    now_mono = time.monotonic()
    if now_mono - _oauth_usage_cache["at"] < 300 and _oauth_usage_cache["data"]:
        return _oauth_usage_cache["data"]
    _oauth_usage_cache["at"] = now_mono
    try:
        with open(CRED_PATH) as f:
            creds = json.load(f)
        token = creds["claudeAiOauth"]["accessToken"]
    except Exception:
        return _oauth_usage_cache["data"]
    try:
        req = urllib.request.Request(
            "https://api.anthropic.com/api/oauth/usage",
            headers={
                "Authorization": f"Bearer {token}",
                "anthropic-beta": "oauth-2025-04-20",
                "User-Agent": "claude-cli/2.1.143",
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=4) as r:
            data = json.loads(r.read())
        _oauth_usage_cache["data"] = data
        return data
    except Exception:
        return _oauth_usage_cache["data"]

def claude_usage_summary():
    """Compute current session (5h) and weekly usage + reset times.
    Prefers Anthropic's real /api/oauth/usage; falls back to transcript estimate."""
    mono = time.monotonic()
    if mono - _claude_usage_cache.get("checked_at", 0) < 30 and _claude_usage_cache["summary"] is not None:
        return _claude_usage_cache["summary"]
    _claude_usage_cache["checked_at"] = mono

    utc = datetime.timezone.utc
    now_dt = datetime.datetime.now(utc)

    # ── Try real Anthropic data first ────────────────────────────────────
    oauth = claude_oauth_usage()
    if oauth and isinstance(oauth, dict):
        def parse_reset(s):
            if not s: return 0.0
            try:
                dt = datetime.datetime.fromisoformat(s.replace("Z","+00:00"))
                return max(0.0, (dt - now_dt).total_seconds())
            except Exception:
                return 0.0
        fh = oauth.get("five_hour")   or {}
        sd = oauth.get("seven_day")   or {}
        ss = oauth.get("seven_day_sonnet") or {}
        so = oauth.get("seven_day_opus")   or {}
        summary = {
            "source": "oauth",
            "session_pct":    (fh.get("utilization") or 0.0) / 100.0,
            "session_reset_s": parse_reset(fh.get("resets_at")),
            "week_pct":       (sd.get("utilization") or 0.0) / 100.0,
            "week_reset_s":   parse_reset(sd.get("resets_at")),
            "sonnet_week_pct": (ss.get("utilization") or 0.0) / 100.0,
            "opus_week_pct":   (so.get("utilization") or 0.0) / 100.0,
            "extra_enabled":  bool((oauth.get("extra_usage") or {}).get("is_enabled")),
        }
        _claude_usage_cache["summary"] = summary
        return summary

    # ── Fallback: transcript-based estimate ──────────────────────────────
    SESSION_WIN = datetime.timedelta(hours=5)
    WEEK_WIN    = datetime.timedelta(days=7)
    cutoff = now_dt - datetime.timedelta(days=8)

    events = []   # (datetime, tokens)
    if CLAUDE_DIR.exists():
        for f in CLAUDE_DIR.rglob("*.jsonl"):
            try:
                st = f.stat()
                fmt = datetime.datetime.fromtimestamp(st.st_mtime, utc)
                if fmt < cutoff: continue
                with open(f, "rb") as fh:
                    for raw in fh:
                        try: d = json.loads(raw)
                        except Exception: continue
                        ts = d.get("timestamp") if isinstance(d, dict) else None
                        if not ts: continue
                        try: dt = datetime.datetime.fromisoformat(ts.replace("Z","+00:00"))
                        except Exception: continue
                        if dt < cutoff: continue
                        m = d.get("message") if isinstance(d, dict) else None
                        if not isinstance(m, dict): continue
                        u = m.get("usage")
                        if not isinstance(u, dict): continue
                        tk = (u.get("input_tokens",0) or 0) + (u.get("output_tokens",0) or 0) \
                           + (u.get("cache_read_input_tokens",0) or 0) + (u.get("cache_creation_input_tokens",0) or 0)
                        if tk > 0:
                            events.append((dt, tk))
            except Exception:
                continue
    events.sort()

    # 5-hour session: walk events forward; each new session starts whenever an
    # event falls past (current_session_start + 5h). Final value = current session.
    session_start = events[0][0] if events else now_dt
    for dt, _ in events:
        if dt > session_start + SESSION_WIN:
            session_start = dt
    session_used = sum(tk for dt, tk in events if dt >= session_start)
    session_end  = session_start + SESSION_WIN
    session_reset_s = max(0.0, (session_end - now_dt).total_seconds())

    # weekly rolling 7-day window
    week_cutoff = now_dt - WEEK_WIN
    week_events = [(dt, tk) for dt, tk in events if dt >= week_cutoff]
    week_used = sum(tk for _, tk in week_events)
    week_reset_at = (week_events[0][0] + WEEK_WIN) if week_events else (now_dt + WEEK_WIN)
    week_reset_s = max(0.0, (week_reset_at - now_dt).total_seconds())

    summary = {
        "source": "transcripts",
        "session_used": session_used, "session_limit": CLAUDE_5H_LIMIT,
        "session_pct":  min(1.0, session_used / max(1, CLAUDE_5H_LIMIT)),
        "session_reset_s": session_reset_s, "session_start": session_start.isoformat(),
        "week_used": week_used, "week_limit": CLAUDE_WEEK_LIMIT,
        "week_pct":  min(1.0, week_used / max(1, CLAUDE_WEEK_LIMIT)),
        "week_reset_s": week_reset_s,
    }
    _claude_usage_cache["summary"] = summary
    return summary

def fmt_dur(s):
    s = max(0, int(s))
    if s >= 86400: return f"{s//86400}d {(s%86400)//3600}h"
    if s >= 3600:  return f"{s//3600}h {(s%3600)//60:02d}m"
    if s >= 60:    return f"{s//60}m {s%60:02d}s"
    return f"{s}s"

def kfmt_tk(n):
    if n >= 1e9: return f"{n/1e9:.2f}B"
    if n >= 1e6: return f"{n/1e6:.2f}M"
    if n >= 1e3: return f"{n/1e3:.1f}K"
    return str(int(n))

def claude_token_lines():
    """Return small list of text lines summarizing today's claude token use.
    Caches per-file by mtime+size; only re-reads appended bytes."""
    now = time.monotonic()
    if now - _claude_cache["checked_at"] < 30:
        return _claude_cache["lines"]
    _claude_cache["checked_at"] = now

    today = datetime.date.today()
    totals = {"in":0, "out":0, "cache_read":0, "cache_make":0, "sessions": set()}

    if not CLAUDE_DIR.exists():
        _claude_cache["lines"] = ["claude dir missing"]
        return _claude_cache["lines"]

    sizes = _claude_cache["file_sizes"]
    per_file_totals = _claude_cache["totals"]

    for f in CLAUDE_DIR.rglob("*.jsonl"):
        try:
            st = f.stat()
            mtime = datetime.date.fromtimestamp(st.st_mtime)
            if mtime != today:
                continue
            prev_size = sizes.get(f, 0)
            if st.st_size == prev_size:
                # add cached totals
                t = per_file_totals.get(f, {"in":0,"out":0,"cache_read":0,"cache_make":0})
                for k in ("in","out","cache_read","cache_make"): totals[k] += t[k]
                totals["sessions"].add(f.stem)
                continue
            # read appended bytes (or whole file on first sight)
            t = per_file_totals.get(f, {"in":0,"out":0,"cache_read":0,"cache_make":0})
            with open(f, "rb") as fh:
                fh.seek(prev_size)
                buf = fh.read()
            # process complete lines only
            tail = b""
            for line in buf.splitlines(keepends=True):
                if not line.endswith(b"\n"):
                    tail = line
                    break
                try:
                    d = json.loads(line)
                except Exception: continue
                # walk for usage dicts
                def walk(o):
                    if isinstance(o, dict):
                        if "usage" in o and isinstance(o["usage"], dict):
                            u = o["usage"]
                            t["in"]         += u.get("input_tokens", 0) or 0
                            t["out"]        += u.get("output_tokens", 0) or 0
                            t["cache_read"] += u.get("cache_read_input_tokens", 0) or 0
                            t["cache_make"] += u.get("cache_creation_input_tokens", 0) or 0
                        for v in o.values():
                            if isinstance(v, (dict, list)): walk(v)
                    elif isinstance(o, list):
                        for x in o: walk(x)
                walk(d)
            per_file_totals[f] = t
            # next read should start after the last complete line
            sizes[f] = st.st_size - len(tail)
            totals["sessions"].add(f.stem)
            for k in ("in","out","cache_read","cache_make"): totals[k] += t[k]
        except Exception:
            continue

    def kfmt(n):
        if n >= 1e6: return f"{n/1e6:.2f}M"
        if n >= 1e3: return f"{n/1e3:.1f}K"
        return str(n)
    total_tk = totals["in"] + totals["out"] + totals["cache_read"] + totals["cache_make"]
    # blend in session/weekly view so the tokens stream also shows remaining
    try:
        cu = claude_usage_summary()
        is_real = cu.get("source") == "oauth"
        ses_pct = cu["session_pct"] * 100
        wk_pct  = cu["week_pct"] * 100
        ses_left_pct = max(0.0, 100 - ses_pct)
        wk_left_pct  = max(0.0, 100 - wk_pct)
        if is_real:
            lines = [
                "CLAUDE QUOTA",
                f"source: anthropic api",
                "",
                f"5h  {ses_pct:5.1f}% used",
                f"    {ses_left_pct:5.1f}% left",
                f"    reset {fmt_dur(cu['session_reset_s'])}",
                "",
                f"7d  {wk_pct:5.1f}% used",
                f"    {wk_left_pct:5.1f}% left",
                f"    reset {fmt_dur(cu['week_reset_s'])}",
                "",
                f"opus   7d {cu.get('opus_week_pct',0)*100:.1f}%",
                f"sonnet 7d {cu.get('sonnet_week_pct',0)*100:.1f}%",
            ]
        else:
            ses_left = max(0, cu["session_limit"] - cu["session_used"])
            wk_left  = max(0, cu["week_limit"] - cu["week_used"])
            lines = [
                "CLAUDE TOKENS",
                f"{today.isoformat()} · est",
                "",
                f"5h  {ses_pct:5.1f}% used",
                f"    {kfmt_tk(ses_left)} left",
                f"    reset {fmt_dur(cu['session_reset_s'])}",
                "",
                f"7d  {wk_pct:5.1f}% used",
                f"    {kfmt_tk(wk_left)} left",
                f"    reset {fmt_dur(cu['week_reset_s'])}",
                "",
                f"today total {kfmt(total_tk)}",
            ]
    except Exception:
        lines = [
            "CLAUDE TOKENS",
            f"{today.isoformat()}",
            "",
            f"total {kfmt(total_tk)}",
            f"in    {kfmt(totals['in'])}",
            f"out   {kfmt(totals['out'])}",
            f"cache↓{kfmt(totals['cache_read'])}",
            f"cache↑{kfmt(totals['cache_make'])}",
            "",
            f"sessions {len(totals['sessions'])}",
        ]
    _claude_cache["lines"] = lines
    return lines

_dmesg_cache = {"at": 0, "lines": []}
def dmesg_lines(n=14):
    """Last n dmesg lines, cached."""
    now = time.monotonic()
    if now - _dmesg_cache["at"] > 5:
        try:
            out = subprocess.check_output(["dmesg", "--time-format=ctime"], stderr=subprocess.DEVNULL, timeout=2).decode("utf-8", "replace")
            ls = [l.strip() for l in out.splitlines() if l.strip()]
            ls = ls[-n:]
            # strip kernel: prefix, trim
            clean = []
            for l in ls:
                if "] " in l: l = l.split("] ", 1)[1]
                clean.append(l[:28])
            _dmesg_cache["lines"] = clean
        except Exception:
            _dmesg_cache["lines"] = ["dmesg unavailable"]
        _dmesg_cache["at"] = now
    return _dmesg_cache["lines"]

def tcp_conn_lines(n=60):
    """Parse /proc/net/tcp[6] into a dense, stably-sorted socket table.
    Established connections first (most volatile → most flicker), then listeners,
    then everything else. Each row: '<STATE> <addr>'. Sorted so unchanged rows
    keep their slot, letting the UI flicker only genuinely-changed rows."""
    states = {"01":"EST","02":"SYN","03":"SYN","04":"FW1","05":"FW2","06":"TW","07":"CL","08":"CW","09":"LW","0A":"LSN","0B":"CLO"}
    rank = {"EST":0, "LSN":1, "TW":2, "SYN":3}
    def hex_ip(h):
        try:
            if len(h) == 8:                       # IPv4, little-endian
                b = bytes.fromhex(h)
                return ".".join(str(x) for x in b[::-1])
            return "::" + h[-4:].lower()          # IPv6 — show short tail
        except Exception:
            return "?"
    rows = []
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path) as f:
                for i, line in enumerate(f):
                    if i == 0: continue
                    p = line.split()
                    if len(p) < 4: continue
                    local, remote, st = p[1], p[2], p[3]
                    lbl = states.get(st, "?")
                    lip, lport = local.rsplit(":", 1)
                    rip, rport = remote.rsplit(":", 1)
                    if lbl == "LSN":
                        addr = f":{int(lport,16)}"
                    else:
                        addr = f"{hex_ip(rip)}:{int(rport,16)}"
                    rows.append((rank.get(lbl, 5), addr, f"{lbl:3} {addr}"))
        except Exception:
            continue
    # stable sort: by state rank, then address text
    rows.sort(key=lambda r: (r[0], r[1]))
    out = [r[2] for r in rows[:n]]
    if not out:
        out = ["(no sockets)"]
    return out

def urandom_hex_lines(n=14, w=18):
    """Pseudo-random hex stream for matrix-rain aesthetic."""
    out = []
    for _ in range(n):
        out.append(os.urandom(w//2).hex())
    return out

def kernel_info_lines():
    try:
        with open("/proc/sys/kernel/osrelease") as f: rel = f.read().strip()
    except Exception: rel = "?"
    try:
        with open("/proc/sys/kernel/hostname") as f: host = f.read().strip()
    except Exception: host = "?"
    try:
        up = float(open("/proc/uptime").read().split()[0])
        d = int(up // 86400); h = int((up % 86400) // 3600); m = int((up % 3600) // 60)
        upstr = f"{d}d {h:02d}h {m:02d}m"
    except Exception: upstr = "?"
    return [
        "SYSTEM",
        "",
        f"host {host[:18]}",
        f"krnl {rel[:18]}",
        f"up   {upstr}",
        "",
        f"arch {os.uname().machine}",
        f"sys  {os.uname().sysname}",
    ]

def read_procs():
    page = os.sysconf("SC_PAGESIZE")
    me = os.getpid()
    procs = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit(): continue
        pid = int(entry)
        if pid == me: continue
        try:
            raw = (pathlib.Path(f"/proc/{pid}/stat")).read_bytes()
            l = raw.index(b"(") + 1
            r = raw.rindex(b")")
            comm = raw[l:r].decode("utf-8", "replace")
            rest = raw[r+2:].split()
            utime, stime = int(rest[11]), int(rest[12])
            rss = int(rest[21]) * page
            procs[pid] = (comm, utime + stime, rss)
        except (FileNotFoundError, ProcessLookupError, ValueError, IndexError):
            continue
    return procs

# ─── helpers ─────────────────────────────────────────────────────────────

def clamp(v, lo=0.0, hi=1.0): return max(lo, min(hi, v))

def human_bps(b):
    units = [("G",1e9),("M",1e6),("K",1e3)]
    for u, s in units:
        if b >= s: return f"{b/s:.1f}{u}/s"
    return f"{b:.0f}B/s"

def human_n(n):
    units = [("G",1e9),("M",1e6),("K",1e3)]
    for u, s in units:
        if n >= s: return f"{n/s:.1f}{u}"
    return f"{int(n)}"

# ─── main ────────────────────────────────────────────────────────────────

def main():
    print(f"feeder → {OUT}", file=sys.stderr)
    prev_cpus, prev_intr, prev_ctxt, prev_pnew = read_stat_cpus_and_counters()
    prev_net  = read_net_per_iface()
    prev_disk = read_disk_per_dev()
    prev_procs = read_procs()
    prev_t = time.monotonic()

    peaks = {  # for rate normalization
        "net_rx": 1_000_000, "net_tx": 1_000_000,
        "dsk_r":  5_000_000, "dsk_w":  5_000_000,
        "intr":   50_000.0,  "ctxt":  100_000.0,
        "pnew":   100.0,
    }
    DECAY = 0.997

    running = True
    def stop(*_):
        nonlocal running; running = False
    signal.signal(signal.SIGINT, stop); signal.signal(signal.SIGTERM, stop)

    while running:
        time.sleep(INTERVAL)
        now = time.monotonic()
        dt = max(1e-3, now - prev_t); prev_t = now

        cur_cpus, cur_intr, cur_ctxt, cur_pnew = read_stat_cpus_and_counters()
        cpu_pct = []
        for i, (cb, ct) in enumerate(cur_cpus):
            pb, pt = prev_cpus[i] if i < len(prev_cpus) else (cb, ct)
            db, dtt = cb - pb, ct - pt
            cpu_pct.append(clamp(db / dtt if dtt > 0 else 0))
        cpu_total = sum(cpu_pct) / max(1, len(cpu_pct))
        prev_cpus = cur_cpus

        intr_rate = max(0, (cur_intr - prev_intr) / dt); prev_intr = cur_intr
        ctxt_rate = max(0, (cur_ctxt - prev_ctxt) / dt); prev_ctxt = cur_ctxt
        pnew_rate = max(0, (cur_pnew - prev_pnew) / dt); prev_pnew = cur_pnew

        mem = read_meminfo()
        mem_total = mem.get("MemTotal", 1)
        mem_avail = mem.get("MemAvailable", mem.get("MemFree", 0))
        mem_used  = mem_total - mem_avail
        swap_t    = mem.get("SwapTotal", 0) or 1
        swap_u    = swap_t - mem.get("SwapFree", 0)

        net = read_net_per_iface()
        net_rates = {}
        for iface, (rx, tx) in net.items():
            prx, ptx = prev_net.get(iface, (rx, tx))
            net_rates[iface] = (max(0, rx-prx)/dt, max(0, tx-ptx)/dt)
        prev_net = net
        tot_rx = sum(r for r, _ in net_rates.values())
        tot_tx = sum(t for _, t in net_rates.values())

        disk = read_disk_per_dev()
        disk_rates = {}
        for dev, (r, w) in disk.items():
            pr, pw = prev_disk.get(dev, (r, w))
            disk_rates[dev] = (max(0, r-pr)/dt, max(0, w-pw)/dt)
        prev_disk = disk
        tot_dr = sum(r for r, _ in disk_rates.values())
        tot_dw = sum(w for _, w in disk_rates.values())

        # update peaks (decaying)
        peaks["net_rx"] = max(peaks["net_rx"] * DECAY, tot_rx, 1_000_000)
        peaks["net_tx"] = max(peaks["net_tx"] * DECAY, tot_tx, 1_000_000)
        peaks["dsk_r"]  = max(peaks["dsk_r"]  * DECAY, tot_dr, 5_000_000)
        peaks["dsk_w"]  = max(peaks["dsk_w"]  * DECAY, tot_dw, 5_000_000)
        peaks["intr"]   = max(peaks["intr"]   * DECAY, intr_rate, 50_000)
        peaks["ctxt"]   = max(peaks["ctxt"]   * DECAY, ctxt_rate, 100_000)
        peaks["pnew"]   = max(peaks["pnew"]   * DECAY, pnew_rate, 50)

        temps = read_hwmon_temps()
        load1, load5, load15, run_threads, tot_threads = read_loadavg()
        tcp_est, tcp_tw, tcp_tot = read_tcp_counts()

        # processes
        cur_procs = read_procs()
        clk = os.sysconf("SC_CLK_TCK")
        ncpu = max(1, len(cur_cpus))
        plist = []
        for pid, (comm, ticks, rss) in cur_procs.items():
            p = prev_procs.get(pid)
            if not p: continue
            d_t = ticks - p[1]
            cpu = (d_t / clk) / dt / ncpu
            plist.append((cpu, rss, pid, comm))
        prev_procs = cur_procs
        plist.sort(key=lambda r: (r[0]*4 + (r[1]/max(1, mem_total))), reverse=True)
        procs_out = []
        for cpu, rss, pid, comm in plist[:TOP_PROCS]:
            mb = rss / (1024*1024)
            procs_out.append({
                "label": comm[:14],
                "value": clamp(cpu * 1.2 + (rss / mem_total) * 0.6, 0.04, 1.0),
                "sub":   f"pid {pid}  {mb:.0f}M  cpu {cpu*100:.1f}%",
                "cpu":   cpu,
                "mem_mb": mb,
            })

        # ── build stats dict ─────────────────────────────────────────────
        S = {}

        for i, v in enumerate(cpu_pct):
            S[f"cpu.{i}"] = {
                "label": f"CPU{i}", "sub": f"{v*100:.0f}% busy",
                "value": v, "raw": f"{v*100:.0f}%", "kind": "gauge",
            }
        S["cpu.total"] = {
            "label": "CPU AVG", "sub": f"{cpu_total*100:.0f}% across {len(cpu_pct)}c",
            "value": cpu_total, "raw": f"{cpu_total*100:.0f}%", "kind": "gauge",
        }

        S["mem.used"] = {
            "label": "MEM", "sub": f"{mem_used/1e9:.1f}G / {mem_total/1e9:.1f}G",
            "value": mem_used / mem_total, "raw": f"{mem_used/1e9:.1f}G", "kind": "gauge",
        }
        S["mem.swap"] = {
            "label": "SWAP", "sub": f"{swap_u/1e9:.2f}G / {swap_t/1e9:.1f}G",
            "value": swap_u / swap_t, "raw": f"{swap_u/1e9:.2f}G", "kind": "gauge",
        }

        S["net.up"] = {
            "label": "NET ▲", "sub": human_bps(tot_tx) + "  all ifaces",
            "value": clamp(tot_tx / peaks["net_tx"]), "raw": human_bps(tot_tx), "kind": "rate",
        }
        S["net.dn"] = {
            "label": "NET ▼", "sub": human_bps(tot_rx) + "  all ifaces",
            "value": clamp(tot_rx / peaks["net_rx"]), "raw": human_bps(tot_rx), "kind": "rate",
        }
        for iface, (rx, tx) in net_rates.items():
            S[f"net.{iface}.up"] = {
                "label": f"{iface} ▲", "sub": human_bps(tx),
                "value": clamp(tx / peaks["net_tx"]), "raw": human_bps(tx), "kind": "rate",
            }
            S[f"net.{iface}.dn"] = {
                "label": f"{iface} ▼", "sub": human_bps(rx),
                "value": clamp(rx / peaks["net_rx"]), "raw": human_bps(rx), "kind": "rate",
            }

        S["disk.r"] = {
            "label": "DSK ▼", "sub": human_bps(tot_dr) + "  read",
            "value": clamp(tot_dr / peaks["dsk_r"]), "raw": human_bps(tot_dr), "kind": "rate",
        }
        S["disk.w"] = {
            "label": "DSK ▲", "sub": human_bps(tot_dw) + "  write",
            "value": clamp(tot_dw / peaks["dsk_w"]), "raw": human_bps(tot_dw), "kind": "rate",
        }
        for dev, (r, w) in disk_rates.items():
            S[f"disk.{dev}.r"] = {
                "label": f"{dev} R", "sub": human_bps(r),
                "value": clamp(r / peaks["dsk_r"]), "raw": human_bps(r), "kind": "rate",
            }
            S[f"disk.{dev}.w"] = {
                "label": f"{dev} W", "sub": human_bps(w),
                "value": clamp(w / peaks["dsk_w"]), "raw": human_bps(w), "kind": "rate",
            }

        for key, (label, c) in temps.items():
            S[key] = {
                "label": label.upper()[:14], "sub": f"{c:.1f}°C",
                "value": clamp((c - 25) / 75), "raw": f"{c:.0f}°C", "kind": "temp",
            }

        S["load.1m"]  = {"label":"LOAD 1m","sub":f"{load1:.2f}",
                         "value":clamp(load1/(ncpu*2)),"raw":f"{load1:.2f}","kind":"load"}
        S["load.5m"]  = {"label":"LOAD 5m","sub":f"{load5:.2f}",
                         "value":clamp(load5/(ncpu*2)),"raw":f"{load5:.2f}","kind":"load"}
        S["load.15m"] = {"label":"LOAD 15m","sub":f"{load15:.2f}",
                         "value":clamp(load15/(ncpu*2)),"raw":f"{load15:.2f}","kind":"load"}
        S["procs.running"] = {
            "label":"PROCS R","sub":f"{run_threads} / {tot_threads} threads",
            "value":clamp(run_threads/ncpu),"raw":f"{run_threads}","kind":"count",
        }

        S["intr.rate"] = {
            "label": "INTR/s", "sub": f"{human_n(intr_rate)}/s",
            "value": clamp(intr_rate / peaks["intr"]), "raw": human_n(intr_rate), "kind": "rate",
        }
        S["ctxt.rate"] = {
            "label": "CTXSW/s", "sub": f"{human_n(ctxt_rate)}/s",
            "value": clamp(ctxt_rate / peaks["ctxt"]), "raw": human_n(ctxt_rate), "kind": "rate",
        }
        S["procs.new"] = {
            "label": "FORK/s", "sub": f"{pnew_rate:.0f}/s",
            "value": clamp(pnew_rate / peaks["pnew"]), "raw": f"{pnew_rate:.0f}", "kind": "rate",
        }

        S["tcp.est"] = {
            "label": "TCP est", "sub": f"{tcp_est} estab",
            "value": clamp(tcp_est / 200), "raw": str(tcp_est), "kind": "count",
        }
        S["tcp.tw"] = {
            "label": "TCP wait", "sub": f"{tcp_tw} timewait",
            "value": clamp(tcp_tw / 400), "raw": str(tcp_tw), "kind": "count",
        }
        S["tcp.total"] = {
            "label": "SOCKETS", "sub": f"{tcp_tot} total",
            "value": clamp(tcp_tot / 600), "raw": str(tcp_tot), "kind": "count",
        }

        # claude usage gauges (real from Anthropic if oauth works, else transcript estimate)
        try:
            cu = claude_usage_summary()
            is_real = cu.get("source") == "oauth"
            tag = "live" if is_real else "est"
            if is_real:
                ses_sub = f"reset in {fmt_dur(cu['session_reset_s'])} · {tag}"
                wk_sub  = f"reset in {fmt_dur(cu['week_reset_s'])} · {tag}"
            else:
                ses_sub = f"{kfmt_tk(cu['session_used'])}/{kfmt_tk(cu['session_limit'])} · reset {fmt_dur(cu['session_reset_s'])} · {tag}"
                wk_sub  = f"{kfmt_tk(cu['week_used'])}/{kfmt_tk(cu['week_limit'])} · reset {fmt_dur(cu['week_reset_s'])} · {tag}"
            S["claude.session_pct"] = {
                "label": "CLAUDE 5h",
                "sub":   ses_sub,
                "value": cu["session_pct"], "raw": f"{cu['session_pct']*100:.0f}%",
                "kind":  "urgent",
            }
            S["claude.week_pct"] = {
                "label": "CLAUDE 7d",
                "sub":   wk_sub,
                "value": cu["week_pct"], "raw": f"{cu['week_pct']*100:.0f}%",
                "kind":  "urgent",
            }
            S["claude.session_reset"] = {
                "label": "5h RESET",
                "sub":   "session window closes",
                "value": 1.0 - min(1.0, cu["session_reset_s"] / (5*3600)),
                "raw":   fmt_dur(cu['session_reset_s']),
                "kind":  "count",
            }
            # add sonnet/opus weekly if oauth provided them
            # always include opus (user-requested even at 0%)
            if is_real and cu.get("opus_week_pct") is not None:
                S["claude.opus_week_pct"] = {
                    "label": "OPUS 7d",
                    "sub":   f"7d opus · live",
                    "value": cu["opus_week_pct"], "raw": f"{cu['opus_week_pct']*100:.0f}%",
                    "kind":  "urgent",
                }
            if is_real and "sonnet_week_pct" in cu and cu.get("sonnet_week_pct") is not None:
                S["claude.sonnet_week_pct"] = {
                    "label": "SONNET 7d",
                    "sub":   f"7d sonnet · live",
                    "value": cu["sonnet_week_pct"], "raw": f"{cu['sonnet_week_pct']*100:.0f}%",
                    "kind":  "urgent",
                }
        except Exception:
            pass

        # uptime
        try:
            with open("/proc/uptime") as f:
                up = float(f.read().split()[0])
            d = int(up // 86400); h = int((up % 86400) // 3600); m = int((up % 3600) // 60)
            S["uptime"] = {
                "label":"UPTIME", "sub":f"{d}d {h:02d}h {m:02d}m",
                "value": clamp(up / (30*86400)), "raw": f"{d}d {h}h", "kind": "count",
                "seconds": up,
            }
        except Exception: pass

        # text streams for text-list towers
        top_lines = ["PID    NAME            CPU% MEM"]
        for p in procs_out[:13]:
            pid = (p["sub"].split("pid ",1)[1].split(" ",1)[0] if "pid " in p["sub"] else "?").rjust(6)
            top_lines.append(f"{pid} {p['label'][:14].ljust(15)} {p['cpu']*100:4.1f} {p['mem_mb']:4.0f}M")

        # claude_all: dense text breakdown for the text-only landmark tower
        try:
            cu2 = claude_usage_summary()
            is_real2 = cu2.get("source") == "oauth"
            ses = cu2["session_pct"]*100
            wk  = cu2["week_pct"]*100
            ops = cu2.get("opus_week_pct",0)*100
            son = cu2.get("sonnet_week_pct",0)*100
            claude_all_lines = [
                "CLAUDE USAGE",
                f"source: {'live api' if is_real2 else 'transcript est'}",
                "",
                f"5h session",
                f"  used  {ses:5.1f}%",
                f"  left  {100-ses:5.1f}%",
                f"  reset {fmt_dur(cu2['session_reset_s'])}",
                "",
                f"7d window",
                f"  used  {wk:5.1f}%",
                f"  left  {100-wk:5.1f}%",
                f"  reset {fmt_dur(cu2['week_reset_s'])}",
                "",
                f"opus    7d  {ops:5.1f}%",
                f"sonnet  7d  {son:5.1f}%",
            ]
        except Exception:
            claude_all_lines = ["CLAUDE USAGE", "(unavailable)"]

        streams = {
            "top":       top_lines,
            "dmesg":     dmesg_lines(),
            "conn":      tcp_conn_lines(),
            "tokens":    claude_token_lines(),
            "claude_all": claude_all_lines,
            "urandom":   urandom_hex_lines(),
            "kernel":    kernel_info_lines(),
        }

        data = {"ts": time.time(), "stats": S, "procs": procs_out, "streams": streams}
        tmp = OUT.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, separators=(",", ":")))
        tmp.replace(OUT)

if __name__ == "__main__":
    main()
