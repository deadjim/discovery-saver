using System.Diagnostics;
using System.Net.NetworkInformation;
using System.Runtime.InteropServices;
using System.Text.Json;

namespace DiscoverySaver;

// Collects Windows system stats and serializes them to the data.json shape the
// web UI expects (see native/SCHEMA.md). State (counters, prev byte totals,
// per-process CPU times) is kept between ticks for rate/percent deltas.
internal sealed class Stats
{
    private readonly int _ncpu = Environment.ProcessorCount;
    private readonly PerformanceCounter?[] _cpuCores;
    private readonly PerformanceCounter? _cpuTotal;
    private PerformanceCounter? _diskRead, _diskWrite;

    private long _prevNetRx, _prevNetTx;
    private DateTime _prevNetAt = DateTime.UtcNow;
    private double _netPeak = 1_000_000, _diskPeak = 5_000_000;

    private Dictionary<int, (TimeSpan cpu, DateTime at)> _prevProc = new();
    private double _load1, _load5, _load15;
    private bool _loadInit;

    private readonly ClaudeUsage _claude = new();

    public Stats()
    {
        _cpuCores = new PerformanceCounter?[_ncpu];
        try
        {
            for (int i = 0; i < _ncpu; i++)
                _cpuCores[i] = new PerformanceCounter("Processor", "% Processor Time", i.ToString());
            _cpuTotal = new PerformanceCounter("Processor", "% Processor Time", "_Total");
            _diskRead = new PerformanceCounter("PhysicalDisk", "Disk Read Bytes/sec", "_Total");
            _diskWrite = new PerformanceCounter("PhysicalDisk", "Disk Write Bytes/sec", "_Total");
            // prime — first NextValue() is always 0
            _cpuTotal.NextValue();
            foreach (var c in _cpuCores) c?.NextValue();
            _diskRead.NextValue(); _diskWrite.NextValue();
        }
        catch { /* perf counters unavailable → those panels read 0 */ }
    }

