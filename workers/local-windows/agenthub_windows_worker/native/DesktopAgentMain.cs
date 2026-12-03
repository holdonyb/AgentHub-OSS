using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Net;
using System.Net.WebSockets;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;

namespace AgentHubDesktop
{
    internal sealed class OutboundMessage
    {
        public bool IsBinary;
        public byte[] BinaryPayload;
        public string TextPayload;
    }

    internal static class DesktopAgentProgram
    {
        private const int GridCols = 8;
        private const int GridRows = 8;
        private static readonly ImageCodecInfo JpegEncoder = FindEncoder(ImageFormat.Jpeg);

        private static volatile bool _stopping;
        private static volatile int _exitCode;
        private static volatile int _selectedMonitorIndex;
        private static volatile bool _forceKeyframe = true;
        private static volatile string _qualityMode = "auto";
        private static volatile string _effectiveQuality = "sharp";
        private static volatile bool _fullFrameTiles;
        private static volatile int _currentStreamWidth = 1920;
        private static volatile int _currentStreamHeight = 1080;
        private static readonly Stopwatch _sessionClock = Stopwatch.StartNew();
        private static readonly long[] _sentSeqRing = new long[64];
        private static readonly uint[] _sentTsRing = new uint[64];
        private static long _ackRttMs = -1L;
        private static long _lastSentSeq;
        private static long _lastAckedSeq;
        private static long _lastFrameSentTickMs;

        private static ImageCodecInfo FindEncoder(ImageFormat fmt)
        {
            foreach (ImageCodecInfo info in ImageCodecInfo.GetImageEncoders())
            {
                if (info.FormatID == fmt.Guid) return info;
            }
            return null;
        }

        private static byte[] EncodeRegion(Bitmap bmp, Rectangle rect, bool usePng, long jpegQuality)
        {
            using (Bitmap sub = (rect.X == 0 && rect.Y == 0 && rect.Width == bmp.Width && rect.Height == bmp.Height)
                ? null
                : bmp.Clone(rect, PixelFormat.Format24bppRgb))
            using (MemoryStream ms = new MemoryStream(32768))
            {
                Bitmap target = sub ?? bmp;
                if (usePng || JpegEncoder == null)
                {
                    target.Save(ms, ImageFormat.Png);
                }
                else
                {
                    using (EncoderParameters ep = new EncoderParameters(1))
                    {
                        ep.Param[0] = new EncoderParameter(System.Drawing.Imaging.Encoder.Quality, jpegQuality);
                        target.Save(ms, JpegEncoder, ep);
                    }
                }
                return ms.ToArray();
            }
        }

        private static unsafe ulong ComputeDirtyGridMask(
            Bitmap curr,
            ref byte[] prevRaw,
            ref byte[] scratchRaw,
            bool forceReset)
        {
            int w = curr.Width;
            int h = curr.Height;
            Rectangle full = new Rectangle(0, 0, w, h);
            BitmapData data = curr.LockBits(full, ImageLockMode.ReadOnly, PixelFormat.Format32bppRgb);
            try
            {
                int stride = Math.Abs(data.Stride);
                int totalBytes = stride * h;
                if (scratchRaw == null || scratchRaw.Length != totalBytes)
                {
                    scratchRaw = new byte[totalBytes];
                }
                System.Runtime.InteropServices.Marshal.Copy(data.Scan0, scratchRaw, 0, totalBytes);

                if (forceReset || prevRaw == null || prevRaw.Length != totalBytes)
                {
                    if (prevRaw == null || prevRaw.Length != totalBytes)
                    {
                        prevRaw = new byte[totalBytes];
                    }
                    Buffer.BlockCopy(scratchRaw, 0, prevRaw, 0, totalBytes);
                    return ulong.MaxValue;
                }

                ulong mask = 0UL;
                int cellW = Math.Max(1, (w + GridCols - 1) / GridCols);
                int cellH = Math.Max(1, (h + GridRows - 1) / GridRows);

                fixed (byte* pCur = scratchRaw)
                fixed (byte* pPrv = prevRaw)
                {
                    for (int gy = 0; gy < GridRows; gy++)
                    {
                        int yStart = gy * cellH;
                        int yEnd = Math.Min(h, yStart + cellH);
                        if (yStart >= h) break;

                        for (int gx = 0; gx < GridCols; gx++)
                        {
                            int xStart = gx * cellW;
                            int xEnd = Math.Min(w, xStart + cellW);
                            if (xStart >= w) break;

                            int byteXStart = xStart * 4;
                            int byteWidth = (xEnd - xStart) * 4;
                            int ulongCount = byteWidth / 8;
                            bool changed = false;

                            for (int y = yStart; y < yEnd; y++)
                            {
                                byte* rowCur = pCur + y * stride + byteXStart;
                                byte* rowPrv = pPrv + y * stride + byteXStart;
                                ulong* uCur = (ulong*)rowCur;
                                ulong* uPrv = (ulong*)rowPrv;
                                for (int i = 0; i < ulongCount; i++)
                                {
                                    if ((uCur[i] ^ uPrv[i]) != 0UL)
                                    {
                                        changed = true;
                                        break;
                                    }
                                }
                                if (!changed)
                                {
                                    for (int b = ulongCount * 8; b < byteWidth; b++)
                                    {
                                        if (rowCur[b] != rowPrv[b])
                                        {
                                            changed = true;
                                            break;
                                        }
                                    }
                                }
                                if (changed) break;
                            }

                            if (changed)
                            {
                                mask |= (1UL << (gy * GridCols + gx));
                            }
                        }
                    }
                }

                if (mask != 0UL)
                {
                    byte[] tmp = prevRaw;
                    prevRaw = scratchRaw;
                    scratchRaw = tmp;
                }
                return mask;
            }
            finally
            {
                curr.UnlockBits(data);
            }
        }

