import Foundation
import Darwin

// Native macOS stats → the data.json shape the web UI expects (see
// native/SCHEMA.md). CPU/mem/net/load/uptime/processes are real; disk I/O and
// the TCP socket table are stubbed in v1 (IOKit / libproc socket enumeration
// are sizeable; tracked as TODO). State is kept between ticks for deltas.
final class Stats {

    private let ncpu = max(1, ProcessInfo.processInfo.activeProcessorCount)
    private var prevCPU: [[UInt32]] = []
    private var prevNet: (rx: UInt64, tx: UInt64, at: Double)?
    private var prevProc: [pid_t: (cpuNs: UInt64, at: Double)] = [:]
    private var netPeak: Double = 1_000_000
    private let claude = ClaudeUsage.shared
    private let sidecar = SidecarClient()

    func snapshotJSON() -> String? {
        var stats: [String: Any] = [:]

        // ── CPU per core + total ──
        let cores = cpuPerCore()
        var busy = 0.0
        for (i, v) in cores.enumerated() { stats["cpu.\(i)"] = ["value": v]; busy += v }
        let cpuTotal = cores.isEmpty ? 0 : busy / Double(cores.count)
        stats["cpu.total"] = ["label": "CPU AVG", "sub": "\(Int(cpuTotal*100))% across \(cores.count)c",
                              "value": cpuTotal, "raw": "\(Int(cpuTotal*100))%", "kind": "gauge"]

        // ── memory ──
        let (used, total) = memUsed()
        let memFrac = total > 0 ? Double(used) / Double(total) : 0
        stats["mem.used"] = ["label": "MEM", "sub": String(format: "%.1fG / %.1fG", gb(used), gb(total)),
                             "value": memFrac, "raw": String(format: "%.1fG", gb(used)), "kind": "gauge"]

        // ── network ──
        let (rx, tx) = netBytes()
        let now = Date().timeIntervalSince1970
        var rxps = 0.0, txps = 0.0
        if let p = prevNet {
            let dt = max(0.1, now - p.at)
            rxps = max(0, Double(rx &- p.rx) / dt)
            txps = max(0, Double(tx &- p.tx) / dt)
        }
        prevNet = (rx, tx, now)
        netPeak = max(netPeak * 0.997, max(max(rxps, txps), 1_000_000))
        stats["net.dn"] = ["value": clamp(rxps / netPeak), "raw": humanBps(rxps)]
        stats["net.up"] = ["value": clamp(txps / netPeak), "raw": humanBps(txps)]

        // ── disk (TODO: IOKit block-storage stats) ──
        stats["disk.r"] = ["value": 0, "raw": "—"]
        stats["disk.w"] = ["value": 0, "raw": "—"]

        // ── load average (real on macOS) ──
        var la = [Double](repeating: 0, count: 3)
        getloadavg(&la, 3)
        stats["load.1m"]  = ["value": clamp(la[0] / Double(ncpu * 2)), "raw": String(format: "%.2f", la[0])]
        stats["load.5m"]  = ["value": clamp(la[1] / Double(ncpu * 2)), "raw": String(format: "%.2f", la[1])]
        stats["load.15m"] = ["value": clamp(la[2] / Double(ncpu * 2)), "raw": String(format: "%.2f", la[2])]

        // ── processes ──
        let (procs, procCount) = topProcs()
        stats["procs.running"] = ["sub": "\(procCount) procs"]

        // ── TCP (TODO: libproc socket enumeration) ──
        stats["tcp.est"] = ["raw": "0"]
        stats["tcp.tw"] = ["raw": "0"]
        stats["tcp.total"] = ["raw": "0"]
        let connLines = ["—   socket table: macOS TODO"]

        // ── uptime ──
        let up = uptimeSeconds()
        let d = Int(up / 86400), h = Int(up.truncatingRemainder(dividingBy: 86400) / 3600), m = Int(up.truncatingRemainder(dividingBy: 3600) / 60)
        stats["uptime"] = ["label": "UPTIME", "sub": String(format: "%dd %02dh %02dm", d, h, m),
                           "value": clamp(up / (30 * 86400)), "raw": "\(d)d \(h)h", "kind": "count", "seconds": up]

        // ── Claude quota ──
        if let cu = claude.current() {
            stats["claude.session_pct"]     = ["value": cu.session, "raw": "\(Int(cu.session*100))%", "sub": "reset in \(cu.reset) · live", "kind": "urgent"]
            stats["claude.opus_week_pct"]   = ["value": cu.opus,    "raw": "\(Int(cu.opus*100))%",    "sub": "7d opus · live", "kind": "urgent"]
            stats["claude.sonnet_week_pct"] = ["value": cu.sonnet,  "raw": "\(Int(cu.sonnet*100))%",  "sub": "7d sonnet · live", "kind": "urgent"]
        }

        var root: [String: Any] = [
            "ts": now, "stats": stats, "procs": procs,
            "streams": ["conn": connLines],
        ]
        // Overlay the out-of-sandbox sidecar (procs/tcp/disk/quota) written by
        // discovery-statsd — the pieces this sandboxed process can't collect.
        mergeSidecar(into: &root)
        guard let data = try? JSONSerialization.data(withJSONObject: root) else { return nil }
        return String(data: data, encoding: .utf8)
    }

