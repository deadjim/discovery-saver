#!/usr/bin/env python3
"""hal-kiosk-feed — data feed + static server for the HAL browser kiosk (macOS).

Unlike the native DiscoverySaver.saver (which runs inside Apple's sandboxed
legacyScreenSaver.appex and is suppressed while AirPlay mirroring is active), the
kiosk is a plain fullscreen Chrome window — so it can NOT be blocked by the
AirPlay display-sleep assertion, and it can read every host stat directly.

To avoid duplicating the tested quota/keychain/disk/tcp/proc collectors, this
feeder REUSES the running discovery-statsd sidecar (127.0.0.1:17624) for those
sandbox-flavoured bits + the Claude quota, and adds the host stats a browser
needs (CPU per-core, MEM, NET, LOAD, UPTIME). It serves hal.html + /data.json on
127.0.0.1:PORT; hal.html fetches data.json each tick (the Linux/web code path).
"""
import ctypes, json, os, re, subprocess, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO   = os.path.expanduser("~/discovery-saver")
PORT   = 8733
STATSD = "http://127.0.0.1:17624"
NCPU   = max(1, os.cpu_count() or 1)
TICK   = 1.0
PAUSE_FLAG = "/tmp/hal-kiosk.pause"   # touched on Escape/__quit__; watchdog honors it

def human_bps(b):
    if b >= 1e9: return f"{b/1e9:.1f}G/s"
    if b >= 1e6: return f"{b/1e6:.1f}M/s"
    if b >= 1e3: return f"{b/1e3:.1f}K/s"
    return f"{int(b)}B/s"

# ── CPU: per-core + total via Mach host_processor_info (ctypes) ────────────────
_libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
_PROCESSOR_CPU_LOAD_INFO = 2
_CPU_STATE_MAX = 4
_CPU_USER, _CPU_SYS, _CPU_IDLE, _CPU_NICE = 0, 1, 2, 3
try:
    _libc.mach_host_self.restype = ctypes.c_uint
    _libc.host_processor_info.restype = ctypes.c_int
    _libc.host_processor_info.argtypes = [
        ctypes.c_uint, ctypes.c_int, ctypes.POINTER(ctypes.c_uint),
        ctypes.POINTER(ctypes.POINTER(ctypes.c_int)), ctypes.POINTER(ctypes.c_uint)]
    _libc.vm_deallocate.restype = ctypes.c_int
    _libc.vm_deallocate.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.c_size_t]
    _TASK_SELF = ctypes.c_uint.in_dll(_libc, "mach_task_self_").value
    _CPU_CTYPES_OK = True
except Exception:
    _CPU_CTYPES_OK = False

_prev_cpu = None  # list of (user,sys,idle,nice) per core

def _cpu_ticks():
    ncpu = ctypes.c_uint(0)
    info = ctypes.POINTER(ctypes.c_int)()
    cnt = ctypes.c_uint(0)
    kr = _libc.host_processor_info(_libc.mach_host_self(), _PROCESSOR_CPU_LOAD_INFO,
                                   ctypes.byref(ncpu), ctypes.byref(info), ctypes.byref(cnt))
    if kr != 0:
        raise OSError("host_processor_info kr=%d" % kr)
    n = ncpu.value
    flat = [info[i] for i in range(n * _CPU_STATE_MAX)]
    _libc.vm_deallocate(_TASK_SELF, ctypes.cast(info, ctypes.c_void_p),
                        cnt.value * ctypes.sizeof(ctypes.c_int))
    return [tuple(flat[c*_CPU_STATE_MAX:(c+1)*_CPU_STATE_MAX]) for c in range(n)]

