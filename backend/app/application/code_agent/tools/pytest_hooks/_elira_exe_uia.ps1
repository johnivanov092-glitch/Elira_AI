$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$settings = $env:ELIRA_EXE_UIA | ConvertFrom-Json
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes
$desktop = [Windows.Automation.AutomationElement]::RootElement
$element = [Windows.Automation.AutomationElement]
$scope = [Windows.Automation.TreeScope]
$nameFlags = [Windows.Automation.PropertyConditionFlags]::IgnoreCase

Add-Type @'
using System;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
public static class EliraNativeButton
{
    [StructLayout(LayoutKind.Sequential)]
    private struct Point { public int X, Y; }
    [StructLayout(LayoutKind.Sequential)]
    private struct Rect { public int Left, Top, Right, Bottom; }
    [StructLayout(LayoutKind.Sequential)]
    private struct MouseInput
    {
        public int X, Y;
        public uint Data, Flags, Time;
        public UIntPtr ExtraInfo;
    }
    [StructLayout(LayoutKind.Sequential)]
    private struct Input { public uint Type; public MouseInput Mouse; }

    private const uint LeftDown = 0x0002, LeftUp = 0x0004;

    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
    [DllImport("user32.dll")]
    private static extern bool GetClientRect(IntPtr hwnd, out Rect bounds);
    [DllImport("user32.dll")]
    private static extern bool ClientToScreen(IntPtr hwnd, ref Point point);
    [DllImport("user32.dll")]
    private static extern bool ScreenToClient(IntPtr hwnd, ref Point point);
    [DllImport("user32.dll")]
    private static extern IntPtr WindowFromPoint(Point point);
    [DllImport("user32.dll")]
    private static extern IntPtr ChildWindowFromPointEx(IntPtr hwnd, Point point, uint flags);
    [DllImport("user32.dll")]
    private static extern bool IsChild(IntPtr parent, IntPtr child);
    [DllImport("user32.dll")]
    private static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll")]
    private static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")]
    private static extern bool SetForegroundWindow(IntPtr hwnd);
    [DllImport("user32.dll")]
    private static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
    [DllImport("user32.dll")]
    private static extern bool GetCursorPos(out Point point);
    [DllImport("user32.dll")]
    private static extern bool SetCursorPos(int x, int y);
    [DllImport("user32.dll")]
    private static extern short GetAsyncKeyState(int key);
    [DllImport("user32.dll")]
    private static extern uint SendInput(uint count, Input[] inputs, int size);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetClassName(IntPtr hwnd, StringBuilder name, int length);
    [DllImport("user32.dll")]
    private static extern bool PostMessage(IntPtr hwnd, uint message, UIntPtr wParam, IntPtr lParam);
    [DllImport("user32.dll", SetLastError = true)]
    private static extern IntPtr SendMessageTimeout(IntPtr hwnd, uint message, UIntPtr wParam,
        IntPtr lParam, uint flags, uint timeout, out UIntPtr result);
    [DllImport("user32.dll", CharSet = CharSet.Unicode, EntryPoint = "SendMessageTimeoutW")]
    private static extern IntPtr ReadWindowText(IntPtr hwnd, uint message, UIntPtr wParam,
        StringBuilder lParam, uint flags, uint timeout, out UIntPtr result);

    private static bool Owned(IntPtr hwnd, uint pid)
    {
        uint owner;
        return hwnd != IntPtr.Zero && GetWindowThreadProcessId(hwnd, out owner) != 0 && owner == pid;
    }

    private static bool Inside(IntPtr hwnd, Point point)
    {
        Rect bounds;
        return GetClientRect(hwnd, out bounds) && point.X >= bounds.Left && point.Y >= bounds.Top &&
            point.X < bounds.Right && point.Y < bounds.Bottom;
    }

    public static bool Invoke(IntPtr hwnd, uint pid)
    {
        UIntPtr ignored;
        return Owned(hwnd, pid) &&
            SendMessageTimeout(hwnd, 0x00f5, UIntPtr.Zero, IntPtr.Zero, 0x0002, 1500, out ignored) != IntPtr.Zero;
    }

    public static bool ClickClient(IntPtr window, uint pid, int x, int y)
    {
        Point screen = new Point { X = x, Y = y };
        if (!Owned(window, pid) || !Inside(window, screen) || !ClientToScreen(window, ref screen))
            return false;

        IntPtr target = WindowFromPoint(screen);
        // Resolve only inside this private window when another window covers it.
        if (!IsChild(window, target) || !Owned(target, pid))
        {
            target = window;
            for (int depth = 0; depth < 24; depth++)
            {
                Point point = screen;
                if (!ScreenToClient(target, ref point) || !Inside(target, point)) return false;
                IntPtr child = ChildWindowFromPointEx(target, point, 7);
                if (child == IntPtr.Zero || child == target) break;
                if (!Owned(child, pid) || !IsChild(window, child)) return false;
                target = child;
            }
        }
        if (!IsChild(window, target) || !Owned(target, pid) || !IsWindowVisible(target))
            return false;

        Point client = screen;
        if (!ScreenToClient(target, ref client) || !Inside(target, client) ||
            client.X > 32767 || client.Y > 32767)
            return false;
        IntPtr coordinates = new IntPtr((client.Y << 16) | client.X);
        return PostMessage(target, 0x0200, UIntPtr.Zero, coordinates) &&
            PostMessage(target, 0x0201, new UIntPtr(1), coordinates) &&
            PostMessage(target, 0x0202, UIntPtr.Zero, coordinates);
    }