    // ── sidecar overlay ──
    // discovery-statsd (a normal LaunchAgent, unsandboxed) serves real
    // procs/tcp/disk/quota over http://127.0.0.1:17624. SidecarClient polls it
    // in the background; here we overlay those keys onto the native snapshot. If
    // the daemon is down / the last fetch is stale (>10s) we fall back to the
    // native (stubbed) values so panels never freeze.
    private func mergeSidecar(into root: inout [String: Any]) {
        guard let side = sidecar.latest(),
              let ts = side["ts"] as? Double,
              Date().timeIntervalSince1970 - ts < 10 else { return }

        if var stats = root["stats"] as? [String: Any],
           let sstats = side["stats"] as? [String: Any] {
            for (k, v) in sstats { stats[k] = v }
            root["stats"] = stats
        }
        if let procs = side["procs"] as? [[String: Any]], !procs.isEmpty {
            root["procs"] = procs
        }
        if let streams = side["streams"] as? [String: Any],
           let conn = streams["conn"] as? [String], !conn.isEmpty {
            root["streams"] = ["conn": conn]
        }
    }

    // ── CPU ticks via host_processor_info ──
    private func cpuPerCore() -> [Double] {
        var info: processor_info_array_t?
        var infoCount: mach_msg_type_number_t = 0
        var cpus: natural_t = 0
        let kr = host_processor_info(mach_host_self(), PROCESSOR_CPU_LOAD_INFO, &cpus, &info, &infoCount)
        guard kr == KERN_SUCCESS, let info else { return [] }
        defer {
            vm_deallocate(mach_task_self_, vm_address_t(UInt(bitPattern: UnsafeRawPointer(info))),
                          vm_size_t(infoCount) * vm_size_t(MemoryLayout<integer_t>.stride))
        }
        let states = Int(CPU_STATE_MAX)
        var result: [Double] = [], newTicks: [[UInt32]] = []
        for i in 0..<Int(cpus) {
            let b = i * states
            let user = UInt32(bitPattern: info[b + Int(CPU_STATE_USER)])
            let sys  = UInt32(bitPattern: info[b + Int(CPU_STATE_SYSTEM)])
            let idle = UInt32(bitPattern: info[b + Int(CPU_STATE_IDLE)])
            let nice = UInt32(bitPattern: info[b + Int(CPU_STATE_NICE)])
            newTicks.append([user, sys, idle, nice])
            if i < prevCPU.count {
                let p = prevCPU[i]
                let du = Double(user &- p[0]), ds = Double(sys &- p[1]), di = Double(idle &- p[2]), dn = Double(nice &- p[3])
                let bsy = du + ds + dn, tot = bsy + di
                result.append(tot > 0 ? bsy / tot : 0)
            } else { result.append(0) }
        }
        prevCPU = newTicks
        return result
    }

    // ── memory via host_statistics64 + sysctl hw.memsize ──
    private func memUsed() -> (used: UInt64, total: UInt64) {
        var total: UInt64 = 0; var sz = MemoryLayout<UInt64>.size
        sysctlbyname("hw.memsize", &total, &sz, nil, 0)
        var pageSize: vm_size_t = 0
        host_page_size(mach_host_self(), &pageSize)
        var vm = vm_statistics64_data_t()
        var count = mach_msg_type_number_t(MemoryLayout<vm_statistics64_data_t>.stride / MemoryLayout<integer_t>.stride)
        let kr = withUnsafeMutablePointer(to: &vm) {
            $0.withMemoryRebound(to: integer_t.self, capacity: Int(count)) {
                host_statistics64(mach_host_self(), HOST_VM_INFO64, $0, &count)
            }
        }
        guard kr == KERN_SUCCESS else { return (0, total) }
        let ps = UInt64(pageSize)
        let avail = (UInt64(vm.free_count) + UInt64(vm.inactive_count)) * ps
        return (total > avail ? total - avail : 0, total)
    }