def cpu_stats():
    global _prev_cpu
    out = {}
    if _CPU_CTYPES_OK:
        try:
            cur = _cpu_ticks()
            if _prev_cpu and len(_prev_cpu) == len(cur):
                busies = []
                for i, (u, s, idle, nice) in enumerate(cur):
                    pu, ps, pi, pn = _prev_cpu[i]
                    dtot = (u-pu)+(s-ps)+(idle-pi)+(nice-pn)
                    dbusy = (u-pu)+(s-ps)+(nice-pn)
                    frac = (dbusy/dtot) if dtot > 0 else 0.0
                    frac = min(1.0, max(0.0, frac))
                    busies.append(frac)
                    out[f"cpu.{i}"] = {"label": f"CPU{i}", "sub": f"{int(frac*100)}% busy",
                                       "value": frac, "raw": f"{int(frac*100)}%", "kind": "gauge"}
                avg = sum(busies)/len(busies) if busies else 0.0
                out["cpu.total"] = {"label": "CPU AVG", "sub": f"{int(avg*100)}% across {len(busies)}c",
                                    "value": avg, "raw": f"{int(avg*100)}%", "kind": "gauge"}
            _prev_cpu = cur
            if out:
                return out
        except Exception:
            pass
    # fallback: aggregate total from `top`, uniform per-core bars
    try:
        t = subprocess.run(["top", "-l", "2", "-n", "0"], capture_output=True, text=True, timeout=6).stdout
        line = [l for l in t.splitlines() if l.startswith("CPU usage")][-1]
        u = float(re.search(r"([\d.]+)% user", line).group(1))
        s = float(re.search(r"([\d.]+)% sys", line).group(1))
        frac = min(1.0, (u+s)/100.0)
        for i in range(NCPU):
            out[f"cpu.{i}"] = {"label": f"CPU{i}", "value": frac, "raw": f"{int(frac*100)}%", "kind": "gauge"}
        out["cpu.total"] = {"label": "CPU AVG", "sub": f"{int(frac*100)}% across {NCPU}c",
                            "value": frac, "raw": f"{int(frac*100)}%", "kind": "gauge"}
    except Exception:
        pass
    return out

# ── MEM (vm_stat + hw.memsize) ────────────────────────────────────────────────
def mem_stats():
    try:
        total = int(subprocess.run(["sysctl", "-n", "hw.memsize"],
                                   capture_output=True, text=True, timeout=4).stdout)
        vm = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=4).stdout
        pg = 4096
        m = re.search(r"page size of (\d+)", vm)
        if m: pg = int(m.group(1))
        def pages(name):
            mm = re.search(re.escape(name) + r":\s+(\d+)\.", vm)
            return int(mm.group(1)) if mm else 0
        used = (pages("Pages active") + pages("Pages wired down")
                + pages("Pages occupied by compressor")) * pg
        val = min(1.0, used/total) if total else 0.0
        return {"mem.used": {"label": "MEM", "sub": f"{used/1e9:.1f}G / {total/1e9:.1f}G",
                             "value": val, "raw": f"{used/1e9:.1f}G", "kind": "gauge"}}
    except Exception:
        return {}

# ── NET (netstat -ib cumulative counters → per-sec deltas) ─────────────────────
_prev_net = None  # (ibytes, obytes, t)

def net_stats():
    global _prev_net
    try:
        out = subprocess.run(["netstat", "-ib"], capture_output=True, text=True, timeout=4).stdout
    except Exception:
        return {}
    ib = ob = 0
    for line in out.splitlines():
        f = line.split()
        if len(f) < 11 or f[0] == "lo0":
            continue
        if not f[2].startswith("<Link"):   # one canonical row per iface
            continue
        try:
            ib += int(f[6]); ob += int(f[9])
        except (ValueError, IndexError):
            continue
    now = time.time(); rx = tx = 0.0
    if _prev_net:
        dt = max(0.1, now - _prev_net[2])
        rx = max(0.0, (ib - _prev_net[0]) / dt)
        tx = max(0.0, (ob - _prev_net[1]) / dt)
    _prev_net = (ib, ob, now)
    return {
        "net.dn": {"label": "NET ▼", "sub": f"{human_bps(rx)}  all ifaces",
                   "value": min(1.0, rx/1e7), "raw": human_bps(rx), "kind": "rate"},
        "net.up": {"label": "NET ▲", "sub": f"{human_bps(tx)}  all ifaces",
                   "value": min(1.0, tx/1e7), "raw": human_bps(tx), "kind": "rate"},
    }

