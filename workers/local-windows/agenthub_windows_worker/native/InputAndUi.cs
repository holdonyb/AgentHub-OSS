using System;
using System.Collections.Generic;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;

namespace AgentHubDesktop
{
    internal static class InputInjector
    {
        private static readonly HashSet<ushort> ExtendedVks = new HashSet<ushort>(new ushort[]
        {
            0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28,
            0x2D, 0x2E, 0x5B, 0x5C, 0x5D, 0x6F, 0x90, 0xA3, 0xA5
        });

        private static void ToNormalizedVirtualCoords(MonitorDescriptor mon, double nx, double ny, out int absX, out int absY)
        {
            double clampedX = Math.Max(0.0, Math.Min(1.0, nx));
            double clampedY = Math.Max(0.0, Math.Min(1.0, ny));
            double px = mon.Left + clampedX * Math.Max(1, mon.Width - 1);
            double py = mon.Top + clampedY * Math.Max(1, mon.Height - 1);

            int vx = Win32Native.GetSystemMetrics(Win32Native.SM_XVIRTUALSCREEN);
            int vy = Win32Native.GetSystemMetrics(Win32Native.SM_YVIRTUALSCREEN);
            int vw = Math.Max(1, Win32Native.GetSystemMetrics(Win32Native.SM_CXVIRTUALSCREEN));
            int vh = Math.Max(1, Win32Native.GetSystemMetrics(Win32Native.SM_CYVIRTUALSCREEN));

            absX = (int)Math.Round(((px - vx) * 65535.0) / Math.Max(1, vw - 1));
            absY = (int)Math.Round(((py - vy) * 65535.0) / Math.Max(1, vh - 1));
            absX = Math.Max(0, Math.Min(65535, absX));
            absY = Math.Max(0, Math.Min(65535, absY));
        }

        public static void MoveMouse(MonitorDescriptor mon, double nx, double ny)
        {
            int ax, ay;
            ToNormalizedVirtualCoords(mon, nx, ny, out ax, out ay);
            Win32Native.INPUT inp = new Win32Native.INPUT();
            inp.type = Win32Native.INPUT_MOUSE;
            inp.u.mi.dx = ax;
            inp.u.mi.dy = ay;
            inp.u.mi.dwFlags = Win32Native.MOUSEEVENTF_MOVE | Win32Native.MOUSEEVENTF_ABSOLUTE | Win32Native.MOUSEEVENTF_VIRTUALDESK;
            Win32Native.SendInput(1, new Win32Native.INPUT[] { inp }, Marshal.SizeOf(typeof(Win32Native.INPUT)));
        }

        public static void MouseButton(MonitorDescriptor mon, double nx, double ny, string button, string action)
        {
            MoveMouse(mon, nx, ny);
            uint downFlag = Win32Native.MOUSEEVENTF_LEFTDOWN;
            uint upFlag = Win32Native.MOUSEEVENTF_LEFTUP;
            if (string.Equals(button, "right", StringComparison.OrdinalIgnoreCase))
            {
                downFlag = Win32Native.MOUSEEVENTF_RIGHTDOWN;
                upFlag = Win32Native.MOUSEEVENTF_RIGHTUP;
            }
            else if (string.Equals(button, "middle", StringComparison.OrdinalIgnoreCase))
            {
                downFlag = Win32Native.MOUSEEVENTF_MIDDLEDOWN;
                upFlag = Win32Native.MOUSEEVENTF_MIDDLEUP;
            }

            List<Win32Native.INPUT> list = new List<Win32Native.INPUT>(4);
            if (string.Equals(action, "dblclick", StringComparison.OrdinalIgnoreCase))
            {
                list.Add(MakeMouseFlag(downFlag));
                list.Add(MakeMouseFlag(upFlag));
                list.Add(MakeMouseFlag(downFlag));
                list.Add(MakeMouseFlag(upFlag));
            }
            else if (string.Equals(action, "click", StringComparison.OrdinalIgnoreCase))
            {
                list.Add(MakeMouseFlag(downFlag));
                list.Add(MakeMouseFlag(upFlag));
            }
            else if (string.Equals(action, "up", StringComparison.OrdinalIgnoreCase))
            {
                list.Add(MakeMouseFlag(upFlag));
            }
            else
            {
                list.Add(MakeMouseFlag(downFlag));
            }
            Win32Native.SendInput((uint)list.Count, list.ToArray(), Marshal.SizeOf(typeof(Win32Native.INPUT)));
        }

