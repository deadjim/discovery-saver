using System.Diagnostics;
using System.Runtime.InteropServices;

namespace DiscoverySaver;

// Low-level mouse+keyboard hooks so the saver exits on ANY input, even though
// the WebView2 control would otherwise swallow focus/events. Standard
// screensaver behaviour. The first tiny mouse jitter is ignored so simply
// showing the saver doesn't immediately dismiss it.
internal static class InputWatch
{
    private const int WH_MOUSE_LL = 14, WH_KEYBOARD_LL = 13;
    private const int WM_MOUSEMOVE = 0x0200;

    private static IntPtr _mouseHook, _keyHook;
    private static LowLevelProc? _mouseProc, _keyProc;   // keep delegates alive (no GC)
    private static Action? _onInput;
    private static bool _havePos;
    private static POINT _start;
    private static readonly Stopwatch _since = Stopwatch.StartNew();

    public static void Start(Action onInput)
    {
        _onInput = onInput;
        _mouseProc = MouseCallback;
        _keyProc = KeyCallback;
        using var cur = Process.GetCurrentProcess();
        var mod = cur.MainModule!;   // ProcessModule is not IDisposable
        IntPtr hMod = GetModuleHandle(mod.ModuleName);
        _mouseHook = SetWindowsHookEx(WH_MOUSE_LL, _mouseProc, hMod, 0);
        _keyHook = SetWindowsHookEx(WH_KEYBOARD_LL, _keyProc, hMod, 0);
    }

    public static void Stop()
    {
        if (_mouseHook != IntPtr.Zero) { UnhookWindowsHookEx(_mouseHook); _mouseHook = IntPtr.Zero; }
        if (_keyHook != IntPtr.Zero) { UnhookWindowsHookEx(_keyHook); _keyHook = IntPtr.Zero; }
    }

    private static IntPtr MouseCallback(int code, IntPtr wParam, IntPtr lParam)
    {
        if (code >= 0)
        {
            // ignore the first ~700ms of events (startup jitter)
            if (_since.ElapsedMilliseconds > 700)
            {
                if ((int)wParam == WM_MOUSEMOVE)
                {
                    var p = Marshal.PtrToStructure<MSLLHOOKSTRUCT>(lParam).pt;
                    if (!_havePos) { _start = p; _havePos = true; }
                    else if (Math.Abs(p.x - _start.x) > 8 || Math.Abs(p.y - _start.y) > 8) Fire();
                }
                else Fire();   // any button/wheel
            }
        }
        return CallNextHookEx(_mouseHook, code, wParam, lParam);
    }

    private static IntPtr KeyCallback(int code, IntPtr wParam, IntPtr lParam)
    {
        if (code >= 0 && _since.ElapsedMilliseconds > 300) Fire();
        return CallNextHookEx(_keyHook, code, wParam, lParam);
    }

    private static bool _fired;
    private static void Fire()
    {
        if (_fired) return;
        _fired = true;
        _onInput?.Invoke();
    }

    private delegate IntPtr LowLevelProc(int nCode, IntPtr wParam, IntPtr lParam);
    [StructLayout(LayoutKind.Sequential)] private struct POINT { public int x, y; }
    [StructLayout(LayoutKind.Sequential)] private struct MSLLHOOKSTRUCT { public POINT pt; public uint mouseData, flags, time; public IntPtr dwExtraInfo; }

    [DllImport("user32.dll", SetLastError = true)] private static extern IntPtr SetWindowsHookEx(int idHook, LowLevelProc lpfn, IntPtr hMod, uint dwThreadId);
    [DllImport("user32.dll", SetLastError = true)] private static extern bool UnhookWindowsHookEx(IntPtr hhk);
    [DllImport("user32.dll")] private static extern IntPtr CallNextHookEx(IntPtr hhk, int nCode, IntPtr wParam, IntPtr lParam);
    [DllImport("kernel32.dll", CharSet = CharSet.Auto)] private static extern IntPtr GetModuleHandle(string lpModuleName);
}