# ── LOAD (sysctl vm.loadavg) ──────────────────────────────────────────────────
def load_stats():
    try:
        la = subprocess.run(["sysctl", "-n", "vm.loadavg"],
                            capture_output=True, text=True, timeout=4).stdout
        nums = re.findall(r"[\d.]+", la)[:3]
        out = {}
        for k, v in zip(["1m", "5m", "15m"], nums):
            out["load." + k] = {"label": f"LOAD {k}", "sub": v,
                                "value": min(1.0, float(v)/NCPU), "raw": v, "kind": "load"}
        return out
    except Exception:
        return {}

# ── UPTIME (sysctl kern.boottime) ─────────────────────────────────────────────
def uptime_stats():
    try:
        bt = subprocess.run(["sysctl", "-n", "kern.boottime"],
                            capture_output=True, text=True, timeout=4).stdout
        m = re.search(r"sec = (\d+)", bt)
        if not m: return {}
        up = time.time() - int(m.group(1))
        d, h, mi = int(up//86400), int(up % 86400//3600), int(up % 3600//60)
        return {"uptime": {"label": "UPTIME", "sub": f"{d}d {h:02d}h {mi:02d}m",
                           "value": 1.0, "raw": f"{d}d {h}h", "kind": "count", "seconds": up}}
    except Exception:
        return {}

# ── merge: statsd base (disk/tcp/procs/quota/conn) + host stats ────────────────
def base_payload():
    try:
        with urllib.request.urlopen(STATSD, timeout=2) as r:
            d = json.loads(r.read())
            if isinstance(d, dict) and "stats" in d:
                d.setdefault("procs", []); d.setdefault("streams", {"conn": []})
                return d
    except Exception:
        pass
    return {"ts": time.time(), "stats": {}, "procs": [], "streams": {"conn": []}}

def build():
    p = base_payload()
    s = p["stats"]
    s.update(cpu_stats()); s.update(mem_stats()); s.update(net_stats())
    s.update(load_stats()); s.update(uptime_stats())
    p["ts"] = time.time()
    return p

# ── HTTP: /data.json (live) + static hal.html/assets + /__quit__ ──────────────
_latest = json.dumps({"ts": 0, "stats": {}, "procs": [], "streams": {"conn": []}}).encode()
_lock = threading.Lock()

_STATIC = {"/": "hal.html", "/hal.html": "hal.html", "/hal-icon.svg": "hal-icon.svg"}
_CT = {".html": "text/html; charset=utf-8", ".svg": "image/svg+xml", ".json": "application/json"}

class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try: self.wfile.write(body)
        except Exception: pass

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/data.json":
            with _lock: body = _latest
            return self._send(200, body, "application/json")
        if path == "/__quit__":
            try: open(PAUSE_FLAG, "w").write(str(int(time.time())))
            except Exception: pass
            return self._send(200, b"ok", "text/plain")
        if path in _STATIC:
            fp = os.path.join(REPO, _STATIC[path])
            try:
                with open(fp, "rb") as f: body = f.read()
                ext = os.path.splitext(fp)[1]
                return self._send(200, body, _CT.get(ext, "application/octet-stream"))
            except Exception:
                return self._send(404, b"not found", "text/plain")
        return self._send(404, b"not found", "text/plain")

    def log_message(self, *a):
        pass

def serve():
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()

def main():
    global _latest
    threading.Thread(target=serve, daemon=True).start()
    while True:
        try:
            payload = json.dumps(build()).encode()
            with _lock: _latest = payload
        except Exception:
            pass
        time.sleep(TICK)

if __name__ == "__main__":
    main()
