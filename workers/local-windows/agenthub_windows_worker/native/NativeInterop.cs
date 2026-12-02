using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Principal;

namespace AgentHubDesktop
{
    internal sealed class MonitorDescriptor
    {
        public int Index;
        public string Name;
        public int Left;
        public int Top;
        public int Width;
        public int Height;
        public bool Primary;
    }

    internal struct EncodedTile
    {
        public ushort X;
        public ushort Y;
        public ushort W;
        public ushort H;
        public byte Codec;
        public byte[] Data;
    }

    internal static class AhrfWriter
    {
        public const byte Version = 1;
        public const byte KindKeyframeFull = 1;
        public const byte KindDirtyTiles = 2;
        public const byte KindLosslessPolish = 3;
        public const byte KindCursorOnly = 4;

        public const byte FlagCursorVisible = 0x01;
        public const byte FlagSecureDesktop = 0x02;
        public const byte FlagUacElevationNeeded = 0x04;
        public const byte FlagInputEnabled = 0x08;

        public const byte CodecJpeg = 1;
        public const byte CodecPng = 2;

        private static void WriteU16BE(Stream s, ushort v)
        {
            s.WriteByte((byte)(v >> 8));
            s.WriteByte((byte)(v & 0xFF));
        }

        private static void WriteI16BE(Stream s, short v)
        {
            ushort u = unchecked((ushort)v);
            WriteU16BE(s, u);
        }

        private static void WriteU32BE(Stream s, uint v)
        {
            s.WriteByte((byte)((v >> 24) & 0xFF));
            s.WriteByte((byte)((v >> 16) & 0xFF));
            s.WriteByte((byte)((v >> 8) & 0xFF));
            s.WriteByte((byte)(v & 0xFF));
        }

        public static byte[] Pack(
            byte kind,
            byte flags,
            byte monitorIndex,
            uint frameSeq,
            int screenW,
            int screenH,
            int cursorX,
            int cursorY,
            uint captureTsMs,
            IList<EncodedTile> tiles)
        {
            int count = tiles == null ? 0 : tiles.Count;
            int totalBytes = 26;
            for (int i = 0; i < count; i++)
            {
                totalBytes += 14 + tiles[i].Data.Length;
            }

            using (MemoryStream ms = new MemoryStream(totalBytes))
            {
                ms.WriteByte((byte)'A');
                ms.WriteByte((byte)'H');
                ms.WriteByte((byte)'R');
                ms.WriteByte((byte)'F');
                ms.WriteByte(Version);
                ms.WriteByte(kind);
                ms.WriteByte(flags);
                ms.WriteByte(monitorIndex);
                WriteU32BE(ms, frameSeq);
                WriteU16BE(ms, (ushort)Math.Max(1, Math.Min(65535, screenW)));
                WriteU16BE(ms, (ushort)Math.Max(1, Math.Min(65535, screenH)));
                WriteI16BE(ms, (short)Math.Max(-32768, Math.Min(32767, cursorX)));
                WriteI16BE(ms, (short)Math.Max(-32768, Math.Min(32767, cursorY)));
                WriteU16BE(ms, (ushort)count);
                WriteU32BE(ms, captureTsMs);

                for (int i = 0; i < count; i++)
                {
                    EncodedTile t = tiles[i];
                    WriteU16BE(ms, t.X);
                    WriteU16BE(ms, t.Y);
                    WriteU16BE(ms, t.W);
                    WriteU16BE(ms, t.H);
                    ms.WriteByte(t.Codec);
                    ms.WriteByte(0);
                    WriteU32BE(ms, (uint)t.Data.Length);
                    ms.Write(t.Data, 0, t.Data.Length);
                }

                return ms.ToArray();
            }
        }
    }

    internal static class Win32Native
    {
        public const uint DESKTOP_ALL_ACCESS = 0x01FF;
        public const int UOI_NAME = 2;
        public const int SRCCOPY = 0x00CC0020;
        public const int CAPTUREBLT = 0x40000000;
        public const int CURSOR_SHOWING = 0x00000001;
        public const int ENUM_CURRENT_SETTINGS = -1;

