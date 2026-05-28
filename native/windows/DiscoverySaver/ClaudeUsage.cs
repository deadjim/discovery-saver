using System.Net.Http;
using System.Net.Http.Headers;
using System.Text.Json;

namespace DiscoverySaver;

// Reads the Claude Code OAuth token from %USERPROFILE%\.claude\.credentials.json
// and polls Anthropic's subscription usage endpoint. Refreshed on a background
// timer (the endpoint rate-limits, so every 5 min); SnapshotJson reads the last
// cached result without blocking the UI thread.
internal sealed class ClaudeUsage
{
    public sealed record Snapshot(double SessionPct, double OpusPct, double SonnetPct, string SessionReset);

    private static readonly HttpClient Http = new() { Timeout = TimeSpan.FromSeconds(6) };
    private volatile Snapshot? _last;
    private readonly System.Threading.Timer _timer;

    public ClaudeUsage()
    {
        _timer = new System.Threading.Timer(async _ => await Refresh(), null,
            TimeSpan.Zero, TimeSpan.FromMinutes(5));
    }

    public Snapshot? Current() => _last;

    private async Task Refresh()
    {
        try
        {
            string credPath = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),
                ".claude", ".credentials.json");
            if (!File.Exists(credPath)) return;

            using var doc = JsonDocument.Parse(await File.ReadAllTextAsync(credPath));
            string? token = doc.RootElement.TryGetProperty("claudeAiOauth", out var o)
                && o.TryGetProperty("accessToken", out var t) ? t.GetString() : null;
            if (string.IsNullOrEmpty(token)) return;

            using var req = new HttpRequestMessage(HttpMethod.Get, "https://api.anthropic.com/api/oauth/usage");
            req.Headers.Authorization = new AuthenticationHeaderValue("Bearer", token);
            req.Headers.Add("anthropic-beta", "oauth-2025-04-20");
            req.Headers.UserAgent.ParseAdd("claude-cli/2.1.143");
            req.Headers.Accept.ParseAdd("application/json");

            using var resp = await Http.SendAsync(req);
            if (!resp.IsSuccessStatusCode) return;
            using var usage = JsonDocument.Parse(await resp.Content.ReadAsStringAsync());
            var root = usage.RootElement;

            _last = new Snapshot(
                SessionPct: Util(root, "five_hour"),
                OpusPct: Util(root, "seven_day_opus"),
                SonnetPct: Util(root, "seven_day_sonnet"),
                SessionReset: ResetIn(root, "five_hour"));
        }
        catch { /* leave the previous snapshot in place */ }
    }

    private static double Util(JsonElement root, string key) =>
        root.TryGetProperty(key, out var o) && o.TryGetProperty("utilization", out var u)
            ? u.GetDouble() / 100.0 : 0;

    private static string ResetIn(JsonElement root, string key)
    {
        if (root.TryGetProperty(key, out var o) && o.TryGetProperty("resets_at", out var r)
            && DateTimeOffset.TryParse(r.GetString(), out var when))
        {
            var s = when - DateTimeOffset.UtcNow;
            if (s.TotalSeconds < 0) s = TimeSpan.Zero;
            if (s.TotalDays >= 1) return $"{(int)s.TotalDays}d {s.Hours}h";
            if (s.TotalHours >= 1) return $"{(int)s.TotalHours}h {s.Minutes:00}m";
            return $"{(int)s.TotalMinutes}m";
        }
        return "—";
    }
}
