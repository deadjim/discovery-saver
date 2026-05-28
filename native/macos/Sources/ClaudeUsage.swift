import Foundation

// Reads the Claude Code OAuth token from ~/.claude/.credentials.json and polls
// Anthropic's subscription usage endpoint on a background timer (the endpoint
// rate-limits → every 5 min). current() returns the last cached snapshot
// without blocking the saver's animation thread.
final class ClaudeUsage {
    static let shared = ClaudeUsage()

    struct Snapshot { let session: Double; let opus: Double; let sonnet: Double; let reset: String }

    private let lock = NSLock()
    private var _last: Snapshot?
    private var timer: Timer?

    private init() {
        refresh()
        timer = Timer.scheduledTimer(withTimeInterval: 300, repeats: true) { [weak self] _ in self?.refresh() }
    }

    func current() -> Snapshot? { lock.lock(); defer { lock.unlock() }; return _last }

    private func refresh() {
        let path = (NSHomeDirectory() as NSString).appendingPathComponent(".claude/.credentials.json")
        guard let data = FileManager.default.contents(atPath: path),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let oauth = obj["claudeAiOauth"] as? [String: Any],
              let token = oauth["accessToken"] as? String, !token.isEmpty else { return }

        var req = URLRequest(url: URL(string: "https://api.anthropic.com/api/oauth/usage")!)
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        req.setValue("oauth-2025-04-20", forHTTPHeaderField: "anthropic-beta")
        req.setValue("claude-cli/2.1.143", forHTTPHeaderField: "User-Agent")
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        req.timeoutInterval = 6

        URLSession.shared.dataTask(with: req) { [weak self] data, _, _ in
            guard let self, let data,
                  let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
            let snap = Snapshot(
                session: self.util(root, "five_hour"),
                opus: self.util(root, "seven_day_opus"),
                sonnet: self.util(root, "seven_day_sonnet"),
                reset: self.resetIn(root, "five_hour"))
            self.lock.lock(); self._last = snap; self.lock.unlock()
        }.resume()
    }

    private func util(_ root: [String: Any], _ key: String) -> Double {
        guard let o = root[key] as? [String: Any], let u = o["utilization"] as? Double else { return 0 }
        return u / 100.0
    }

    private func resetIn(_ root: [String: Any], _ key: String) -> String {
        guard let o = root[key] as? [String: Any], let s = o["resets_at"] as? String else { return "—" }
        let fmt = ISO8601DateFormatter()
        guard let when = fmt.date(from: s) else { return "—" }
        let secs = max(0, when.timeIntervalSinceNow)
        if secs >= 86400 { return "\(Int(secs/86400))d \(Int(secs.truncatingRemainder(dividingBy: 86400)/3600))h" }
        if secs >= 3600  { return "\(Int(secs/3600))h \(String(format: "%02d", Int(secs.truncatingRemainder(dividingBy: 3600)/60)))m" }
        return "\(Int(secs/60))m"
    }
}