        private static List<Rectangle> MergeMaskToRects(ulong mask, int screenW, int screenH)
        {
            List<Rectangle> rects = new List<Rectangle>();
            if (mask == 0UL) return rects;
            int cellW = Math.Max(1, (screenW + GridCols - 1) / GridCols);
            int cellH = Math.Max(1, (screenH + GridRows - 1) / GridRows);

            for (int gy = 0; gy < GridRows; gy++)
            {
                int y = gy * cellH;
                if (y >= screenH) break;
                int h = Math.Min(cellH, screenH - y);

                int gx = 0;
                while (gx < GridCols)
                {
                    if ((mask & (1UL << (gy * GridCols + gx))) == 0UL)
                    {
                        gx++;
                        continue;
                    }
                    int startGx = gx;
                    while (gx < GridCols && (mask & (1UL << (gy * GridCols + gx))) != 0UL)
                    {
                        gx++;
                    }
                    int x = startGx * cellW;
                    int w = Math.Min((gx - startGx) * cellW, screenW - x);
                    if (w > 0 && h > 0)
                    {
                        rects.Add(new Rectangle(x, y, w, h));
                    }
                }
            }
            return rects;
        }

        private static bool CaptureMonitorIntoBitmap(MonitorDescriptor mon, Bitmap bmp)
        {
            IntPtr hdcScreen = Win32Native.GetDC(IntPtr.Zero);
            if (hdcScreen != IntPtr.Zero)
            {
                try
                {
                    using (Graphics g = Graphics.FromImage(bmp))
                    {
                        IntPtr hdcMem = g.GetHdc();
                        try
                        {
                            if (Win32Native.BitBlt(hdcMem, 0, 0, mon.Width, mon.Height, hdcScreen, mon.Left, mon.Top, Win32Native.SRCCOPY | Win32Native.CAPTUREBLT))
                            {
                                return true;
                            }
                            if (Win32Native.BitBlt(hdcMem, 0, 0, mon.Width, mon.Height, hdcScreen, mon.Left, mon.Top, Win32Native.SRCCOPY))
                            {
                                return true;
                            }
                        }
                        finally { g.ReleaseHdc(hdcMem); }
                    }
                }
                finally { Win32Native.ReleaseDC(IntPtr.Zero, hdcScreen); }
            }

            IntPtr hdcDisplay = Win32Native.CreateDCW("DISPLAY", mon.Name, null, IntPtr.Zero);
            if (hdcDisplay == IntPtr.Zero)
            {
                hdcDisplay = Win32Native.CreateDCW("DISPLAY", null, null, IntPtr.Zero);
            }
            if (hdcDisplay != IntPtr.Zero)
            {
                try
                {
                    using (Graphics g = Graphics.FromImage(bmp))
                    {
                        IntPtr hdcMem = g.GetHdc();
                        try
                        {
                            if (Win32Native.BitBlt(hdcMem, 0, 0, mon.Width, mon.Height, hdcDisplay, mon.Left, mon.Top, Win32Native.SRCCOPY))
                            {
                                return true;
                            }
                        }
                        finally { g.ReleaseHdc(hdcMem); }
                    }
                }
                finally { Win32Native.DeleteDC(hdcDisplay); }
            }

            return false;
        }

        private static void RenderSyntheticDesktopPattern(Bitmap bmp)
        {
            using (Graphics g = Graphics.FromImage(bmp))
            using (SolidBrush bg = new SolidBrush(Color.FromArgb(18, 24, 38)))
            using (SolidBrush card = new SolidBrush(Color.FromArgb(30, 41, 59)))
            using (Pen accent = new Pen(Color.FromArgb(56, 189, 248), 2f))
            {
                g.FillRectangle(bg, 0, 0, bmp.Width, bmp.Height);
                int cw = Math.Min(480, bmp.Width - 32);
                int ch = Math.Min(220, bmp.Height - 32);
                if (cw > 16 && ch > 16)
                {
                    Rectangle r = new Rectangle((bmp.Width - cw) / 2, (bmp.Height - ch) / 2, cw, ch);
                    g.FillRectangle(card, r);
                    g.DrawRectangle(accent, r);
                }
            }
        }

        private static int RunSelfTest()
        {
            Stopwatch sw = Stopwatch.StartNew();
            List<MonitorDescriptor> monitors = Win32Native.EnumeratePhysicalMonitors();
            MonitorDescriptor mon = monitors[0];
            using (Bitmap bmp = new Bitmap(mon.Width, mon.Height, PixelFormat.Format32bppRgb))
            {
                bool gdiOk = CaptureMonitorIntoBitmap(mon, bmp);
                if (!gdiOk)
                {
                    RenderSyntheticDesktopPattern(bmp);
                }

                byte[] prev = null;
                byte[] scratch = null;
                ComputeDirtyGridMask(bmp, ref prev, ref scratch, true);
                long diffStart = sw.ElapsedMilliseconds;
                ulong secondMask = ComputeDirtyGridMask(bmp, ref prev, ref scratch, false);
                long diffMs = sw.ElapsedMilliseconds - diffStart;

                byte[] jpg = EncodeRegion(bmp, new Rectangle(0, 0, mon.Width, mon.Height), false, 84L);
                List<EncodedTile> tiles = new List<EncodedTile>
                {
                    new EncodedTile { X = 0, Y = 0, W = (ushort)mon.Width, H = (ushort)mon.Height, Codec = AhrfWriter.CodecJpeg, Data = jpg }
                };
                byte[] frame = AhrfWriter.Pack(AhrfWriter.KindKeyframeFull, AhrfWriter.FlagCursorVisible, 0, 1, mon.Width, mon.Height, 100, 100, (uint)sw.ElapsedMilliseconds, tiles);

                JavaScriptSerializer js = new JavaScriptSerializer();
                Console.WriteLine(js.Serialize(new Dictionary<string, object>
                {
                    { "ok", true },
                    { "monitors", monitors.Count },
                    { "primary_width", mon.Width },
                    { "primary_height", mon.Height },
                    { "capture_source", gdiOk ? "gdi_bitblt" : "synthetic_headless" },
                    { "is_system", Win32Native.IsRunningAsSystem() },
                    { "identical_diff_mask", secondMask },
                    { "diff_scan_ms", diffMs },
                    { "ahrf_bytes", frame.Length },
                    { "total_ms", sw.ElapsedMilliseconds }
                }));
            }
            return 0;
        }