    public string SnapshotJson()
    {
        var stats = new Dictionary<string, object?>();

        // ── CPU ─────────────────────────────────────────────
        double cpuTotal = Read(_cpuTotal) / 100.0;
        for (int i = 0; i < _ncpu; i++)
            stats[$"cpu.{i}"] = Stat(value: Clamp(Read(_cpuCores[i]) / 100.0));
        stats["cpu.total"] = Stat(label: "CPU AVG", sub: $"{cpuTotal * 100:0}% across {_ncpu}c",
                                   value: Clamp(cpuTotal), raw: $"{cpuTotal * 100:0}%", kind: "gauge");

        // ── memory ──────────────────────────────────────────
        var mem = new MEMORYSTATUSEX(); mem.dwLength = (uint)Marshal.SizeOf<MEMORYSTATUSEX>();
        ulong total = 0, avail = 0;
        if (GlobalMemoryStatusEx(ref mem)) { total = mem.ullTotalPhys; avail = mem.ullAvailPhys; }
        ulong used = total > avail ? total - avail : 0;
        double memFrac = total > 0 ? (double)used / total : 0;
        stats["mem.used"] = Stat(label: "MEM", sub: $"{Gb(used):0.0}G / {Gb(total):0.0}G",
                                 value: memFrac, raw: $"{Gb(used):0.0}G", kind: "gauge");

        // ── network (sum of up interfaces) ──────────────────
        long rx = 0, tx = 0;
        foreach (var ni in NetworkInterface.GetAllNetworkInterfaces())
        {
            if (ni.OperationalStatus != OperationalStatus.Up) continue;
            if (ni.NetworkInterfaceType is NetworkInterfaceType.Loopback or NetworkInterfaceType.Tunnel) continue;
            try { var s = ni.GetIPv4Statistics(); rx += s.BytesReceived; tx += s.BytesSent; } catch { }
        }
        var now = DateTime.UtcNow;
        double dt = Math.Max(0.1, (now - _prevNetAt).TotalSeconds);
        double rxps = Math.Max(0, (rx - _prevNetRx) / dt);
        double txps = Math.Max(0, (tx - _prevNetTx) / dt);
        if (_prevNetRx == 0) { rxps = txps = 0; }   // first sample
        _prevNetRx = rx; _prevNetTx = tx; _prevNetAt = now;
        _netPeak = Math.Max(_netPeak * 0.997, Math.Max(Math.Max(rxps, txps), 1_000_000));
        stats["net.dn"] = Stat(value: Clamp(rxps / _netPeak), raw: HumanBps(rxps));
        stats["net.up"] = Stat(value: Clamp(txps / _netPeak), raw: HumanBps(txps));

        // ── disk ────────────────────────────────────────────
        double dr = Read(_diskRead), dw = Read(_diskWrite);
        _diskPeak = Math.Max(_diskPeak * 0.997, Math.Max(Math.Max(dr, dw), 5_000_000));
        stats["disk.r"] = Stat(value: Clamp(dr / _diskPeak), raw: HumanBps(dr));
        stats["disk.w"] = Stat(value: Clamp(dw / _diskPeak), raw: HumanBps(dw));

        // ── load (synthesized: EWMA of cpuTotal*ncpu over ~1/5/15 min) ──
        double inst = cpuTotal * _ncpu;
        if (!_loadInit) { _load1 = _load5 = _load15 = inst; _loadInit = true; }
        _load1 += (1 - Math.Exp(-dt / 60)) * (inst - _load1);
        _load5 += (1 - Math.Exp(-dt / 300)) * (inst - _load5);
        _load15 += (1 - Math.Exp(-dt / 900)) * (inst - _load15);
        stats["load.1m"] = Stat(value: Clamp(_load1 / (_ncpu * 2)), raw: $"{_load1:0.00}");
        stats["load.5m"] = Stat(value: Clamp(_load5 / (_ncpu * 2)), raw: $"{_load5:0.00}");
        stats["load.15m"] = Stat(value: Clamp(_load15 / (_ncpu * 2)), raw: $"{_load15:0.00}");

        // ── TCP sockets ─────────────────────────────────────
        var conn = new List<(int rank, string text)>();
        int est = 0, tw = 0, total = 0;
        try
        {
            var props = IPGlobalProperties.GetIPGlobalProperties();
            foreach (var c in props.GetActiveTcpConnections())
            {
                total++;
                if (c.State == TcpState.Established) { est++; conn.Add((0, $"EST {c.RemoteEndPoint}")); }
                else if (c.State == TcpState.TimeWait) { tw++; conn.Add((2, $"TW {c.RemoteEndPoint}")); }
            }
            foreach (var l in props.GetActiveTcpListeners()) { total++; conn.Add((1, $"LSN :{l.Port}")); }
        }
        catch { }
        conn.Sort((a, b) => a.rank != b.rank ? a.rank.CompareTo(b.rank) : string.CompareOrdinal(a.text, b.text));
        var connLines = conn.Take(60).Select(c => c.text).ToList();
        if (connLines.Count == 0) connLines.Add("(no sockets)");
        stats["tcp.est"] = Stat(raw: est.ToString());
        stats["tcp.tw"] = Stat(raw: tw.ToString());
        stats["tcp.total"] = Stat(raw: total.ToString());

        // ── processes (top by CPU) ──────────────────────────
        var procs = new List<Dictionary<string, object?>>();
        var newProc = new Dictionary<int, (TimeSpan, DateTime)>();
        int threadCount = 0;
        foreach (var p in Process.GetProcesses())
        {
            try
            {
                TimeSpan ct = p.TotalProcessorTime; DateTime at = DateTime.UtcNow;
                newProc[p.Id] = (ct, at);
                threadCount += p.Threads.Count;
                double cpu = 0;
                if (_prevProc.TryGetValue(p.Id, out var prev))
                {
                    double d = (at - prev.Item2).TotalSeconds;
                    if (d > 0) cpu = (ct - prev.Item1).TotalSeconds / d / _ncpu;
                }
                double memMb = p.WorkingSet64 / (1024.0 * 1024.0);
                procs.Add(new()
                {
                    ["label"] = p.ProcessName, ["cpu"] = Clamp(cpu),
                    ["mem_mb"] = Math.Round(memMb), ["sub"] = $"pid {p.Id}  {memMb:0}M  cpu {cpu * 100:0.0}%",
                });
            }
            catch { }
            finally { p.Dispose(); }
        }
        _prevProc = newProc;
        procs.Sort((a, b) => ((double)b["cpu"]!).CompareTo((double)a["cpu"]!));
        var topProcs = procs.Take(24).ToList();
        stats["procs.running"] = Stat(sub: $"{newProc.Count} procs · {threadCount} threads");

        // ── uptime ──────────────────────────────────────────
        double up = Environment.TickCount64 / 1000.0;
        int d1 = (int)(up / 86400), h1 = (int)(up % 86400 / 3600), m1 = (int)(up % 3600 / 60);
        stats["uptime"] = Stat(label: "UPTIME", sub: $"{d1}d {h1:00}h {m1:00}m",
                               value: Clamp(up / (30 * 86400)), raw: $"{d1}d {h1}h", kind: "count", seconds: up);

        // ── Claude quota (cached, refreshed in background) ──
        var cu = _claude.Current();
        if (cu != null)
        {
            stats["claude.session_pct"] = Stat(value: cu.SessionPct, raw: $"{cu.SessionPct * 100:0}%",
                sub: $"reset in {cu.SessionReset} · live", kind: "urgent");
            stats["claude.opus_week_pct"] = Stat(value: cu.OpusPct, raw: $"{cu.OpusPct * 100:0}%", sub: "7d opus · live", kind: "urgent");
            stats["claude.sonnet_week_pct"] = Stat(value: cu.SonnetPct, raw: $"{cu.SonnetPct * 100:0}%", sub: "7d sonnet · live", kind: "urgent");
        }

        var root = new Dictionary<string, object?>
        {
            ["ts"] = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() / 1000.0,
            ["stats"] = stats,
            ["procs"] = topProcs,
            ["streams"] = new Dictionary<string, object?> { ["conn"] = connLines },
        };
        return JsonSerializer.Serialize(root);
    }