        private static Win32Native.INPUT MakeMouseFlag(uint flag)
        {
            Win32Native.INPUT inp = new Win32Native.INPUT();
            inp.type = Win32Native.INPUT_MOUSE;
            inp.u.mi.dwFlags = flag;
            return inp;
        }

        public static void MouseWheel(MonitorDescriptor mon, double nx, double ny, int deltaX, int deltaY)
        {
            MoveMouse(mon, nx, ny);
            List<Win32Native.INPUT> list = new List<Win32Native.INPUT>(2);
            if (deltaY != 0)
            {
                Win32Native.INPUT v = new Win32Native.INPUT();
                v.type = Win32Native.INPUT_MOUSE;
                v.u.mi.dwFlags = Win32Native.MOUSEEVENTF_WHEEL;
                v.u.mi.mouseData = unchecked((uint)deltaY);
                list.Add(v);
            }
            if (deltaX != 0)
            {
                Win32Native.INPUT h = new Win32Native.INPUT();
                h.type = Win32Native.INPUT_MOUSE;
                h.u.mi.dwFlags = Win32Native.MOUSEEVENTF_HWHEEL;
                h.u.mi.mouseData = unchecked((uint)deltaX);
                list.Add(h);
            }
            if (list.Count > 0)
            {
                Win32Native.SendInput((uint)list.Count, list.ToArray(), Marshal.SizeOf(typeof(Win32Native.INPUT)));
            }
        }

        public static void SendVk(ushort vk, bool keyUp)
        {
            if (vk == 0) return;
            Win32Native.INPUT inp = new Win32Native.INPUT();
            inp.type = Win32Native.INPUT_KEYBOARD;
            inp.u.ki.wVk = vk;
            inp.u.ki.wScan = (ushort)Win32Native.MapVirtualKey(vk, Win32Native.MAPVK_VK_TO_VSC);
            uint flags = keyUp ? Win32Native.KEYEVENTF_KEYUP : 0u;
            if (ExtendedVks.Contains(vk)) flags |= Win32Native.KEYEVENTF_EXTENDEDKEY;
            inp.u.ki.dwFlags = flags;
            Win32Native.SendInput(1, new Win32Native.INPUT[] { inp }, Marshal.SizeOf(typeof(Win32Native.INPUT)));
        }

        public static void SendCombo(string combo, bool isSystem, bool allowSecureDesktop)
        {
            string c = (combo ?? "").Trim().ToLowerInvariant();
            if (c == "ctrl_alt_del")
            {
                if (isSystem && allowSecureDesktop)
                {
                    try { Win32Native.SendSAS(false); } catch { }
                }
                return;
            }
            if (c == "alt_tab")
            {
                SendVk(0x12, false); SendVk(0x09, false); SendVk(0x09, true); SendVk(0x12, true);
            }
            else if (c == "ctrl_shift_esc" || c == "task_manager")
            {
                SendVk(0x11, false); SendVk(0x10, false); SendVk(0x1B, false);
                SendVk(0x1B, true); SendVk(0x10, true); SendVk(0x11, true);
            }
            else if (c == "win_d")
            {
                SendVk(0x5B, false); SendVk(0x44, false); SendVk(0x44, true); SendVk(0x5B, true);
            }
            else if (c == "win_l")
            {
                SendVk(0x5B, false); SendVk(0x4C, false); SendVk(0x4C, true); SendVk(0x5B, true);
            }
            else if (c == "win")
            {
                SendVk(0x5B, false); SendVk(0x5B, true);
            }
        }

        public static void SendUnicodeText(string text)
        {
            if (string.IsNullOrEmpty(text)) return;
            int maxLen = Math.Min(text.Length, 4096);
            List<Win32Native.INPUT> list = new List<Win32Native.INPUT>(maxLen * 2);
            for (int i = 0; i < maxLen; i++)
            {
                char ch = text[i];
                if (ch == '\r') continue;
                if (ch == '\n')
                {
                    Win32Native.INPUT kd = new Win32Native.INPUT { type = Win32Native.INPUT_KEYBOARD };
                    kd.u.ki.wVk = 0x0D;
                    Win32Native.INPUT ku = new Win32Native.INPUT { type = Win32Native.INPUT_KEYBOARD };
                    ku.u.ki.wVk = 0x0D;
                    ku.u.ki.dwFlags = Win32Native.KEYEVENTF_KEYUP;
                    list.Add(kd);
                    list.Add(ku);
                    continue;
                }
                Win32Native.INPUT down = new Win32Native.INPUT { type = Win32Native.INPUT_KEYBOARD };
                down.u.ki.wScan = ch;
                down.u.ki.dwFlags = Win32Native.KEYEVENTF_UNICODE;
                Win32Native.INPUT up = new Win32Native.INPUT { type = Win32Native.INPUT_KEYBOARD };
                up.u.ki.wScan = ch;
                up.u.ki.dwFlags = Win32Native.KEYEVENTF_UNICODE | Win32Native.KEYEVENTF_KEYUP;
                list.Add(down);
                list.Add(up);
            }
            if (list.Count > 0)
            {
                Win32Native.SendInput((uint)list.Count, list.ToArray(), Marshal.SizeOf(typeof(Win32Native.INPUT)));
            }
        }