        private static int RunPromptConsent(string actorEmail, string modeLabel)
        {
            string msg = string.Format("成员 {0} 请求对本机进行「{1}」。\n\n允许后屏幕顶部将显示状态提示，您可随时按 Ctrl+Alt+End 立即断开。", actorEmail, modeLabel);
            DialogResult res = MessageBox.Show(msg, "AgentHub 远程协助请求", MessageBoxButtons.YesNo, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2, MessageBoxOptions.DefaultDesktopOnly);
            return res == DialogResult.Yes ? 10 : 11;
        }

        private static string NormalizeQualityMode(string raw)
        {
            string p = (raw ?? "").Trim().ToLowerInvariant();
            if (p == "smooth" || p == "smooth_motion") return "smooth";
            if (p == "sharp" || p == "sharp_text") return "sharp";
            return "auto";
        }

        private static string ResolveEffectiveQuality(string mode, string currentEffective, long rttMs)
        {
            if (mode == "sharp") return "sharp";
            if (mode == "smooth") return "smooth";
            if (rttMs < 0L) return currentEffective == "smooth" ? "smooth" : "sharp";
            if (rttMs >= 220L) return "smooth";
            if (rttMs < 120L) return "sharp";
            return currentEffective == "smooth" ? "smooth" : "sharp";
        }

        private static void RecordSentFrameTimestamp(uint seq, uint captureTsMs)
        {
            int slot = (int)(seq & 63u);
            Interlocked.Exchange(ref _sentSeqRing[slot], (long)seq);
            _sentTsRing[slot] = captureTsMs;
        }

        private static void UpdateAckRtt(long ackSeq, object rawCaptureTs)
        {
            uint nowTs = unchecked((uint)_sessionClock.ElapsedMilliseconds);
            bool hasSample = false;
            long sampleMs = 0L;
            if (rawCaptureTs != null)
            {
                try
                {
                    uint capTs = unchecked((uint)Convert.ToInt64(rawCaptureTs));
                    sampleMs = (long)unchecked((uint)(nowTs - capTs));
                    hasSample = true;
                }
                catch { }
            }
            if (!hasSample && ackSeq > 0)
            {
                int slot = (int)(ackSeq & 63L);
                if (Interlocked.Read(ref _sentSeqRing[slot]) == ackSeq)
                {
                    uint sentTs = _sentTsRing[slot];
                    sampleMs = (long)unchecked((uint)(nowTs - sentTs));
                    hasSample = true;
                }
            }
            if (!hasSample || sampleMs < 0L || sampleMs > 30000L) return;

            long prev = Interlocked.Read(ref _ackRttMs);
            long smoothed = prev < 0L ? sampleMs : (long)Math.Round(prev * 0.65 + sampleMs * 0.35);
            Interlocked.Exchange(ref _ackRttMs, smoothed);

            string nextEff = ResolveEffectiveQuality(_qualityMode, _effectiveQuality, smoothed);
            if (nextEff != _effectiveQuality)
            {
                _effectiveQuality = nextEff;
                _forceKeyframe = true;
            }
        }

        private static void EnqueueOutbound(BlockingCollection<OutboundMessage> outbox, OutboundMessage msg)
        {
            if (outbox.IsAddingCompleted) return;
            try
            {
                while (!outbox.TryAdd(msg, 0))
                {
                    OutboundMessage dropped;
                    if (!outbox.TryTake(out dropped)) break;
                }
            }
            catch { }
        }

        [STAThread]
        public static int Main(string[] args)
        {
            WindowsFormsSynchronizationContext.AutoInstall = false;
            Win32Native.EnablePerMonitorDpiV2();
            ServicePointManager.SecurityProtocol = SecurityProtocolType.Tls12 | (SecurityProtocolType)12288;

            if (args != null && args.Length > 0)
            {
                if (args[0] == "--self-test") return RunSelfTest();
                if (args[0] == "--prompt-consent")
                {
                    string who = args.Length > 1 ? args[1] : "团队成员";
                    string modeText = args.Length > 2 ? args[2] : "看屏排查";
                    return RunPromptConsent(who, modeText);
                }
            }

            string wsUrl = Environment.GetEnvironmentVariable("AGENTHUB_ASSIST_WS_URL") ?? "";
            string mode = (Environment.GetEnvironmentVariable("AGENTHUB_ASSIST_MODE") ?? "view").Trim().ToLowerInvariant();
            string actorLabel = Environment.GetEnvironmentVariable("AGENTHUB_ASSIST_ACTOR") ?? "授权成员";
            bool showBanner = (Environment.GetEnvironmentVariable("AGENTHUB_ASSIST_SHOW_BANNER") ?? "0") == "1" || mode != "unattended";
            bool syntheticTestPattern = (Environment.GetEnvironmentVariable("AGENTHUB_ASSIST_TEST_PATTERN") ?? "0") == "1";
            if (string.IsNullOrWhiteSpace(wsUrl))
            {
                Console.Error.WriteLine("Missing AGENTHUB_ASSIST_WS_URL");
                return 2;
            }

            bool allowInput = mode == "unattended" || mode == "control";
            bool allowSecureDesktop = mode == "unattended";
            bool isSystem = Win32Native.IsRunningAsSystem();

            SafetyOverlayWindow overlay = null;
            Thread uiThread = new Thread(() =>
            {
                try
                {
                    Application.EnableVisualStyles();
                    overlay = new SafetyOverlayWindow(actorLabel, showBanner, () =>
                    {
                        _exitCode = 42;
                        _stopping = true;
                        try { Application.ExitThread(); } catch { }
                    });
                    Application.Run(overlay);
                }
                catch { }
            });
            uiThread.SetApartmentState(ApartmentState.STA);
            uiThread.IsBackground = true;
            uiThread.Start();

            try
            {
                Task.Run(() => RunSessionLoop(wsUrl, allowInput, allowSecureDesktop, isSystem, syntheticTestPattern)).GetAwaiter().GetResult();
            }
            catch (Exception ex)
            {
                Console.Error.WriteLine("DesktopAgent session ended: " + ex.Message);
            }
            finally
            {
                _stopping = true;
                try { if (overlay != null && overlay.IsHandleCreated) overlay.BeginInvoke((MethodInvoker)(() => overlay.Close())); } catch { }
            }
            return _exitCode;
        }

