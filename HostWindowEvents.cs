using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;

// Adapted scheduling approach from CodexStatusbar (MIT):
// https://github.com/dongyue-19/codex-statusbar/blob/17f0ddd25512b9a823b56a37da325d36ca53971f/src/CodexStatusbar/HostWindowEvents.cs
// Copyright (c) 2026 CodexStatusbar contributors.
// See third-party/codex-statusbar/LICENSE and NOTICE.txt.
internal sealed class HostWindowEvents : IDisposable
{
    const uint Foreground = 0x0003;
    const uint MoveStart = 0x000A;
    const uint MoveEnd = 0x000B;
    const uint MinimizeStart = 0x0016;
    const uint MinimizeEnd = 0x0017;
    const uint LocationChange = 0x800B;
    const uint OutOfContextSkipOwnProcess = 0x0002;

    readonly IntPtr window;
    readonly Action onChange;
    readonly WinEventDelegate callback;
    readonly List<IntPtr> hooks = new List<IntPtr>();
    bool disposed;

    // Construct and dispose on the same UI thread, with a running message pump.
    // Out-of-context Windows events are delivered to that thread. No DLL is injected.
    internal HostWindowEvents(IntPtr hwnd, Action onChange)
    {
        if (hwnd == IntPtr.Zero) throw new ArgumentException("A host window is required", "hwnd");
        if (onChange == null) throw new ArgumentNullException("onChange");
        window = hwnd;
        this.onChange = onChange;
        callback = HandleEvent; // Keep the unmanaged callback alive for all subscriptions.
        uint processId;
        GetWindowThreadProcessId(hwnd, out processId);
        if (processId == 0) return;
        AddHook(Foreground, MinimizeEnd, processId);
        AddHook(LocationChange, LocationChange, processId);
    }

    internal bool IsAttached { get { return hooks.Count != 0 && !disposed; } }

    void AddHook(uint first, uint last, uint processId)
    {
        IntPtr hook = SetWinEventHook(first, last, IntPtr.Zero, callback,
            processId, 0, OutOfContextSkipOwnProcess);
        if (hook != IntPtr.Zero) hooks.Add(hook);
    }

    void HandleEvent(IntPtr hook, uint eventType, IntPtr hwnd, int objectId,
        int childId, uint eventThread, uint eventTime)
    {
        try
        {
            if (disposed || hwnd != window) return;
            // Chromium may report internal layout under OBJID_CLIENT (-4).
            // Coalescing happens in the subscriber; no UIA work runs here.
            if (eventType == LocationChange && objectId != 0 && objectId != -4) return;
            if (eventType != LocationChange && eventType != Foreground &&
                eventType != MoveStart && eventType != MoveEnd &&
                eventType != MinimizeStart && eventType != MinimizeEnd) return;
            // The subscriber only sets a timestamp/flag. Geometry, UIA and drawing
            // belong to its scheduled frame, never to this native event callback.
            onChange();
        }
        catch
        {
            // An exception must never cross the Windows callback boundary.
        }
    }

    public void Dispose()
    {
        if (disposed) return;
        disposed = true;
        foreach (IntPtr hook in hooks) UnhookWinEvent(hook);
        hooks.Clear();
    }

    delegate void WinEventDelegate(IntPtr hook, uint eventType, IntPtr hwnd,
        int objectId, int childId, uint eventThread, uint eventTime);
    [DllImport("user32.dll", SetLastError = true)]
    static extern IntPtr SetWinEventHook(uint eventMin, uint eventMax, IntPtr module,
        WinEventDelegate callback, uint processId, uint threadId, uint flags);
    [DllImport("user32.dll")]
    [return: MarshalAs(UnmanagedType.Bool)]
    static extern bool UnhookWinEvent(IntPtr hook);
    [DllImport("user32.dll")]
    static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint processId);
}