    public static bool Focus(IntPtr window, uint pid)
    {
        if (!Owned(window, pid) || !IsWindowVisible(window)) return false;
        if (GetForegroundWindow() == window) return true;
        SetForegroundWindow(window);
        Thread.Sleep(250);
        return GetForegroundWindow() == window;
    }

    public static bool ClickForeground(IntPtr window, uint pid, int x, int y)
    {
        // Coordinates refer to the physical client area, also on scaled displays.
        IntPtr dpi = SetThreadDpiAwarenessContext(new IntPtr(-4));
        try
        {
            Point screen = new Point { X = x, Y = y };
            if (GetForegroundWindow() != window || !Owned(window, pid) || !Inside(window, screen) ||
                !ClientToScreen(window, ref screen))
                return false;
            IntPtr target = WindowFromPoint(screen);
            Point previous;
            if (!IsChild(window, target) || !Owned(target, pid) || !IsWindowVisible(target) ||
                (GetAsyncKeyState(1) & 0x8000) != 0 ||
                !GetCursorPos(out previous) || !SetCursorPos(screen.X, screen.Y))
                return false;
            try
            {
                // Tk handles pointer state via the normal Windows input queue.
                Thread.Sleep(40);
                Point cursor;
                if (!GetCursorPos(out cursor) || cursor.X != screen.X || cursor.Y != screen.Y ||
                    GetForegroundWindow() != window || WindowFromPoint(screen) != target ||
                    !Owned(target, pid) || (GetAsyncKeyState(1) & 0x8000) != 0)
                    return false;
                Input press = new Input { Mouse = new MouseInput { Flags = LeftDown } };
                Input release = new Input { Mouse = new MouseInput { Flags = LeftUp } };
                int size = Marshal.SizeOf(typeof(Input));
                uint sent = SendInput(2, new Input[] { press, release }, size);
                if (sent == 1) SendInput(1, new Input[] { release }, size);
                if (sent != 2) return false;
                Thread.Sleep(100);
                return true;
            }
            finally
            {
                Point current;
                if (GetCursorPos(out current) && current.X == screen.X && current.Y == screen.Y)
                    SetCursorPos(previous.X, previous.Y);
            }
        }
        finally
        {
            if (dpi != IntPtr.Zero) SetThreadDpiAwarenessContext(dpi);
        }
    }

    public static string StaticText(IntPtr hwnd, uint pid)
    {
        if (!Owned(hwnd, pid) || !IsWindowVisible(hwnd)) return "";
        StringBuilder name = new StringBuilder(64);
        GetClassName(hwnd, name, name.Capacity);
        if (!name.ToString().Equals("Static", StringComparison.OrdinalIgnoreCase)) return "";
        StringBuilder value = new StringBuilder(2048);
        UIntPtr ignored;
        return ReadWindowText(hwnd, 0x000d, new UIntPtr((uint)value.Capacity), value, 0x0002, 250, out ignored)
            != IntPtr.Zero ? value.ToString() : "";
    }
}
'@

function Get-PrivateWindows {
    $processName = [IO.Path]::GetFileNameWithoutExtension([string]$settings.exe)
    foreach ($process in [Diagnostics.Process]::GetProcessesByName($processName)) {
        try {
            if ($process.MainModule.FileName -ine $settings.exe) { continue }
            $pidCondition = [Windows.Automation.PropertyCondition]::new(
                $element::ProcessIdProperty, [int]$process.Id
            )
            foreach ($window in $desktop.FindAll($scope::Children, $pidCondition)) {
                if (-not $window.Current.IsOffscreen) { $window }
            }
        } catch [System.ComponentModel.Win32Exception] {
            continue
        } catch [System.InvalidOperationException] {
            continue
        } catch [Windows.Automation.ElementNotAvailableException] {
            continue
        } finally {
            $process.Dispose()
        }
    }
}