        public const int SM_XVIRTUALSCREEN = 76;
        public const int SM_YVIRTUALSCREEN = 77;
        public const int SM_CXVIRTUALSCREEN = 78;
        public const int SM_CYVIRTUALSCREEN = 79;

        public const uint INPUT_MOUSE = 0;
        public const uint INPUT_KEYBOARD = 1;
        public const uint MOUSEEVENTF_MOVE = 0x0001;
        public const uint MOUSEEVENTF_LEFTDOWN = 0x0002;
        public const uint MOUSEEVENTF_LEFTUP = 0x0004;
        public const uint MOUSEEVENTF_RIGHTDOWN = 0x0008;
        public const uint MOUSEEVENTF_RIGHTUP = 0x0010;
        public const uint MOUSEEVENTF_MIDDLEDOWN = 0x0020;
        public const uint MOUSEEVENTF_MIDDLEUP = 0x0040;
        public const uint MOUSEEVENTF_WHEEL = 0x0800;
        public const uint MOUSEEVENTF_HWHEEL = 0x01000;
        public const uint MOUSEEVENTF_VIRTUALDESK = 0x4000;
        public const uint MOUSEEVENTF_ABSOLUTE = 0x8000;

        public const uint KEYEVENTF_EXTENDEDKEY = 0x0001;
        public const uint KEYEVENTF_KEYUP = 0x0002;
        public const uint KEYEVENTF_UNICODE = 0x0004;
        public const uint MAPVK_VK_TO_VSC = 0;

        public const int WM_HOTKEY = 0x0312;
        public const uint MOD_ALT = 0x0001;
        public const uint MOD_CONTROL = 0x0002;
        public const uint VK_END = 0x23;
        public const uint VK_PAUSE = 0x13;

        [StructLayout(LayoutKind.Sequential)]
        public struct POINT { public int X; public int Y; }

