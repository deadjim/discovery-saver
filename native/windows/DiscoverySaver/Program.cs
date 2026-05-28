using System.Runtime.InteropServices;

namespace DiscoverySaver;

// Windows screensaver entry point. A .scr is just a normal Win32 exe that
// honors the screensaver command-line contract:
//   /s            run full-screen
//   /p <HWND>     render a preview into the given parent window
//   /c[:<HWND>]   show the config dialog
//   (no args)     treated as config
internal static class Program
{
    [STAThread]
    private static void Main(string[] args)
    {
        ApplicationConfiguration.Initialize();

        var (mode, hwnd) = ParseArgs(args);
        switch (mode)
        {
            case Mode.Show:
                RunFullScreen();
                break;
            case Mode.Preview:
                RunPreview(hwnd);
                break;
            default:
                using (var f = new ConfigForm()) f.ShowDialog();
                break;
        }
    }

    private enum Mode { Show, Preview, Config }

    private static (Mode, IntPtr) ParseArgs(string[] args)
    {
        if (args.Length == 0) return (Mode.Config, IntPtr.Zero);
        // arg may be "/s", "/p", "/c", or combined like "/c:12345"
        string a = args[0].ToLowerInvariant();
        string flag = a.Length >= 2 ? a.Substring(0, 2) : a;
        switch (flag)
        {
            case "/s": return (Mode.Show, IntPtr.Zero);
            case "/p":
                IntPtr h = IntPtr.Zero;
                // HWND is the next arg, or after a ':'
                if (args.Length > 1 && long.TryParse(args[1], out var v)) h = new IntPtr(v);
                else if (a.Contains(':') && long.TryParse(a.AsSpan(a.IndexOf(':') + 1), out var v2)) h = new IntPtr(v2);
                return (Mode.Preview, h);
            case "/c":
            default:
                return (Mode.Config, IntPtr.Zero);
        }
    }

    // ── full-screen: one borderless window per monitor, exit on any input ──
    private static void RunFullScreen()
    {
        Cursor.Hide();
        var forms = new List<SaverForm>();
        foreach (var screen in Screen.AllScreens)
            forms.Add(new SaverForm(screen.Bounds, preview: false, parent: IntPtr.Zero));

        InputWatch.Start(() =>
        {
            try { Cursor.Show(); } catch { }
            Application.Exit();
        });

        foreach (var f in forms) f.Show();
        Application.ApplicationExit += (_, _) => InputWatch.Stop();
        Application.Run();
    }

    // ── preview: host inside the settings dialog's preview pane ────────────
    private static void RunPreview(IntPtr parent)
    {
        if (parent == IntPtr.Zero) return;
        GetClientRect(parent, out var rc);
        var bounds = new Rectangle(0, 0, rc.Right - rc.Left, rc.Bottom - rc.Top);
        var form = new SaverForm(bounds, preview: true, parent: parent);
        form.Show();
        Application.Run();
    }

    [DllImport("user32.dll")] private static extern bool GetClientRect(IntPtr hWnd, out RECT lpRect);
    [StructLayout(LayoutKind.Sequential)] private struct RECT { public int Left, Top, Right, Bottom; }
}