function Find-Visible([string] $name, [switch]$resultText) {
    $nameCondition = [Windows.Automation.PropertyCondition]::new(
        $element::NameProperty, $name, $nameFlags
    )
    if ($resultText) { $nameCondition = [Windows.Automation.Condition]::TrueCondition }
    foreach ($window in @(Get-PrivateWindows)) {
        try {
            $owner = $window.Current.ProcessId
            $candidates = @($window) + @($window.FindAll($scope::Descendants, $nameCondition))
            foreach ($item in $candidates) {
                $state = $item.Current
                if ($state.ProcessId -ne $owner -or $state.IsOffscreen -or
                    $state.BoundingRectangle.IsEmpty -or $state.BoundingRectangle.Width -le 0 -or
                    $state.BoundingRectangle.Height -le 0) { continue }
                $matched = $state.Name -ieq $name
                if ($resultText -and -not $matched) {
                    $matched = ([string]$state.Name -split '\r?\n').Trim() -icontains $name
                    if (-not $matched -and $state.NativeWindowHandle) {
                        $caption = [EliraNativeButton]::StaticText([IntPtr]$state.NativeWindowHandle, [uint32]$owner)
                        $matched = ($caption -split '\r?\n').Trim() -icontains $name
                    }
                }
                if ($matched) { $item }
            }
        } catch [System.ComponentModel.Win32Exception] {
            continue
        } catch [System.InvalidOperationException] {
            continue
        } catch [Windows.Automation.ElementNotAvailableException] {
            continue
        }
    }
}

function Invoke-ClientClick($window, $point) {
    $hwnd = [IntPtr]$window.NativeWindowHandle
    $owner = [uint32]$window.ProcessId
    if ($settings.foreground) {
        return [EliraNativeButton]::ClickForeground($hwnd, $owner, [int]$point[0], [int]$point[1])
    }
    return [EliraNativeButton]::ClickClient($hwnd, $owner, [int]$point[0], [int]$point[1])
}

$clock = [Diagnostics.Stopwatch]::StartNew()
$coordinateAction = $null -ne $settings.click
if ($coordinateAction -or $settings.setup_clicks.Count) {
    $privateWindow = $null
    while ($clock.Elapsed.TotalSeconds -lt [double]$settings.timeout) {
        $windows = @(Get-PrivateWindows | Where-Object { $_.Current.NativeWindowHandle })
        if ($windows.Count -gt 1) { throw 'EXE has more than one visible window for the coordinate action.' }
        if ($windows.Count -eq 1) {
            $privateWindow = $windows[0].Current
            break
        }
        Start-Sleep -Milliseconds 150
    }
    if ($null -eq $privateWindow) { throw 'EXE did not open a visible window for the coordinate action.' }
    if ($settings.foreground -and -not [EliraNativeButton]::Focus(
            [IntPtr]$privateWindow.NativeWindowHandle, [uint32]$privateWindow.ProcessId)) {
        throw 'The test EXE did not receive foreground focus.'
    }
    foreach ($point in $settings.setup_clicks) {
        if (-not (Invoke-ClientClick $privateWindow $point)) {
            throw 'EXE setup click did not target a visible child of the private window.'
        }
        Start-Sleep -Milliseconds 150
    }
}

$button = $null
while (-not $coordinateAction -and $clock.Elapsed.TotalSeconds -lt [double]$settings.timeout) {
    $targets = @(Find-Visible ([string]$settings.action) | Where-Object {
        $_.Current.IsEnabled -and
        ($_.Current.ControlType -eq [Windows.Automation.ControlType]::Button -or
         $_.Current.ClassName -match '^(?:Button$|WindowsForms10\.BUTTON\.)')
    })
    if ($targets.Count -gt 1) { throw 'EXE has more than one visible control with the expected name.' }
    if ($targets.Count -eq 1) {
        $button = $targets[0]
        break
    }
    Start-Sleep -Milliseconds 150
}
if (-not $coordinateAction -and $null -eq $button) { throw 'EXE did not expose the expected visible button.' }
if (@(Find-Visible ([string]$settings.visible) -resultText:$coordinateAction).Count -gt 0) {
    throw 'Expected result was already visible before the action.'
}
$pattern = $null
if ($coordinateAction) {
    if (-not (Invoke-ClientClick $privateWindow $settings.click)) {
        throw 'EXE action did not target a visible child of the private window.'
    }
} elseif ($button.TryGetCurrentPattern([Windows.Automation.InvokePattern]::Pattern, [ref]$pattern)) {
    $pattern.Invoke()
} elseif ($button.Current.ClassName -match '^(?:Button$|WindowsForms10\.BUTTON\.)') {
    $native = $button.Current
    if (-not [EliraNativeButton]::Invoke([IntPtr]$native.NativeWindowHandle, [uint32]$native.ProcessId)) {
        throw 'The visible native EXE button could not be activated.'
    }
} else {
    throw 'The visible EXE button does not expose an Invoke action.'
}
while ($clock.Elapsed.TotalSeconds -lt [double]$settings.timeout) {
    $results = @(Find-Visible ([string]$settings.visible) -resultText:$coordinateAction)
    if ($results.Count -gt 0) {
        $result = @{pid = [int]$results[0].Current.ProcessId}
        [IO.File]::WriteAllText(
            [string]$settings.report, ($result | ConvertTo-Json -Compress), [Text.UTF8Encoding]::new($false)
        )
        exit 0
    }
    Start-Sleep -Milliseconds 150
}
throw 'The action produced no matching visible result in the launched EXE.'
