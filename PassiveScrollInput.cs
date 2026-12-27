using System;
using System.Drawing;
using System.Runtime.InteropServices;

// A passive mouse input sink. It never intercepts, changes or logs input.
// Only wheel notifications wake discovery; movement and buttons are discarded.
internal sealed class PassiveScrollInput : IDisposable
{
    [StructLayout(LayoutKind.Sequential)] struct Device { public ushort Page, Usage; public uint Flags; public IntPtr Target; }
    [StructLayout(LayoutKind.Sequential)] struct Point { public int X, Y; }
    [DllImport("user32.dll", SetLastError = true)] static extern bool RegisterRawInputDevices([In] Device[] devices, uint count, uint size);
    [DllImport("user32.dll")] static extern uint GetRawInputData(IntPtr input, uint command, IntPtr data, ref uint size, uint headerSize);
    [DllImport("user32.dll")] static extern bool GetCursorPos(out Point point);
    [DllImport("user32.dll")] static extern IntPtr WindowFromPoint(Point point);
    readonly Action<PointF, IntPtr> onWheel;
    IntPtr buffer;
    bool registered;
    internal PassiveScrollInput(IntPtr target, Action<PointF, IntPtr> callback)
    {
        onWheel = callback; buffer = Marshal.AllocHGlobal(128);
        registered = RegisterRawInputDevices(new[] { new Device { Page = 1, Usage = 2, Flags = 0x100, Target = target } }, 1, (uint)Marshal.SizeOf(typeof(Device)));
    }
    internal bool Registered { get { return registered; } }
    internal void Process(IntPtr input)
    {
        if (!registered || buffer == IntPtr.Zero) return;
        uint size = 128, header = (uint)(IntPtr.Size == 8 ? 24 : 16);
        uint read = GetRawInputData(input, 0x10000003, buffer, ref size, header);
        if (read == UInt32.MaxValue || read < header + 8 || Marshal.ReadInt32(buffer) != 0) return;
        int flags = (ushort)Marshal.ReadInt16(buffer, (int)header + 4);
        if ((flags & 0xC00) == 0) return;
        Point point; if (GetCursorPos(out point)) onWheel(new PointF(point.X, point.Y), WindowFromPoint(point));
    }
    public void Dispose()
    {
        if (registered) RegisterRawInputDevices(new[] { new Device { Page = 1, Usage = 2, Flags = 1, Target = IntPtr.Zero } }, 1, (uint)Marshal.SizeOf(typeof(Device)));
        registered = false; if (buffer != IntPtr.Zero) { Marshal.FreeHGlobal(buffer); buffer = IntPtr.Zero; }
    }
}