        public static string ReadClipboardSta()
        {
            string result = "";
            Thread t = new Thread(() =>
            {
                try { if (Clipboard.ContainsText()) result = Clipboard.GetText() ?? ""; } catch { }
            });
            t.SetApartmentState(ApartmentState.STA);
            t.IsBackground = true;
            t.Start();
            t.Join(1500);
            if (result.Length > 65536) result = result.Substring(0, 65536);
            return result;
        }

        public static void WriteClipboardSta(string text)
        {
            if (text == null) return;
            string bounded = text.Length > 65536 ? text.Substring(0, 65536) : text;
            Thread t = new Thread(() =>
            {
                try { Clipboard.SetText(bounded); } catch { }
            });
            t.SetApartmentState(ApartmentState.STA);
            t.IsBackground = true;
            t.Start();
            t.Join(1500);
        }
    }

    internal sealed class SafetyOverlayWindow : Form
    {
        private readonly Action _onEmergencyStop;

        public SafetyOverlayWindow(string actorLabel, bool showBanner, Action onEmergencyStop)
        {
            _onEmergencyStop = onEmergencyStop;
            FormBorderStyle = FormBorderStyle.None;
            ShowInTaskbar = false;
            TopMost = true;
            StartPosition = FormStartPosition.Manual;
            BackColor = Color.FromArgb(20, 26, 36);
            ForeColor = Color.FromArgb(240, 245, 252);
            Height = 34;
            Width = 420;
            Screen primary = Screen.PrimaryScreen;
            Left = primary != null ? primary.Bounds.Left + (primary.Bounds.Width - Width) / 2 : 200;
            Top = primary != null ? primary.Bounds.Top + 8 : 8;
            Opacity = showBanner ? 0.92 : 0.0;

            Label lbl = new Label
            {
                AutoSize = false,
                Text = "AgentHub 远程协助中 (" + actorLabel + ") · Ctrl+Alt+End 断开",
                ForeColor = Color.FromArgb(240, 245, 252),
                Font = new Font("Microsoft YaHei UI", 9f, FontStyle.Regular),
                Bounds = new Rectangle(12, 0, 336, 34),
                TextAlign = ContentAlignment.MiddleLeft
            };
            Button btn = new Button
            {
                Text = "断开",
                FlatStyle = FlatStyle.Flat,
                BackColor = Color.FromArgb(210, 48, 48),
                ForeColor = Color.White,
                Font = new Font("Microsoft YaHei UI", 8.5f, FontStyle.Bold),
                Bounds = new Rectangle(352, 5, 58, 24)
            };
            btn.FlatAppearance.BorderSize = 0;
            btn.Click += delegate { if (_onEmergencyStop != null) _onEmergencyStop(); };
            Controls.Add(lbl);
            Controls.Add(btn);
        }

        protected override CreateParams CreateParams
        {
            get
            {
                CreateParams cp = base.CreateParams;
                cp.ExStyle |= 0x08000000 | 0x00000080 | 0x00000008; // WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST
                return cp;
            }
        }

        protected override bool ShowWithoutActivation { get { return true; } }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            Win32Native.RegisterHotKey(Handle, 9001, Win32Native.MOD_CONTROL | Win32Native.MOD_ALT, Win32Native.VK_END);
            Win32Native.RegisterHotKey(Handle, 9002, Win32Native.MOD_CONTROL | Win32Native.MOD_ALT, Win32Native.VK_PAUSE);
        }

        protected override void OnHandleDestroyed(EventArgs e)
        {
            Win32Native.UnregisterHotKey(Handle, 9001);
            Win32Native.UnregisterHotKey(Handle, 9002);
            base.OnHandleDestroyed(e);
        }

        protected override void WndProc(ref Message m)
        {
            if (m.Msg == Win32Native.WM_HOTKEY)
            {
                if (_onEmergencyStop != null) _onEmergencyStop();
                return;
            }
            base.WndProc(ref m);
        }
    }
}