        [StructLayout(LayoutKind.Sequential)]
        public struct CURSORINFO
        {
            public int cbSize;
            public int flags;
            public IntPtr hCursor;
            public POINT ptScreenPos;
        }

        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Auto)]
        public struct DEVMODE
        {
            private const int CCHDEVICENAME = 32;
            private const int CCHFORMNAME = 32;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = CCHDEVICENAME)]
            public string dmDeviceName;
            public short dmSpecVersion;
            public short dmDriverVersion;
            public short dmSize;
            public short dmDriverExtra;
            public int dmFields;
            public int dmPositionX;
            public int dmPositionY;
            public int dmDisplayOrientation;
            public int dmDisplayFixedOutput;
            public short dmColor;
            public short dmDuplex;
            public short dmYResolution;
            public short dmTTOption;
            public short dmCollate;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = CCHFORMNAME)]
            public string dmFormName;
            public short dmLogPixels;
            public int dmBitsPerPel;
            public int dmPelsWidth;
            public int dmPelsHeight;
            public int dmDisplayFlags;
            public int dmDisplayFrequency;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct MOUSEINPUT
        {
            public int dx;
            public int dy;
            public uint mouseData;
            public uint dwFlags;
            public uint time;
            public IntPtr dwExtraInfo;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct KEYBDINPUT
        {
            public ushort wVk;
            public ushort wScan;
            public uint dwFlags;
            public uint time;
            public IntPtr dwExtraInfo;
        }

        [StructLayout(LayoutKind.Explicit)]
        public struct INPUTUNION
        {
            [FieldOffset(0)] public MOUSEINPUT mi;
            [FieldOffset(0)] public KEYBDINPUT ki;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct INPUT
        {
            public uint type;
            public INPUTUNION u;
        }

        [DllImport("user32.dll")]
        public static extern bool SetProcessDpiAwarenessContext(IntPtr dpiContext);

        [DllImport("user32.dll")]
        public static extern bool SetProcessDPIAware();

        [DllImport("user32.dll", SetLastError = true)]
        public static extern IntPtr OpenInputDesktop(uint dwFlags, bool fInherit, uint dwDesiredAccess);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern IntPtr GetThreadDesktop(uint dwThreadId);

        [DllImport("kernel32.dll")]
        public static extern uint GetCurrentThreadId();

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool SetThreadDesktop(IntPtr hDesktop);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool CloseDesktop(IntPtr hDesktop);

        [DllImport("user32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        public static extern bool GetUserObjectInformationW(IntPtr hObj, int nIndex, IntPtr pvInfo, uint nLength, out uint lpnLengthNeeded);

        [DllImport("user32.dll")]
        public static extern IntPtr GetDC(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern int ReleaseDC(IntPtr hWnd, IntPtr hDC);

        [DllImport("gdi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern IntPtr CreateDCW(string lpszDriver, string lpszDevice, string lpszOutput, IntPtr lpInitData);

        [DllImport("gdi32.dll")]
        public static extern bool DeleteDC(IntPtr hdc);

        [DllImport("gdi32.dll", SetLastError = true)]
        public static extern bool BitBlt(IntPtr hdcDest, int xDest, int yDest, int wDest, int hDest, IntPtr hdcSource, int xSrc, int ySrc, int rop);

        [DllImport("user32.dll")]
        public static extern bool GetCursorInfo(ref CURSORINFO pci);

        [DllImport("user32.dll", CharSet = CharSet.Auto)]
        public static extern bool EnumDisplaySettings(string lpszDeviceName, int iModeNum, ref DEVMODE lpDevMode);

        [DllImport("user32.dll")]
        public static extern int GetSystemMetrics(int nIndex);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);

        [DllImport("user32.dll")]
        public static extern uint MapVirtualKey(uint uCode, uint uMapType);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool RegisterHotKey(IntPtr hWnd, int id, uint fsModifiers, uint vk);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool UnregisterHotKey(IntPtr hWnd, int id);

        [DllImport("sas.dll", SetLastError = true)]
        public static extern void SendSAS(bool asUser);

        public static void EnablePerMonitorDpiV2()
        {
            try
            {
                if (SetProcessDpiAwarenessContext(new IntPtr(-4)))
                {
                    return;
                }
            }
            catch { }
            try { SetProcessDPIAware(); } catch { }
        }

        public static bool IsRunningAsSystem()
        {
            try
            {
                using (WindowsIdentity id = WindowsIdentity.GetCurrent())
                {
                    return id != null && id.IsSystem;
                }
            }
            catch { return false; }
        }

        public static string GetDesktopName(IntPtr hDesk)
        {
            if (hDesk == IntPtr.Zero) return "";
            uint needed = 0;
            GetUserObjectInformationW(hDesk, UOI_NAME, IntPtr.Zero, 0, out needed);
            if (needed == 0) return "";
            IntPtr buf = Marshal.AllocHGlobal((int)needed + 4);
            try
            {
                if (!GetUserObjectInformationW(hDesk, UOI_NAME, buf, needed, out needed))
                {
                    return "";
                }
                return Marshal.PtrToStringUni(buf) ?? "";
            }
            finally
            {
                Marshal.FreeHGlobal(buf);
            }
        }

        public static List<MonitorDescriptor> EnumeratePhysicalMonitors()
        {
            List<MonitorDescriptor> list = new List<MonitorDescriptor>();
            System.Windows.Forms.Screen[] screens = System.Windows.Forms.Screen.AllScreens;
            for (int i = 0; i < screens.Length; i++)
            {
                System.Windows.Forms.Screen s = screens[i];
                DEVMODE dm = new DEVMODE();
                dm.dmSize = (short)Marshal.SizeOf(typeof(DEVMODE));
                int left = s.Bounds.Left;
                int top = s.Bounds.Top;
                int width = s.Bounds.Width;
                int height = s.Bounds.Height;
                if (EnumDisplaySettings(s.DeviceName, ENUM_CURRENT_SETTINGS, ref dm) && dm.dmPelsWidth > 0 && dm.dmPelsHeight > 0)
                {
                    left = dm.dmPositionX;
                    top = dm.dmPositionY;
                    width = dm.dmPelsWidth;
                    height = dm.dmPelsHeight;
                }
                list.Add(new MonitorDescriptor
                {
                    Index = i,
                    Name = s.DeviceName,
                    Left = left,
                    Top = top,
                    Width = width,
                    Height = height,
                    Primary = s.Primary
                });
            }
            if (list.Count == 0)
            {
                list.Add(new MonitorDescriptor { Index = 0, Name = "DISPLAY1", Left = 0, Top = 0, Width = 1920, Height = 1080, Primary = true });
            }
            return list;
        }
    }

    internal sealed class DesktopSessionSync : IDisposable
    {
        private IntPtr _assignedDesktop = IntPtr.Zero;
        public string CurrentDesktopName { get; private set; }
        public bool IsSecureDesktop { get; private set; }
        public bool UacElevationNeeded { get; private set; }

        public DesktopSessionSync()
        {
            IntPtr threadDesk = Win32Native.GetThreadDesktop(Win32Native.GetCurrentThreadId());
            string initial = Win32Native.GetDesktopName(threadDesk);
            CurrentDesktopName = string.IsNullOrEmpty(initial) ? "Default" : initial;
        }

        public bool SyncToActiveInputDesktop()
        {
            IntPtr threadDesk = Win32Native.GetThreadDesktop(Win32Native.GetCurrentThreadId());
            string threadDeskName = Win32Native.GetDesktopName(threadDesk);
            if (!string.IsNullOrEmpty(threadDeskName))
            {
                CurrentDesktopName = threadDeskName;
            }

            // Never attempt to switch away from an isolated sandbox desktop.
            if (CurrentDesktopName.StartsWith("exebox-", StringComparison.OrdinalIgnoreCase))
            {
                IsSecureDesktop = false;
                UacElevationNeeded = false;
                return false;
            }

            IntPtr hInput = Win32Native.OpenInputDesktop(0, false, Win32Native.DESKTOP_ALL_ACCESS);
            if (hInput == IntPtr.Zero)
            {
                bool prevUac = UacElevationNeeded;
                UacElevationNeeded = true;
                return !prevUac;
            }

            string targetName = Win32Native.GetDesktopName(hInput);
            if (string.IsNullOrEmpty(targetName))
            {
                Win32Native.CloseDesktop(hInput);
                return false;
            }

            bool targetSecure = string.Equals(targetName, "Winlogon", StringComparison.OrdinalIgnoreCase);
            if (string.Equals(targetName, CurrentDesktopName, StringComparison.OrdinalIgnoreCase))
            {
                Win32Native.CloseDesktop(hInput);
                bool uacCleared = UacElevationNeeded;
                IsSecureDesktop = targetSecure;
                UacElevationNeeded = false;
                return uacCleared;
            }

            if (Win32Native.SetThreadDesktop(hInput))
            {
                if (_assignedDesktop != IntPtr.Zero)
                {
                    Win32Native.CloseDesktop(_assignedDesktop);
                }
                _assignedDesktop = hInput;
                CurrentDesktopName = targetName;
                IsSecureDesktop = targetSecure;
                UacElevationNeeded = false;
                return true;
            }

            Win32Native.CloseDesktop(hInput);
            IsSecureDesktop = targetSecure;
            UacElevationNeeded = true;
            return true;
        }

        public void Dispose()
        {
            if (_assignedDesktop != IntPtr.Zero)
            {
                Win32Native.CloseDesktop(_assignedDesktop);
                _assignedDesktop = IntPtr.Zero;
            }
        }
    }
}
