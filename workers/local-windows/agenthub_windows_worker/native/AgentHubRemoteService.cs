using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Principal;
using System.ServiceProcess;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;

namespace AgentHubRemoteBridge
{
    internal sealed class TrackedAgent
    {
        public Process Proc;
        public int ExitCode;
        public bool Exited;
    }

    public sealed class RemoteBridgeService : ServiceBase
    {
        private volatile bool _stopping;
        private Thread _listenerThread;
        private readonly Dictionary<string, TrackedAgent> _activeAgents = new Dictionary<string, TrackedAgent>();
        private readonly object _agentsLock = new object();
        private string _workerId;
        private string _allowedSid;
        private string _allowedWsScheme;
        private string _allowedWsHost;
        private int _allowedWsPort;

        public RemoteBridgeService()
        {
            ServiceName = "AgentHubRemoteBridge";
            CanStop = true;
            CanShutdown = true;
            AutoLog = true;
        }

        public static int Main(string[] args)
        {
            if (args != null && args.Length > 0 && args[0] == "--compile-check")
            {
                Console.WriteLine("{\"ok\":true,\"service\":\"AgentHubRemoteBridge\"}");
                return 0;
            }
            ServiceBase.Run(new RemoteBridgeService());
            return 0;
        }

        protected override void OnStart(string[] args)
        {
            _stopping = false;
            string configPath = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "bridge-config.json");
            JavaScriptSerializer json = new JavaScriptSerializer();
            Dictionary<string, object> cfg = File.Exists(configPath)
                ? json.Deserialize<Dictionary<string, object>>(File.ReadAllText(configPath, Encoding.UTF8))
                : new Dictionary<string, object>();

            _workerId = SanitizePipeToken(cfg.ContainsKey("worker_id") ? Convert.ToString(cfg["worker_id"]) : Environment.MachineName);
            _allowedSid = cfg.ContainsKey("allowed_sid") ? Convert.ToString(cfg["allowed_sid"]) : "";

            string apiBaseUrl = cfg.ContainsKey("api_base_url") ? (Convert.ToString(cfg["api_base_url"]) ?? "").Trim() : "";
            ConfigureAllowedOrigin(apiBaseUrl);

            EnablePrivilege("SeTcbPrivilege");
            EnablePrivilege("SeAssignPrimaryTokenPrivilege");
            EnablePrivilege("SeIncreaseQuotaPrivilege");

            _listenerThread = new Thread(ListenLoop) { IsBackground = true, Name = "agenthub-remote-bridge-pipe" };
            _listenerThread.Start();
        }

        private void ConfigureAllowedOrigin(string apiBaseUrl)
        {
            _allowedWsScheme = "";
            _allowedWsHost = "";
            _allowedWsPort = -1;
            if (string.IsNullOrWhiteSpace(apiBaseUrl)) return;
            Uri apiUri;
            if (!Uri.TryCreate(apiBaseUrl, UriKind.Absolute, out apiUri)) return;
            string scheme = apiUri.Scheme.ToLowerInvariant();
            if (scheme == "https" || scheme == "wss")
            {
                _allowedWsScheme = "wss";
                _allowedWsPort = apiUri.IsDefaultPort ? 443 : apiUri.Port;
            }
            else if (scheme == "http" || scheme == "ws")
            {
                _allowedWsScheme = "ws";
                _allowedWsPort = apiUri.IsDefaultPort ? 80 : apiUri.Port;
            }
            _allowedWsHost = apiUri.Host.ToLowerInvariant();
        }

        private bool IsAllowedRelayWsUrl(string rawWsUrl)
        {
            if (string.IsNullOrWhiteSpace(rawWsUrl) || string.IsNullOrEmpty(_allowedWsHost)) return false;
            Uri wsUri;
            if (!Uri.TryCreate(rawWsUrl, UriKind.Absolute, out wsUri)) return false;
            string scheme = wsUri.Scheme.ToLowerInvariant();
            int port = wsUri.IsDefaultPort ? (scheme == "wss" ? 443 : 80) : wsUri.Port;
            if (scheme != _allowedWsScheme) return false;
            if (!string.Equals(wsUri.Host, _allowedWsHost, StringComparison.OrdinalIgnoreCase)) return false;
            if (port != _allowedWsPort) return false;
            if (!wsUri.AbsolutePath.StartsWith("/api/remote-assist/ws/", StringComparison.Ordinal)) return false;
            return true;
        }