        private static async Task RunSessionLoop(
            string wsUrl,
            bool allowInput,
            bool allowSecureDesktop,
            bool isSystem,
            bool syntheticTestPattern)
        {
            JavaScriptSerializer json = new JavaScriptSerializer { MaxJsonLength = 1024 * 1024 };

            using (ClientWebSocket ws = new ClientWebSocket())
            using (CancellationTokenSource cts = new CancellationTokenSource())
            using (BlockingCollection<OutboundMessage> outbox = new BlockingCollection<OutboundMessage>(12))
            using (BlockingCollection<Dictionary<string, object>> inputQueue = new BlockingCollection<Dictionary<string, object>>(256))
            {
                Uri targetUri = new Uri(wsUrl);
                if (targetUri.IsLoopback)
                {
                    ws.Options.Proxy = new WebProxy();
                }
                ws.Options.KeepAliveInterval = TimeSpan.FromSeconds(15);
                await ws.ConnectAsync(targetUri, cts.Token).ConfigureAwait(false);

                List<MonitorDescriptor> monitors = syntheticTestPattern
                    ? new List<MonitorDescriptor>
                    {
                        new MonitorDescriptor { Index = 0, Name = "SYNTHETIC1", Left = 0, Top = 0, Width = 640, Height = 360, Primary = true }
                    }
                    : Win32Native.EnumeratePhysicalMonitors();

                List<Dictionary<string, object>> monList = new List<Dictionary<string, object>>();
                foreach (MonitorDescriptor m in monitors)
                {
                    monList.Add(new Dictionary<string, object>
                    {
                        { "index", m.Index }, { "name", m.Name },
                        { "width", m.Width }, { "height", m.Height }, { "primary", m.Primary }
                    });
                }

                string helloPayload = json.Serialize(new Dictionary<string, object>
                {
                    { "type", "hello" },
                    { "monitors", monList },
                    { "desktop_name", "Default" },
                    { "is_secure_desktop", false },
                    { "capabilities", new Dictionary<string, object>
                        {
                            { "uac_secure_desktop", isSystem && allowSecureDesktop },
                            { "send_sas", isSystem && allowSecureDesktop },
                            { "input_control", allowInput },
                            { "laser_pointer", true },
                            { "clipboard", allowInput }
                        }
                    }
                });
                EnqueueOutbound(outbox, new OutboundMessage { IsBinary = false, TextPayload = helloPayload });

                Thread captureThread = new Thread(() =>
                    CaptureThreadMain(monitors, allowInput, allowSecureDesktop, syntheticTestPattern, json, outbox, cts))
                {
                    IsBackground = true,
                    Name = "agenthub-desktop-capture"
                };

                Thread inputThread = new Thread(() =>
                    InputThreadMain(monitors, allowInput, allowSecureDesktop, isSystem, json, inputQueue, outbox, cts))
                {
                    IsBackground = true,
                    Name = "agenthub-desktop-input"
                };

                captureThread.Start();
                inputThread.Start();

                Task senderTask = Task.Run(() => OutboundSenderLoop(ws, outbox, cts));
                Task recvTask = Task.Run(() => ReceiveControlLoop(ws, json, monitors.Count, allowInput, inputQueue, outbox, cts));

                try
                {
                    while (!_stopping && ws.State == WebSocketState.Open && !cts.IsCancellationRequested)
                    {
                        await Task.Delay(50, cts.Token).ConfigureAwait(false);
                    }
                }
                catch (OperationCanceledException) { }
                finally
                {
                    _stopping = true;
                    cts.Cancel();
                    try { outbox.CompleteAdding(); } catch { }
                    try { inputQueue.CompleteAdding(); } catch { }
                    captureThread.Join(1500);
                    inputThread.Join(1500);
                }
                try { await Task.WhenAll(senderTask, recvTask).ConfigureAwait(false); } catch { }
            }
        }

        private static async Task OutboundSenderLoop(
            ClientWebSocket ws,
            BlockingCollection<OutboundMessage> outbox,
            CancellationTokenSource cts)
        {
            try
            {
                foreach (OutboundMessage msg in outbox.GetConsumingEnumerable(cts.Token))
                {
                    if (_stopping || ws.State != WebSocketState.Open) break;
                    if (msg.IsBinary && msg.BinaryPayload != null)
                    {
                        await ws.SendAsync(new ArraySegment<byte>(msg.BinaryPayload), WebSocketMessageType.Binary, true, cts.Token).ConfigureAwait(false);
                    }
                    else if (!msg.IsBinary && msg.TextPayload != null)
                    {
                        byte[] raw = Encoding.UTF8.GetBytes(msg.TextPayload);
                        await ws.SendAsync(new ArraySegment<byte>(raw), WebSocketMessageType.Text, true, cts.Token).ConfigureAwait(false);
                    }
                }
            }
            catch
            {
                _stopping = true;
                cts.Cancel();
            }
        }

