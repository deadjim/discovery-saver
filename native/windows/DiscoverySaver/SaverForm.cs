using System.Runtime.InteropServices;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace DiscoverySaver;

// A borderless window (one per monitor in /s, or parented into the preview
// pane) that hosts a WebView2 rendering the bundled hal.html, and pushes a
// fresh stats snapshot into the page every second via window.HALsetData.
internal sealed class SaverForm : Form
{
    private readonly WebView2 _web = new();
    private readonly System.Windows.Forms.Timer _timer = new() { Interval = 1000 };
    private readonly Stats _stats = new();
    private readonly bool _preview;
    private bool _ready;

    public SaverForm(Rectangle bounds, bool preview, IntPtr parent)
    {
        _preview = preview;
        FormBorderStyle = FormBorderStyle.None;
        StartPosition = FormStartPosition.Manual;
        Bounds = bounds;
        BackColor = Color.Black;
        ShowInTaskbar = false;
        TopMost = !preview;
        DoubleBuffered = true;

        if (preview && parent != IntPtr.Zero)
        {
            // host inside the settings dialog preview pane
            var style = GetWindowLong(Handle, GWL_STYLE);
            SetWindowLong(Handle, GWL_STYLE, (style | WS_CHILD) & ~WS_POPUP);
            SetParent(Handle, parent);
        }

        _web.Dock = DockStyle.Fill;
        _web.DefaultBackgroundColor = Color.Black;
        Controls.Add(_web);

        Load += async (_, _) => await InitWebAsync();
        _timer.Tick += (_, _) => Push();
    }

    private async Task InitWebAsync()
    {
        string dataDir = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "DiscoverySaver", "WebView2");
        Directory.CreateDirectory(dataDir);

        var env = await CoreWebView2Environment.CreateAsync(userDataFolder: dataDir);
        await _web.EnsureCoreWebView2Async(env);

        var core = _web.CoreWebView2;
        var s = core.Settings;
        s.AreDefaultContextMenusEnabled = false;
        s.IsZoomControlEnabled = false;
        s.AreBrowserAcceleratorKeysEnabled = false;
        s.IsStatusBarEnabled = false;
        s.AreDevToolsEnabled = false;

        // serve the bundled web/ folder under a virtual origin so relative
        // paths and fetch() behave; we push data, so data.json need not exist.
        string webDir = Path.Combine(AppContext.BaseDirectory, "web");
        core.SetVirtualHostNameToFolderMapping(
            "discovery.invalid", webDir, CoreWebView2HostResourceAccessKind.Allow);

        // attach before navigating so we never miss the completion event
        core.NavigationCompleted += (_, _) => { _ready = true; Push(); };
        _web.Source = new Uri("https://discovery.invalid/hal.html");
        _timer.Start();
    }

    private void Push()
    {
        if (!_ready || _web.CoreWebView2 is null) return;
        try
        {
            string json = _stats.SnapshotJson();
            // delivered to the page's chrome.webview "message" listener → HALsetData
            _web.CoreWebView2.PostWebMessageAsJson(json);
        }
        catch { /* keep the saver alive regardless of a bad sample */ }
    }

    protected override void OnFormClosed(FormClosedEventArgs e)
    {
        _timer.Stop();
        base.OnFormClosed(e);
    }

    // ── win32 reparenting for the preview pane ──
    private const int GWL_STYLE = -16;
    private const int WS_CHILD = 0x40000000;
    private const int WS_POPUP = unchecked((int)0x80000000);
    [DllImport("user32.dll")] private static extern IntPtr SetParent(IntPtr child, IntPtr parent);
    [DllImport("user32.dll")] private static extern int GetWindowLong(IntPtr hWnd, int nIndex);
    [DllImport("user32.dll")] private static extern int SetWindowLong(IntPtr hWnd, int nIndex, int dwNewLong);
}

// Minimal config dialog (the contract requires /c to do *something*).
internal sealed class ConfigForm : Form
{
    public ConfigForm()
    {
        Text = "Discovery Saver";
        FormBorderStyle = FormBorderStyle.FixedDialog;
        StartPosition = FormStartPosition.CenterScreen;
        ClientSize = new Size(360, 120);
        MaximizeBox = MinimizeBox = false;
        var lbl = new Label
        {
            Text = "Discovery Saver — 2001/HAL system monitor.\nNo options yet.",
            Dock = DockStyle.Top, TextAlign = ContentAlignment.MiddleCenter, Height = 70,
        };
        var ok = new Button { Text = "OK", DialogResult = DialogResult.OK, Dock = DockStyle.Bottom };
        Controls.Add(lbl); Controls.Add(ok);
        AcceptButton = ok;
    }
}