    // ── helpers ──
    private static double Read(PerformanceCounter? c) { try { return c?.NextValue() ?? 0; } catch { return 0; } }
    private static double Clamp(double v) => v < 0 ? 0 : v > 1 ? 1 : v;
    private static double Gb(ulong b) => b / 1e9;
    private static string HumanBps(double b) =>
        b >= 1e9 ? $"{b / 1e9:0.0}G/s" : b >= 1e6 ? $"{b / 1e6:0.0}M/s" : b >= 1e3 ? $"{b / 1e3:0.0}K/s" : $"{b:0}B/s";

    private static Dictionary<string, object?> Stat(double? value = null, string? raw = null, string? sub = null,
        string? label = null, string? kind = null, double? seconds = null)
    {
        var d = new Dictionary<string, object?>();
        if (label != null) d["label"] = label;
        if (sub != null) d["sub"] = sub;
        if (value != null) d["value"] = value;
        if (raw != null) d["raw"] = raw;
        if (kind != null) d["kind"] = kind;
        if (seconds != null) d["seconds"] = seconds;
        return d;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct MEMORYSTATUSEX
    {
        public uint dwLength, dwMemoryLoad;
        public ulong ullTotalPhys, ullAvailPhys, ullTotalPageFile, ullAvailPageFile, ullTotalVirtual, ullAvailVirtual, ullAvailExtendedVirtual;
    }
    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GlobalMemoryStatusEx(ref MEMORYSTATUSEX lpBuffer);
}