        private static void CaptureThreadMain(
            List<MonitorDescriptor> monitors,
            bool allowInput,
            bool allowSecureDesktop,
            bool syntheticTestPattern,
            JavaScriptSerializer json,
            BlockingCollection<OutboundMessage> outbox,
            CancellationTokenSource cts)
        {
            uint frameSeq = 0;
            int activeMonIdx = -1;
            string activeQualityTier = "sharp";
            Bitmap captureBmp = null;
            Bitmap scaledBmp = null;
            byte[] prevRaw = null;
            byte[] scratchRaw = null;
            ulong pendingPolishMask = 0UL;
            long lastMotionTickMs = 0;
            int lastCursorX = -99999;
            int lastCursorY = -99999;
            bool lastCursorVis = true;
            bool syntheticRenderedOnce = false;

            using (DesktopSessionSync deskSync = new DesktopSessionSync())
            {
                try
                {
                    while (!_stopping && !cts.IsCancellationRequested)
                    {
                        bool deskStateChanged = !syntheticTestPattern && deskSync.SyncToActiveInputDesktop();
                        bool isSecure = deskSync.IsSecureDesktop;
                        bool uacNeeded = deskSync.UacElevationNeeded || (isSecure && !allowSecureDesktop);

                        if (deskStateChanged)
                        {
                            _forceKeyframe = true;
                            string dMsg = json.Serialize(new Dictionary<string, object>
                            {
                                { "type", "desktop_changed" },
                                { "desktop_name", deskSync.CurrentDesktopName },
                                { "is_secure_desktop", isSecure },
                                { "uac_elevation_needed", uacNeeded }
                            });
                            EnqueueOutbound(outbox, new OutboundMessage { IsBinary = false, TextPayload = dMsg });
                        }

                        int targetIdx = Math.Max(0, Math.Min(monitors.Count - 1, _selectedMonitorIndex));
                        MonitorDescriptor mon = monitors[targetIdx];
                        string tier = ResolveEffectiveQuality(_qualityMode, _effectiveQuality, Interlocked.Read(ref _ackRttMs));
                        _effectiveQuality = tier;
                        bool isSmooth = tier == "smooth";
                        bool fullFrameOnly = _fullFrameTiles;
                        int streamW = isSmooth ? Math.Max(64, (int)Math.Round(mon.Width * 0.65)) : mon.Width;
                        int streamH = isSmooth ? Math.Max(64, (int)Math.Round(mon.Height * 0.65)) : mon.Height;
                        _currentStreamWidth = streamW;
                        _currentStreamHeight = streamH;

                        if (targetIdx != activeMonIdx || captureBmp == null || captureBmp.Width != mon.Width || captureBmp.Height != mon.Height)
                        {
                            if (captureBmp != null) captureBmp.Dispose();
                            captureBmp = new Bitmap(mon.Width, mon.Height, PixelFormat.Format32bppRgb);
                            if (scaledBmp != null) { scaledBmp.Dispose(); scaledBmp = null; }
                            prevRaw = null;
                            scratchRaw = null;
                            pendingPolishMask = 0UL;
                            syntheticRenderedOnce = false;
                            activeMonIdx = targetIdx;
                            activeQualityTier = tier;
                            _forceKeyframe = true;
                        }
                        else if (tier != activeQualityTier)
                        {
                            if (scaledBmp != null) { scaledBmp.Dispose(); scaledBmp = null; }
                            prevRaw = null;
                            scratchRaw = null;
                            pendingPolishMask = 0UL;
                            activeQualityTier = tier;
                            _forceKeyframe = true;
                        }

                        if (isSmooth && (scaledBmp == null || scaledBmp.Width != streamW || scaledBmp.Height != streamH))
                        {
                            if (scaledBmp != null) scaledBmp.Dispose();
                            scaledBmp = new Bitmap(streamW, streamH, PixelFormat.Format32bppRgb);
                            prevRaw = null;
                            scratchRaw = null;
                        }

                        long nowMs = _sessionClock.ElapsedMilliseconds;
                        long lastSentMs = Interlocked.Read(ref _lastFrameSentTickMs);
                        long minIntervalMs = isSmooth ? 66L : (fullFrameOnly ? 84L : 16L);
                        if (!_forceKeyframe && lastSentMs > 0 && (nowMs - lastSentMs) < minIntervalMs)
                        {
                            int sleepMs = (int)Math.Max(4L, Math.Min(25L, minIntervalMs - (nowMs - lastSentMs)));
                            Thread.Sleep(sleepMs);
                            continue;
                        }

                        Interlocked.Exchange(ref _lastSentSeq, frameSeq);
                        long inFlight = (long)frameSeq - Interlocked.Read(ref _lastAckedSeq);
                        if (inFlight >= 2 && (nowMs - lastSentMs) < 450)
                        {
                            Thread.Sleep(6);
                            continue;
                        }

                        bool bitBltOk = false;
                        if (syntheticTestPattern)
                        {
                            if (!syntheticRenderedOnce)
                            {
                                RenderSyntheticDesktopPattern(captureBmp);
                                syntheticRenderedOnce = true;
                            }
                            bitBltOk = true;
                        }
                        else if (!uacNeeded)
                        {
                            bitBltOk = CaptureMonitorIntoBitmap(mon, captureBmp);
                        }

                        Win32Native.CURSORINFO ci = new Win32Native.CURSORINFO();
                        ci.cbSize = System.Runtime.InteropServices.Marshal.SizeOf(typeof(Win32Native.CURSORINFO));
                        bool hasCursor = !syntheticTestPattern && Win32Native.GetCursorInfo(ref ci);
                        bool cursorVis = syntheticTestPattern || (hasCursor && ((ci.flags & Win32Native.CURSOR_SHOWING) != 0));
                        int physCursorX = syntheticTestPattern ? (mon.Width / 2) : (hasCursor ? (ci.ptScreenPos.X - mon.Left) : 0);
                        int physCursorY = syntheticTestPattern ? (mon.Height / 2) : (hasCursor ? (ci.ptScreenPos.Y - mon.Top) : 0);
                        int relCursorX = isSmooth ? (int)Math.Round(physCursorX * (double)streamW / Math.Max(1, mon.Width)) : physCursorX;
                        int relCursorY = isSmooth ? (int)Math.Round(physCursorY * (double)streamH / Math.Max(1, mon.Height)) : physCursorY;

                        byte flags = 0;
                        if (cursorVis) flags |= AhrfWriter.FlagCursorVisible;
                        if (isSecure) flags |= AhrfWriter.FlagSecureDesktop;
                        if (uacNeeded) flags |= AhrfWriter.FlagUacElevationNeeded;
                        if (allowInput && !uacNeeded && (!isSecure || allowSecureDesktop)) flags |= AhrfWriter.FlagInputEnabled;

                        long jpegQ = isSmooth ? 52L : 82L;

                        if (bitBltOk)
                        {
                            Bitmap activeBmp = captureBmp;
                            if (isSmooth && scaledBmp != null)
                            {
                                using (Graphics gs = Graphics.FromImage(scaledBmp))
                                {
                                    gs.InterpolationMode = System.Drawing.Drawing2D.InterpolationMode.Bilinear;
                                    gs.CompositingMode = System.Drawing.Drawing2D.CompositingMode.SourceCopy;
                                    gs.DrawImage(captureBmp, new Rectangle(0, 0, streamW, streamH), new Rectangle(0, 0, mon.Width, mon.Height), GraphicsUnit.Pixel);
                                }
                                activeBmp = scaledBmp;
                            }

                            uint capTsU32 = unchecked((uint)nowMs);
                            if (_forceKeyframe)
                            {
                                _forceKeyframe = false;
                                ComputeDirtyGridMask(activeBmp, ref prevRaw, ref scratchRaw, true);
                                pendingPolishMask = (isSmooth || fullFrameOnly) ? 0UL : ulong.MaxValue;
                                lastMotionTickMs = nowMs;

                                byte[] fullJpg = EncodeRegion(activeBmp, new Rectangle(0, 0, streamW, streamH), false, jpegQ);
                                frameSeq++;
                                RecordSentFrameTimestamp(frameSeq, capTsU32);
                                Interlocked.Exchange(ref _lastFrameSentTickMs, nowMs);
                                byte[] pkt = AhrfWriter.Pack(
                                    AhrfWriter.KindKeyframeFull, flags, (byte)targetIdx, frameSeq,
                                    streamW, streamH, relCursorX, relCursorY, capTsU32,
                                    new List<EncodedTile> { new EncodedTile { X = 0, Y = 0, W = (ushort)streamW, H = (ushort)streamH, Codec = AhrfWriter.CodecJpeg, Data = fullJpg } });
                                EnqueueOutbound(outbox, new OutboundMessage { IsBinary = true, BinaryPayload = pkt });
                                lastCursorX = relCursorX; lastCursorY = relCursorY; lastCursorVis = cursorVis;
                            }
                            else
                            {
                                ulong dirtyMask = ComputeDirtyGridMask(activeBmp, ref prevRaw, ref scratchRaw, false);
                                if (dirtyMask != 0UL)
                                {
                                    if (fullFrameOnly)
                                    {
                                        pendingPolishMask = 0UL;
                                        lastMotionTickMs = nowMs;
                                        byte[] fullJpg = EncodeRegion(activeBmp, new Rectangle(0, 0, streamW, streamH), false, jpegQ);
                                        frameSeq++;
                                        RecordSentFrameTimestamp(frameSeq, capTsU32);
                                        Interlocked.Exchange(ref _lastFrameSentTickMs, nowMs);
                                        byte[] pkt = AhrfWriter.Pack(
                                            AhrfWriter.KindKeyframeFull, flags, (byte)targetIdx, frameSeq,
                                            streamW, streamH, relCursorX, relCursorY, capTsU32,
                                            new List<EncodedTile> { new EncodedTile { X = 0, Y = 0, W = (ushort)streamW, H = (ushort)streamH, Codec = AhrfWriter.CodecJpeg, Data = fullJpg } });
                                        EnqueueOutbound(outbox, new OutboundMessage { IsBinary = true, BinaryPayload = pkt });
                                        lastCursorX = relCursorX; lastCursorY = relCursorY; lastCursorVis = cursorVis;
                                    }
                                    else
                                    {
                                        List<Rectangle> rects = MergeMaskToRects(dirtyMask, streamW, streamH);
                                        List<EncodedTile> tiles = new List<EncodedTile>(rects.Count);
                                        bool smallSharpUpdate = !isSmooth && rects.Count <= 2 && (rects[0].Width * rects[0].Height) <= (streamW * streamH / 8);
                                        foreach (Rectangle r in rects)
                                        {
                                            byte[] encoded = EncodeRegion(activeBmp, r, smallSharpUpdate, jpegQ);
                                            tiles.Add(new EncodedTile
                                            {
                                                X = (ushort)r.X, Y = (ushort)r.Y, W = (ushort)r.Width, H = (ushort)r.Height,
                                                Codec = smallSharpUpdate ? AhrfWriter.CodecPng : AhrfWriter.CodecJpeg,
                                                Data = encoded
                                            });
                                        }
                                        if (!smallSharpUpdate && !isSmooth)
                                        {
                                            pendingPolishMask |= dirtyMask;
                                        }
                                        lastMotionTickMs = nowMs;
                                        frameSeq++;
                                        RecordSentFrameTimestamp(frameSeq, capTsU32);
                                        Interlocked.Exchange(ref _lastFrameSentTickMs, nowMs);
                                        byte[] pkt = AhrfWriter.Pack(
                                            AhrfWriter.KindDirtyTiles, flags, (byte)targetIdx, frameSeq,
                                            streamW, streamH, relCursorX, relCursorY, capTsU32, tiles);
                                        EnqueueOutbound(outbox, new OutboundMessage { IsBinary = true, BinaryPayload = pkt });
                                        lastCursorX = relCursorX; lastCursorY = relCursorY; lastCursorVis = cursorVis;
                                    }
                                }
                                else if (!isSmooth && !fullFrameOnly && pendingPolishMask != 0UL && (nowMs - lastMotionTickMs) >= 150)
                                {
                                    List<Rectangle> rects = MergeMaskToRects(pendingPolishMask, streamW, streamH);
                                    pendingPolishMask = 0UL;
                                    List<EncodedTile> tiles = new List<EncodedTile>(rects.Count);
                                    foreach (Rectangle r in rects)
                                    {
                                        byte[] png = EncodeRegion(activeBmp, r, true, 100L);
                                        tiles.Add(new EncodedTile
                                        {
                                            X = (ushort)r.X, Y = (ushort)r.Y, W = (ushort)r.Width, H = (ushort)r.Height,
                                            Codec = AhrfWriter.CodecPng, Data = png
                                        });
                                    }
                                    frameSeq++;
                                    RecordSentFrameTimestamp(frameSeq, capTsU32);
                                    Interlocked.Exchange(ref _lastFrameSentTickMs, nowMs);
                                    byte[] pkt = AhrfWriter.Pack(
                                        AhrfWriter.KindLosslessPolish, flags, (byte)targetIdx, frameSeq,
                                        streamW, streamH, relCursorX, relCursorY, capTsU32, tiles);
                                    EnqueueOutbound(outbox, new OutboundMessage { IsBinary = true, BinaryPayload = pkt });
                                    lastCursorX = relCursorX; lastCursorY = relCursorY; lastCursorVis = cursorVis;
                                }
                                else if (relCursorX != lastCursorX || relCursorY != lastCursorY || cursorVis != lastCursorVis)
                                {
                                    byte[] pkt = AhrfWriter.Pack(
                                        AhrfWriter.KindCursorOnly, flags, (byte)targetIdx, frameSeq,
                                        streamW, streamH, relCursorX, relCursorY, capTsU32, null);
                                    EnqueueOutbound(outbox, new OutboundMessage { IsBinary = true, BinaryPayload = pkt });
                                    lastCursorX = relCursorX; lastCursorY = relCursorY; lastCursorVis = cursorVis;
                                }
                            }
                        }
                        else
                        {
                            flags |= AhrfWriter.FlagUacElevationNeeded;
                            byte[] pkt = AhrfWriter.Pack(
                                AhrfWriter.KindCursorOnly, flags, (byte)targetIdx, frameSeq,
                                streamW, streamH, 0, 0, unchecked((uint)nowMs), null);
                            EnqueueOutbound(outbox, new OutboundMessage { IsBinary = true, BinaryPayload = pkt });
                            Thread.Sleep(250);
                            continue;
                        }

                        Thread.Sleep(isSmooth ? 20 : 16);
                    }
                }
                finally
                {
                    if (scaledBmp != null) scaledBmp.Dispose();
                    if (captureBmp != null) captureBmp.Dispose();
                }
            }
        }