    // ── per-interface byte counters via getifaddrs ──
    private func netBytes() -> (rx: UInt64, tx: UInt64) {
        var rx: UInt64 = 0, tx: UInt64 = 0
        var ifap: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&ifap) == 0 else { return (0, 0) }
        defer { freeifaddrs(ifap) }
        var ptr = ifap
        while let cur = ptr {
            if let addr = cur.pointee.ifa_addr, addr.pointee.sa_family == UInt8(AF_LINK) {
                let name = String(cString: cur.pointee.ifa_name)
                if !name.hasPrefix("lo"), let d = cur.pointee.ifa_data?.assumingMemoryBound(to: if_data.self) {
                    rx += UInt64(d.pointee.ifi_ibytes)
                    tx += UInt64(d.pointee.ifi_obytes)
                }
            }
            ptr = cur.pointee.ifa_next
        }
        return (rx, tx)
    }

    // ── uptime via kern.boottime ──
    private func uptimeSeconds() -> Double {
        var bt = timeval(); var sz = MemoryLayout<timeval>.size
        if sysctlbyname("kern.boottime", &bt, &sz, nil, 0) == 0, bt.tv_sec != 0 {
            return max(0, Date().timeIntervalSince1970 - Double(bt.tv_sec))
        }
        return 0
    }

    // ── top processes via libproc ──
    private func topProcs() -> ([[String: Any]], Int) {
        let cap = 8192
        var pids = [pid_t](repeating: 0, count: cap)
        let n = proc_listpids(UInt32(PROC_ALL_PIDS), 0, &pids, Int32(cap * MemoryLayout<pid_t>.size))
        let count = max(0, Int(n) / MemoryLayout<pid_t>.size)
        let now = Date().timeIntervalSince1970
        var out: [(cpu: Double, mem: Double, name: String, pid: pid_t)] = []
        var newTimes: [pid_t: (UInt64, Double)] = [:]
        for i in 0..<count {
            let pid = pids[i]; if pid <= 0 { continue }
            var ti = proc_taskinfo()
            let r = proc_pidinfo(pid, PROC_PIDTASKINFO, 0, &ti, Int32(MemoryLayout<proc_taskinfo>.size))
            if r <= 0 { continue }
            let cpuNs = ti.pti_total_user &+ ti.pti_total_system   // nanoseconds
            var cpu = 0.0
            if let prev = prevProc[pid] {
                let dt = now - prev.at
                if dt > 0 { cpu = (Double(cpuNs &- prev.cpuNs) / 1e9) / dt / Double(ncpu) }
            }
            newTimes[pid] = (cpuNs, now)
            var nameBuf = [CChar](repeating: 0, count: 256)
            proc_name(pid, &nameBuf, 255)
            let name = String(cString: nameBuf)
            out.append((cpu, Double(ti.pti_resident_size) / (1024 * 1024), name.isEmpty ? "pid\(pid)" : name, pid))
        }
        prevProc = newTimes
        out.sort { $0.cpu > $1.cpu }
        let top: [[String: Any]] = out.prefix(24).map {
            ["label": $0.name, "cpu": clamp($0.cpu), "mem_mb": Int($0.mem),
             "sub": "pid \($0.pid)  \(Int($0.mem))M  cpu \(String(format: "%.1f", $0.cpu * 100))%"]
        }
        return (top, count)
    }

    // ── helpers ──
    private func clamp(_ v: Double) -> Double { v < 0 ? 0 : v > 1 ? 1 : v }
    private func gb(_ b: UInt64) -> Double { Double(b) / 1e9 }
    private func humanBps(_ b: Double) -> String {
        if b >= 1e9 { return String(format: "%.1fG/s", b / 1e9) }
        if b >= 1e6 { return String(format: "%.1fM/s", b / 1e6) }
        if b >= 1e3 { return String(format: "%.1fK/s", b / 1e3) }
        return String(format: "%.0fB/s", b)
    }
}

// Polls the discovery-statsd sidecar over localhost on a 1s background timer and
// caches the last successful JSON object. Outbound/localhost network works from
// inside the legacyScreenSaver sandbox (unlike writes to the container), so this
// is how the out-of-sandbox procs/tcp/disk/quota reach the saver.
final class SidecarClient {
    private let url = URL(string: "http://127.0.0.1:17624/")!
    private let lock = NSLock()
    private var _cached: [String: Any]?
    private var timer: Timer?

    init() {
        fetch()
        timer = Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { [weak self] _ in self?.fetch() }
    }

    func latest() -> [String: Any]? { lock.lock(); defer { lock.unlock() }; return _cached }

    private func fetch() {
        var req = URLRequest(url: url)
        req.timeoutInterval = 3
        req.cachePolicy = .reloadIgnoringLocalCacheData
        URLSession.shared.dataTask(with: req) { [weak self] data, _, _ in
            guard let self, let data,
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
            self.lock.lock(); self._cached = obj; self.lock.unlock()
        }.resume()
    }
}