        protected override void OnStop()
        {
            _stopping = true;
            StopAllAgents();
        }

        protected override void OnShutdown()
        {
            _stopping = true;
            StopAllAgents();
        }

        private static string SanitizePipeToken(string raw)
        {
            StringBuilder sb = new StringBuilder();
            foreach (char ch in (raw ?? "default"))
            {
                if (char.IsLetterOrDigit(ch) || ch == '-' || ch == '_') sb.Append(ch);
            }
            return sb.Length > 0 ? sb.ToString() : "default";
        }

        private PipeSecurity BuildPipeSecurity()
        {
            PipeSecurity ps = new PipeSecurity();
            ps.AddAccessRule(new PipeAccessRule(
                new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null),
                PipeAccessRights.FullControl,
                AccessControlType.Allow));
            ps.AddAccessRule(new PipeAccessRule(
                new SecurityIdentifier(WellKnownSidType.BuiltinAdministratorsSid, null),
                PipeAccessRights.ReadWrite,
                AccessControlType.Allow));
            if (!string.IsNullOrWhiteSpace(_allowedSid))
            {
                ps.AddAccessRule(new PipeAccessRule(
                    new SecurityIdentifier(_allowedSid),
                    PipeAccessRights.ReadWrite,
                    AccessControlType.Allow));
            }
            ps.AddAccessRule(new PipeAccessRule(
                new SecurityIdentifier(WellKnownSidType.NetworkSid, null),
                PipeAccessRights.FullControl,
                AccessControlType.Deny));
            return ps;
        }

        private void ListenLoop()
        {
            string pipeName = "AgentHubRemoteBridge_" + _workerId;
            JavaScriptSerializer json = new JavaScriptSerializer();
            PipeSecurity security = BuildPipeSecurity();

            while (!_stopping)
            {
                try
                {
                    using (NamedPipeServerStream server = new NamedPipeServerStream(
                        pipeName,
                        PipeDirection.InOut,
                        4,
                        PipeTransmissionMode.Byte,
                        PipeOptions.Asynchronous,
                        8192,
                        8192,
                        security))
                    {
                        IAsyncResult ar = server.BeginWaitForConnection(null, null);
                        while (!_stopping && !ar.AsyncWaitHandle.WaitOne(500)) { }
                        if (_stopping) break;
                        server.EndWaitForConnection(ar);

                        using (StreamReader reader = new StreamReader(server, Encoding.UTF8, false, 8192, true))
                        using (StreamWriter writer = new StreamWriter(server, new UTF8Encoding(false), 8192, true) { AutoFlush = true })
                        {
                            string line = reader.ReadLine();
                            if (!string.IsNullOrWhiteSpace(line) && line.Length <= 16384)
                            {
                                Dictionary<string, object> req = json.Deserialize<Dictionary<string, object>>(line);
                                Dictionary<string, object> resp = HandleCommand(req);
                                writer.WriteLine(json.Serialize(resp));
                            }
                        }
                    }
                }
                catch
                {
                    Thread.Sleep(250);
                }
            }
        }

        private Dictionary<string, object> HandleCommand(Dictionary<string, object> req)
        {
            string cmd = req != null && req.ContainsKey("cmd") ? Convert.ToString(req["cmd"]) : "";
            if (cmd == "ping")
            {
                return new Dictionary<string, object>
                {
                    { "ok", true },
                    { "console_session_id", WTSGetActiveConsoleSessionId() }
                };
            }
            if (cmd == "start_agent")
            {
                string sessionId = req.ContainsKey("assist_session_id") ? (Convert.ToString(req["assist_session_id"]) ?? "").Trim() : "";
                if (string.IsNullOrEmpty(sessionId))
                {
                    return new Dictionary<string, object> { { "ok", false }, { "error", "Missing assist_session_id" } };
                }

                // Always execute the root-protected binary compiled alongside this service in ProgramData.
                string exePath = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "AgentHubDesktopAgent.exe");
                if (!File.Exists(exePath))
                {
                    return new Dictionary<string, object> { { "ok", false }, { "error", "Protected AgentHubDesktopAgent.exe is missing" } };
                }

                string wsUrl = req.ContainsKey("ws_url") ? (Convert.ToString(req["ws_url"]) ?? "").Trim() : "";
                if (!IsAllowedRelayWsUrl(wsUrl))
                {
                    return new Dictionary<string, object> { { "ok", false }, { "error", "ws_url does not match configured AgentHub origin" } };
                }

                string mode = req.ContainsKey("mode") ? (Convert.ToString(req["mode"]) ?? "view").Trim().ToLowerInvariant() : "view";
                if (mode != "view" && mode != "control" && mode != "unattended")
                {
                    return new Dictionary<string, object> { { "ok", false }, { "error", "Invalid remote assist mode" } };
                }
                string actor = req.ContainsKey("actor") ? (Convert.ToString(req["actor"]) ?? "") : "";
                bool showBanner = mode != "unattended" || (req.ContainsKey("show_banner") && Convert.ToBoolean(req["show_banner"]));

                StopAgentById(sessionId);
                int pid = SpawnSystemAgentInConsoleSession(exePath, wsUrl, mode, actor, showBanner);
                lock (_agentsLock)
                {
                    try
                    {
                        _activeAgents[sessionId] = new TrackedAgent { Proc = Process.GetProcessById(pid), Exited = false, ExitCode = 0 };
                    }
                    catch { }
                }
                return new Dictionary<string, object> { { "ok", true }, { "pid", pid }, { "elevated_system", true } };
            }
            if (cmd == "query_agent")
            {
                string sessionId = req.ContainsKey("assist_session_id") ? (Convert.ToString(req["assist_session_id"]) ?? "").Trim() : "";
                lock (_agentsLock)
                {
                    TrackedAgent entry;
                    if (!_activeAgents.TryGetValue(sessionId, out entry) || entry == null)
                    {
                        return new Dictionary<string, object> { { "ok", true }, { "running", false }, { "exit_code", 0 } };
                    }
                    if (!entry.Exited)
                    {
                        try
                        {
                            if (entry.Proc == null || entry.Proc.HasExited)
                            {
                                entry.ExitCode = entry.Proc != null ? entry.Proc.ExitCode : 0;
                                entry.Exited = true;
                                if (entry.Proc != null) entry.Proc.Dispose();
                                entry.Proc = null;
                            }
                        }
                        catch
                        {
                            entry.Exited = true;
                        }
                    }
                    bool running = !entry.Exited;
                    int code = entry.ExitCode;
                    if (!running)
                    {
                        _activeAgents.Remove(sessionId);
                    }
                    return new Dictionary<string, object> { { "ok", true }, { "running", running }, { "exit_code", code } };
                }
            }
            if (cmd == "stop_agent")
            {
                string sessionId = req.ContainsKey("assist_session_id") ? (Convert.ToString(req["assist_session_id"]) ?? "").Trim() : "";
                StopAgentById(sessionId);
                return new Dictionary<string, object> { { "ok", true } };
            }
            return new Dictionary<string, object> { { "ok", false }, { "error", "Unknown command" } };
        }

        private void StopAgentById(string sessionId)
        {
            TrackedAgent entry = null;
            lock (_agentsLock)
            {
                if (_activeAgents.TryGetValue(sessionId, out entry))
                {
                    _activeAgents.Remove(sessionId);
                }
            }
            if (entry != null && entry.Proc != null)
            {
                try { if (!entry.Proc.HasExited) entry.Proc.Kill(); } catch { }
                try { entry.Proc.Dispose(); } catch { }
            }
        }

        private void StopAllAgents()
        {
            List<string> ids;
            lock (_agentsLock) { ids = new List<string>(_activeAgents.Keys); }
            foreach (string id in ids) StopAgentById(id);
        }

        private static int SpawnSystemAgentInConsoleSession(string exePath, string wsUrl, string mode, string actor, bool showBanner)
        {
            uint sessionId = WTSGetActiveConsoleSessionId();
            if (sessionId == 0xFFFFFFFF)
            {
                throw new InvalidOperationException("No active physical/RDP console session available");
            }

            IntPtr hProcessToken = IntPtr.Zero;
            IntPtr hPrimaryToken = IntPtr.Zero;
            IntPtr envBlock = IntPtr.Zero;
            PROCESS_INFORMATION pi = new PROCESS_INFORMATION();
            try
            {
                if (!OpenProcessToken(Process.GetCurrentProcess().Handle, TOKEN_ALL_ACCESS, out hProcessToken))
                {
                    throw new Win32Exception(Marshal.GetLastWin32Error(), "OpenProcessToken failed");
                }
                SECURITY_ATTRIBUTES sa = new SECURITY_ATTRIBUTES { nLength = Marshal.SizeOf(typeof(SECURITY_ATTRIBUTES)) };
                if (!DuplicateTokenEx(hProcessToken, TOKEN_ALL_ACCESS, ref sa, 2, 1, out hPrimaryToken))
                {
                    throw new Win32Exception(Marshal.GetLastWin32Error(), "DuplicateTokenEx failed");
                }
                if (!SetTokenInformation(hPrimaryToken, TokenSessionId, ref sessionId, sizeof(uint)))
                {
                    throw new Win32Exception(Marshal.GetLastWin32Error(), "SetTokenInformation(TokenSessionId) failed");
                }

                StringBuilder envBuilder = new StringBuilder();
                AppendEnv(envBuilder, "SystemRoot", Environment.GetEnvironmentVariable("SystemRoot") ?? @"C:\Windows");
                AppendEnv(envBuilder, "TEMP", Path.GetTempPath());
                AppendEnv(envBuilder, "TMP", Path.GetTempPath());
                AppendEnv(envBuilder, "AGENTHUB_ASSIST_WS_URL", wsUrl);
                AppendEnv(envBuilder, "AGENTHUB_ASSIST_MODE", mode);
                AppendEnv(envBuilder, "AGENTHUB_ASSIST_ACTOR", actor);
                AppendEnv(envBuilder, "AGENTHUB_ASSIST_SHOW_BANNER", showBanner ? "1" : "0");
                envBuilder.Append('\0');

                byte[] unicodeBytes = Encoding.Unicode.GetBytes(envBuilder.ToString());
                envBlock = Marshal.AllocHGlobal(unicodeBytes.Length);
                Marshal.Copy(unicodeBytes, 0, envBlock, unicodeBytes.Length);

                STARTUPINFO si = new STARTUPINFO();
                si.cb = Marshal.SizeOf(typeof(STARTUPINFO));
                si.lpDesktop = @"winsta0\default";

                uint flags = CREATE_UNICODE_ENVIRONMENT | CREATE_NO_WINDOW;
                string cmdLine = "\"" + exePath + "\"";
                if (!CreateProcessAsUserW(hPrimaryToken, exePath, cmdLine, ref sa, ref sa, false, flags, envBlock, Path.GetDirectoryName(exePath), ref si, out pi))
                {
                    throw new Win32Exception(Marshal.GetLastWin32Error(), "CreateProcessAsUserW failed");
                }
                return pi.dwProcessId;
            }
            finally
            {
                if (pi.hProcess != IntPtr.Zero) CloseHandle(pi.hProcess);
                if (pi.hThread != IntPtr.Zero) CloseHandle(pi.hThread);
                if (envBlock != IntPtr.Zero) Marshal.FreeHGlobal(envBlock);
                if (hPrimaryToken != IntPtr.Zero) CloseHandle(hPrimaryToken);
                if (hProcessToken != IntPtr.Zero) CloseHandle(hProcessToken);
            }
        }

        private static void AppendEnv(StringBuilder sb, string key, string val)
        {
            if (string.IsNullOrEmpty(key) || val == null) return;
            sb.Append(key).Append('=').Append(val.Replace("\0", "")).Append('\0');
        }

        private static void EnablePrivilege(string privName)
        {
            IntPtr hTok;
            if (!OpenProcessToken(Process.GetCurrentProcess().Handle, TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY, out hTok)) return;
            try
            {
                LUID luid;
                if (!LookupPrivilegeValue(null, privName, out luid)) return;
                TOKEN_PRIVILEGES tp = new TOKEN_PRIVILEGES { PrivilegeCount = 1, Luid = luid, Attributes = SE_PRIVILEGE_ENABLED };
                AdjustTokenPrivileges(hTok, false, ref tp, 0, IntPtr.Zero, IntPtr.Zero);
            }
            finally { CloseHandle(hTok); }
        }

        private const uint TOKEN_ADJUST_PRIVILEGES = 0x0020;
        private const uint TOKEN_QUERY = 0x0008;
        private const uint TOKEN_ALL_ACCESS = 0xF01FF;
        private const uint SE_PRIVILEGE_ENABLED = 0x00000002;
        private const int TokenSessionId = 12;
        private const uint CREATE_UNICODE_ENVIRONMENT = 0x00000400;
        private const uint CREATE_NO_WINDOW = 0x08000000;

        [StructLayout(LayoutKind.Sequential)] private struct LUID { public uint LowPart; public int HighPart; }
        [StructLayout(LayoutKind.Sequential)] private struct TOKEN_PRIVILEGES { public uint PrivilegeCount; public LUID Luid; public uint Attributes; }
        [StructLayout(LayoutKind.Sequential)] private struct SECURITY_ATTRIBUTES { public int nLength; public IntPtr lpSecurityDescriptor; public bool bInheritHandle; }
        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        private struct STARTUPINFO
        {
            public int cb; public string lpReserved; public string lpDesktop; public string lpTitle;
            public int dwX; public int dwY; public int dwXSize; public int dwYSize;
            public int dwXCountChars; public int dwYCountChars; public int dwFillAttribute;
            public int dwFlags; public short wShowWindow; public short cbReserved2;
            public IntPtr lpReserved2; public IntPtr hStdInput; public IntPtr hStdOutput; public IntPtr hStdError;
        }
        [StructLayout(LayoutKind.Sequential)]
        private struct PROCESS_INFORMATION { public IntPtr hProcess; public IntPtr hThread; public int dwProcessId; public int dwThreadId; }

        [DllImport("kernel32.dll")] private static extern uint WTSGetActiveConsoleSessionId();
        [DllImport("advapi32.dll", SetLastError = true)] private static extern bool OpenProcessToken(IntPtr ProcessHandle, uint DesiredAccess, out IntPtr TokenHandle);
        [DllImport("advapi32.dll", SetLastError = true)] private static extern bool DuplicateTokenEx(IntPtr hExistingToken, uint dwDesiredAccess, ref SECURITY_ATTRIBUTES lpTokenAttributes, int ImpersonationLevel, int TokenType, out IntPtr phNewToken);
        [DllImport("advapi32.dll", SetLastError = true)] private static extern bool SetTokenInformation(IntPtr TokenHandle, int TokenInformationClass, ref uint TokenInformation, int TokenInformationLength);
        [DllImport("advapi32.dll", SetLastError = true, CharSet = CharSet.Unicode)] private static extern bool LookupPrivilegeValue(string lpSystemName, string lpName, out LUID lpLuid);
        [DllImport("advapi32.dll", SetLastError = true)] private static extern bool AdjustTokenPrivileges(IntPtr TokenHandle, bool DisableAllPrivileges, ref TOKEN_PRIVILEGES NewState, int BufferLength, IntPtr PreviousState, IntPtr ReturnLength);
        [DllImport("advapi32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        private static extern bool CreateProcessAsUserW(IntPtr hToken, string lpApplicationName, string lpCommandLine, ref SECURITY_ATTRIBUTES lpProcessAttributes, ref SECURITY_ATTRIBUTES lpThreadAttributes, bool bInheritHandles, uint dwCreationFlags, IntPtr lpEnvironment, string lpCurrentDirectory, ref STARTUPINFO lpStartupInfo, out PROCESS_INFORMATION lpProcessInformation);
        [DllImport("kernel32.dll")] private static extern bool CloseHandle(IntPtr hObject);
    }
}