        private static void InputThreadMain(
            List<MonitorDescriptor> monitors,
            bool allowInput,
            bool allowSecureDesktop,
            bool isSystem,
            JavaScriptSerializer json,
            BlockingCollection<Dictionary<string, object>> inputQueue,
            BlockingCollection<OutboundMessage> outbox,
            CancellationTokenSource cts)
        {
            using (DesktopSessionSync deskSync = new DesktopSessionSync())
            {
                try
                {
                    foreach (Dictionary<string, object> evt in inputQueue.GetConsumingEnumerable(cts.Token))
                    {
                        if (_stopping || !allowInput || evt == null || !evt.ContainsKey("type")) continue;

                        deskSync.SyncToActiveInputDesktop();
                        bool isSecure = deskSync.IsSecureDesktop;
                        bool uacNeed = deskSync.UacElevationNeeded;
                        if (uacNeed) continue;
                        if (isSecure && !allowSecureDesktop) continue;

                        string type = Convert.ToString(evt["type"]) ?? "";
                        MonitorDescriptor mon = monitors[Math.Max(0, Math.Min(monitors.Count - 1, _selectedMonitorIndex))];

                        if (type == "mouse_move")
                        {
                            InputInjector.MoveMouse(
                                mon,
                                GetNormalizedCoord(evt, "nx", "x", _currentStreamWidth, 0.5),
                                GetNormalizedCoord(evt, "ny", "y", _currentStreamHeight, 0.5));
                        }
                        else if (type == "mouse_button")
                        {
                            InputInjector.MouseButton(
                                mon,
                                GetNormalizedCoord(evt, "nx", "x", _currentStreamWidth, 0.5),
                                GetNormalizedCoord(evt, "ny", "y", _currentStreamHeight, 0.5),
                                Convert.ToString(evt.ContainsKey("button") ? evt["button"] : "left"),
                                Convert.ToString(evt.ContainsKey("action") ? evt["action"] : "down"));
                        }
                        else if (type == "mouse_wheel")
                        {
                            InputInjector.MouseWheel(
                                mon,
                                GetNormalizedCoord(evt, "nx", "x", _currentStreamWidth, 0.5),
                                GetNormalizedCoord(evt, "ny", "y", _currentStreamHeight, 0.5),
                                GetInt(evt, "delta_x", 0),
                                GetInt(evt, "delta_y", 0));
                        }
                        else if (type == "key_event")
                        {
                            int vk = GetInt(evt, "vk", 0);
                            string action = Convert.ToString(evt.ContainsKey("action") ? evt["action"] : "down") ?? "down";
                            if (vk > 0 && vk <= 255)
                            {
                                InputInjector.SendVk((ushort)vk, string.Equals(action, "up", StringComparison.OrdinalIgnoreCase));
                            }
                        }
                        else if (type == "key_combo")
                        {
                            string combo = Convert.ToString(evt.ContainsKey("combo") ? evt["combo"] : "");
                            InputInjector.SendCombo(combo, isSystem, allowSecureDesktop);
                        }
                        else if (type == "text_input")
                        {
                            string inputText = Convert.ToString(evt.ContainsKey("text") ? evt["text"] : "");
                            InputInjector.SendUnicodeText(inputText);
                        }
                        else if (type == "clipboard_get" && !isSecure)
                        {
                            string clip = InputInjector.ReadClipboardSta();
                            string reply = json.Serialize(new Dictionary<string, object> { { "type", "clipboard_data" }, { "text", clip } });
                            EnqueueOutbound(outbox, new OutboundMessage { IsBinary = false, TextPayload = reply });
                        }
                        else if (type == "clipboard_set" && !isSecure)
                        {
                            string clip = Convert.ToString(evt.ContainsKey("text") ? evt["text"] : "");
                            InputInjector.WriteClipboardSta(clip);
                        }
                    }
                }
                catch { }
            }
        }

        private static async Task ReceiveControlLoop(
            ClientWebSocket ws,
            JavaScriptSerializer json,
            int monitorCount,
            bool allowInput,
            BlockingCollection<Dictionary<string, object>> inputQueue,
            BlockingCollection<OutboundMessage> outbox,
            CancellationTokenSource cts)
        {
            byte[] buf = new byte[131072];
            try
            {
                while (!_stopping && ws.State == WebSocketState.Open && !cts.IsCancellationRequested)
                {
                    using (MemoryStream ms = new MemoryStream())
                    {
                        WebSocketReceiveResult res;
                        WebSocketMessageType firstMessageType = WebSocketMessageType.Binary;
                        bool hasFirstFrame = false;
                        bool oversized = false;
                        do
                        {
                            res = await ws.ReceiveAsync(new ArraySegment<byte>(buf), cts.Token).ConfigureAwait(false);
                            if (res.MessageType == WebSocketMessageType.Close)
                            {
                                _stopping = true;
                                cts.Cancel();
                                return;
                            }
                            if (!hasFirstFrame)
                            {
                                firstMessageType = res.MessageType;
                                hasFirstFrame = true;
                            }
                            ms.Write(buf, 0, res.Count);
                        } while (!res.EndOfMessage && ms.Length < 262144);

                        if (ms.Length >= 262144 && !res.EndOfMessage)
                        {
                            oversized = true;
                            while (!res.EndOfMessage && ws.State == WebSocketState.Open && !cts.IsCancellationRequested)
                            {
                                res = await ws.ReceiveAsync(new ArraySegment<byte>(buf), cts.Token).ConfigureAwait(false);
                                if (res.MessageType == WebSocketMessageType.Close)
                                {
                                    _stopping = true;
                                    cts.Cancel();
                                    return;
                                }
                            }
                        }

                        if (oversized || ms.Length > 262144 || firstMessageType != WebSocketMessageType.Text) continue;
                        string text = Encoding.UTF8.GetString(ms.ToArray());
                        Dictionary<string, object> evt;
                        try { evt = json.Deserialize<Dictionary<string, object>>(text); }
                        catch { continue; }
                        if (evt == null || !evt.ContainsKey("type")) continue;

                        string type = Convert.ToString(evt["type"]) ?? "";
                        if (type == "ack" && evt.ContainsKey("frame_seq"))
                        {
                            long seq = Convert.ToInt64(evt["frame_seq"]);
                            long prev = Interlocked.Read(ref _lastAckedSeq);
                            if (seq > prev) Interlocked.Exchange(ref _lastAckedSeq, seq);
                            object rawCapTs = evt.ContainsKey("capture_ts_ms") ? evt["capture_ts_ms"] : null;
                            UpdateAckRtt(seq, rawCapTs);
                            continue;
                        }
                        if (type == "ping")
                        {
                            object ctsVal = evt.ContainsKey("client_ts") ? evt["client_ts"] : null;
                            string pong = json.Serialize(new Dictionary<string, object> { { "type", "pong" }, { "client_ts", ctsVal } });
                            EnqueueOutbound(outbox, new OutboundMessage { IsBinary = false, TextPayload = pong });
                            continue;
                        }
                        if (type == "request_keyframe")
                        {
                            Interlocked.Exchange(ref _lastAckedSeq, Interlocked.Read(ref _lastSentSeq));
                            _forceKeyframe = true;
                            continue;
                        }
                        if ((type == "select_monitor" || type == "set_monitor") && evt.ContainsKey("monitor_index"))
                        {
                            int idx = Convert.ToInt32(evt["monitor_index"]);
                            _selectedMonitorIndex = Math.Max(0, Math.Min(Math.Max(0, monitorCount - 1), idx));
                            _forceKeyframe = true;
                            continue;
                        }
                        if (type == "quality_mode" || type == "set_quality" || type == "set_profile")
                        {
                            string rawMode = type == "quality_mode"
                                ? (evt.ContainsKey("mode") ? Convert.ToString(evt["mode"]) : "auto")
                                : (evt.ContainsKey("profile")
                                    ? Convert.ToString(evt["profile"])
                                    : (evt.ContainsKey("quality")
                                        ? Convert.ToString(evt["quality"])
                                        : (evt.ContainsKey("mode") ? Convert.ToString(evt["mode"]) : "auto")));
                            string norm = NormalizeQualityMode(rawMode);
                            _qualityMode = norm;
                            string nextEff = ResolveEffectiveQuality(norm, _effectiveQuality, Interlocked.Read(ref _ackRttMs));
                            if (nextEff != _effectiveQuality)
                            {
                                _effectiveQuality = nextEff;
                                _forceKeyframe = true;
                            }
                            continue;
                        }
                        if (type == "client_profile")
                        {
                            if (evt.ContainsKey("full_frame_tiles") && evt["full_frame_tiles"] != null)
                            {
                                bool nextFull = false;
                                try { nextFull = Convert.ToBoolean(evt["full_frame_tiles"]); } catch { }
                                if (nextFull != _fullFrameTiles)
                                {
                                    _fullFrameTiles = nextFull;
                                    _forceKeyframe = true;
                                }
                            }
                            continue;
                        }

                        if (!allowInput || inputQueue.IsAddingCompleted) continue;
                        try
                        {
                            while (!inputQueue.TryAdd(evt, 0))
                            {
                                Dictionary<string, object> dropped;
                                if (!inputQueue.TryTake(out dropped)) break;
                            }
                        }
                        catch { }
                    }
                }
            }
            catch
            {
                _stopping = true;
                cts.Cancel();
            }
        }

        private static double GetDouble(Dictionary<string, object> d, string k, double defVal)
        {
            if (!d.ContainsKey(k) || d[k] == null) return defVal;
            try { return Convert.ToDouble(d[k]); } catch { return defVal; }
        }

        private static double GetNormalizedCoord(Dictionary<string, object> d, string normKey, string pixelKey, int streamSpan, double defVal)
        {
            if (d.ContainsKey(normKey) && d[normKey] != null)
            {
                return Math.Max(0.0, Math.Min(1.0, GetDouble(d, normKey, defVal)));
            }
            if (d.ContainsKey(pixelKey) && d[pixelKey] != null)
            {
                double px = GetDouble(d, pixelKey, 0.0);
                double denom = Math.Max(1.0, (double)(streamSpan - 1));
                return Math.Max(0.0, Math.Min(1.0, px / denom));
            }
            return defVal;
        }

        private static int GetInt(Dictionary<string, object> d, string k, int defVal)
        {
            if (!d.ContainsKey(k) || d[k] == null) return defVal;
            try { return Convert.ToInt32(d[k]); } catch { return defVal; }
        }
    }
}
