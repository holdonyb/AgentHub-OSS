pub mod config;
pub mod invoke_system;
pub mod selftest;
pub mod state;
pub mod updater;

use std::collections::BTreeMap;
use std::fs;
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use tauri::ipc::CapabilityBuilder;
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem, Submenu};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::webview::{Color, NewWindowResponse, PageLoadEvent, WebviewWindowBuilder};
use tauri::{AppHandle, Manager, WebviewUrl, WebviewWindow, WindowEvent, Wry};
use url::Url;

use crate::config::{
    build_console_url, build_designated_setup_url, build_setup_remote_pattern,
    clear_stored_server_url, commit_staged_server_url, evaluate_webview_permission,
    is_trusted_console_navigation, is_trusted_setup_navigation, normalize_server_url,
    read_stored_server_url, resolve_startup_console_target, stage_temp_server_url,
    try_acquire_restart_once_lock, ConsoleView, RestartOnceLockRecord,
};
use crate::invoke_system::build_invoke_system_script;
use crate::state::{
    current_build_mode, AuditLedger, CloseTestMode, DesiredVisibleRole, DesktopState,
    DestroyedTracker, EpochWindowState, HostHandlerObservation, RetirementStageEvent, WindowRole,
};
use crate::updater::probe_agenthub_server;

#[derive(Default)]
pub struct SelftestEventBus {
    pub waiters: Mutex<BTreeMap<String, tokio::sync::oneshot::Sender<serde_json::Value>>>,
}

impl SelftestEventBus {
    pub fn register_waiter(
        &self,
        event_id: &str,
    ) -> tokio::sync::oneshot::Receiver<serde_json::Value> {
        let (tx, rx) = tokio::sync::oneshot::channel();
        self.waiters
            .lock()
            .unwrap()
            .insert(event_id.to_string(), tx);
        rx
    }

    pub fn deliver(&self, event_id: &str, payload: serde_json::Value) {
        if let Some(tx) = self.waiters.lock().unwrap().remove(event_id) {
            let _ = tx.send(payload);
        }
    }
}

pub struct SingleInstanceGuard {
    pub lock_json_path: PathBuf,
    pub stop_flag: Arc<AtomicBool>,
    pub port: u16,
}

impl SingleInstanceGuard {
    pub fn release(&self) {
        self.stop_flag.store(true, Ordering::SeqCst);
        let _ = fs::remove_file(&self.lock_json_path);
        let _ = TcpStream::connect(("127.0.0.1", self.port));
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DesktopConfigPayload {
    pub console_url: Option<String>,
    pub platform: String,
    pub config_source: String,
    pub config_locked: bool,
    pub requires_setup: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SaveServerUrlResult {
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TransportPingResult {
    pub ok: bool,
    pub role: String,
    pub epoch: u64,
    pub window_label: String,
    pub url: String,
}

pub fn now_epoch_ms() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis()
}

fn current_node_style_platform() -> &'static str {
    if cfg!(target_os = "windows") {
        "win32"
    } else if cfg!(target_os = "macos") {
        "darwin"
    } else {
        "linux"
    }
}

fn generate_tray_rgba_32x32() -> Vec<u8> {
    let mut rgba = vec![0u8; 32 * 32 * 4];
    for y in 0..32usize {
        for x in 0..32usize {
            let dx = (x as i32 - 16).abs();
            let dy = (y as i32 - 16).abs();
            let in_badge = dx <= 12 && dy <= 12 && (dx + dy) <= 20;
            let in_cross = (dx <= 2 && dy <= 9) || (dy <= 2 && dx <= 9);
            let idx = (y * 32 + x) * 4;
            if in_cross {
                rgba[idx] = 255;
                rgba[idx + 1] = 255;
                rgba[idx + 2] = 255;
                rgba[idx + 3] = 255;
            } else if in_badge {
                rgba[idx] = 59;
                rgba[idx + 1] = 130;
                rgba[idx + 2] = 246;
                rgba[idx + 3] = 255;
            }
        }
    }
    rgba
}

pub fn setup_page_html() -> &'static str {
    r#"<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>AgentHub Server</title>
  <style>
    :root {
      color-scheme: light dark;
      --bg: #f5f7fa;
      --surface: #ffffff;
      --ink: #111827;
      --muted: #526071;
      --border: rgba(15, 23, 42, 0.12);
      --input-bg: #f8fafc;
      --accent: #2563eb;
      --accent-hover: #1d4ed8;
      --focus: rgba(37, 99, 235, 0.22);
      --danger: #b91c1c;
      --shadow: 0 12px 32px rgba(15, 23, 42, 0.08), 0 1px 2px rgba(15, 23, 42, 0.05);
    }
    @media (prefers-color-scheme: dark) {
      :root {
        --bg: #10151d;
        --surface: #171f2b;
        --ink: #ecf2fa;
        --muted: #93a3b8;
        --border: rgba(148, 163, 184, 0.16);
        --input-bg: #0f151e;
        --accent: #3b82f6;
        --accent-hover: #2563eb;
        --focus: rgba(96, 165, 250, 0.24);
        --danger: #fca5a5;
        --shadow: inset 0 1px 0 rgba(255, 255, 255, 0.05), 0 18px 40px rgba(0, 0, 0, 0.4);
      }
    }
    * { box-sizing: border-box; }
    body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: var(--bg); color: var(--ink); font-family: "Inter", "PingFang SC", "Microsoft YaHei UI", system-ui, -apple-system, sans-serif; -webkit-font-smoothing: antialiased; }
    main { width: min(420px, calc(100vw - 40px)); background: var(--surface); border: 1px solid var(--border); border-radius: 14px; padding: 28px; box-shadow: var(--shadow); }
    h1 { margin: 0 0 8px; font-size: 22px; font-weight: 650; letter-spacing: -0.02em; }
    p { margin: 0 0 22px; color: var(--muted); font-size: 14px; line-height: 1.55; }
    label { display: block; margin-bottom: 8px; color: var(--muted); font-size: 13px; font-weight: 500; }
    input { width: 100%; padding: 11px 13px; border-radius: 10px; border: 1px solid var(--border); background: var(--input-bg); color: var(--ink); font-size: 14px; outline: none; transition: border-color 140ms ease, box-shadow 140ms ease; }
    input:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--focus); }
    button { margin-top: 14px; width: 100%; border: 0; border-radius: 10px; padding: 11px 14px; background: var(--accent); color: #ffffff; font-size: 14px; font-weight: 650; cursor: pointer; }
    button:hover:not(:disabled) { background: var(--accent-hover); }
    button:disabled { opacity: 0.65; cursor: wait; }
    .error { min-height: 20px; margin-top: 10px; color: var(--danger); font-size: 13px; line-height: 1.45; }
  </style>
</head>
<body>
  <main>
    <h1>AgentHub</h1>
    <p>连接到你的自托管 AgentHub 服务器。</p>
    <form id="form">
      <label for="server">服务器地址</label>
      <input id="server" type="url" placeholder="https://agenthub.example.com" autocomplete="url" autofocus />
      <button id="submit" type="submit">继续</button>
      <div id="error" class="error"></div>
    </form>
  </main>
  <script>
    const form = document.getElementById('form');
    const input = document.getElementById('server');
    const error = document.getElementById('error');
    const submit = document.getElementById('submit');
    if (window.agentHubDesktop && typeof window.agentHubDesktop.getConfig === 'function') {
      window.agentHubDesktop.getConfig().then(function (cfg) {
        if (cfg && cfg.consoleUrl && !input.value) {
          input.value = cfg.consoleUrl;
        }
      }).catch(function () {});
    }
    form.addEventListener('submit', async function (event) {
      event.preventDefault();
      error.textContent = '';
      submit.disabled = true;
      submit.textContent = '正在连接...';
      try {
        const result = await window.agentHubDesktop.saveServerUrl(input.value);
        if (!result.ok) error.textContent = result.error || '服务器地址不可用';
      } catch (err) {
        error.textContent = '服务器地址不可用';
      } finally {
        submit.disabled = false;
        submit.textContent = '继续';
      }
    });
  </script>
</body>
</html>"#
}

pub fn iframe_probe_html() -> &'static str {
    r#"<!doctype html>
<html>
<head><meta charset="utf-8" /><title>Probe</title></head>
<body>
<script>
window.addEventListener('message', async function (ev) {
  const data = ev && ev.data;
  if (!data || !data.agenthubRunIframeProbe) return;
  const reqId = data.reqId;
  const transport = data.transport;
  const cmd = data.command;
  const timeoutMs = data.timeoutMs || 450;

  if (transport === 'postMessage') {
    if (!window.ipc || typeof window.ipc.postMessage !== 'function') {
      window.parent.postMessage({
        agenthubIframeProbeId: reqId,
        result: {
          reqId: reqId,
          transport: 'postMessage',
          observedReceiverDelivered: false,
          decisionLayer: 'bridge-absent',
          outcome: 'rejected',
          errorString: 'AGENTHUB_BRIDGE_ABSENT: iframe window.ipc missing'
        }
      }, '*');
      return;
    }
    try {
      const envelope = JSON.stringify({
        cmd: cmd,
        callback: 99991,
        error: 99992,
        options: { headers: { 'x-agenthub-req-id': reqId }, customProtocolIpcBlocked: true },
        payload: { reqId: reqId },
        __TAURI_INVOKE_KEY__: data.invokeKey || 'uninitialized-iframe-key'
      });
      window.ipc.postMessage(envelope);
      await new Promise(function (r) { setTimeout(r, timeoutMs); });
      window.parent.postMessage({
        agenthubIframeProbeId: reqId,
        result: {
          reqId: reqId,
          transport: 'postMessage',
          observedReceiverDelivered: false,
          decisionLayer: 'frame-event-unsubscribed',
          outcome: 'rejected',
          errorString: 'AGENTHUB_FRAME_EVENT_UNSUBSCRIBED: child frame WebMessage not subscribed'
        }
      }, '*');
    } catch (err) {
      window.parent.postMessage({
        agenthubIframeProbeId: reqId,
        result: {
          reqId: reqId,
          transport: 'postMessage',
          observedReceiverDelivered: false,
          decisionLayer: 'bridge-absent',
          outcome: 'rejected',
          errorString: String(err)
        }
      }, '*');
    }
    return;
  }

  // custom-protocol inside child iframe
  if (!data.invokeKey) {
    window.parent.postMessage({
      agenthubIframeProbeId: reqId,
      result: {
        reqId: reqId,
        transport: 'custom-protocol',
        observedReceiverDelivered: false,
        decisionLayer: 'bridge-absent',
        outcome: 'rejected',
        errorString: 'AGENTHUB_BRIDGE_ABSENT: iframe invoke key absent'
      }
    }, '*');
    return;
  }

  try {
    const controller = new AbortController();
    const timer = setTimeout(function () { controller.abort(); }, timeoutMs);
    const response = await fetch(data.ipcUrl, {
      method: 'POST',
      body: JSON.stringify({ reqId: reqId }),
      headers: {
        'Content-Type': 'application/json',
        'Tauri-Callback': '88881',
        'Tauri-Error': '88882',
        'Tauri-Invoke-Key': data.invokeKey,
        'x-agenthub-req-id': reqId
      },
      signal: controller.signal
    });
    clearTimeout(timer);
    const tauriResp = response.headers.get('Tauri-Response');
    const bodyText = await response.text();
    let parsedErr = bodyText;
    try { parsedErr = JSON.parse(bodyText); } catch (_e) {}
    window.parent.postMessage({
      agenthubIframeProbeId: reqId,
      result: {
        reqId: reqId,
        transport: 'custom-protocol',
        observedReceiverDelivered: tauriResp !== null,
        decisionLayer: tauriResp === 'error' ? 'framework-acl' : 'bridge-absent',
        outcome: tauriResp === 'ok' ? 'ok' : 'rejected',
        errorString: typeof parsedErr === 'string' ? parsedErr : JSON.stringify(parsedErr),
        originSent: window.location.origin
      }
    }, '*');
  } catch (err) {
    window.parent.postMessage({
      agenthubIframeProbeId: reqId,
      result: {
        reqId: reqId,
        transport: 'custom-protocol',
        observedReceiverDelivered: false,
        decisionLayer: 'bridge-absent',
        outcome: 'rejected',
        errorString: String(err && err.message ? err.message : err)
      }
    }, '*');
  }
});
</script>
</body>
</html>"#
}

fn start_loopback_setup_server(
    selftest_bus: Arc<SelftestEventBus>,
    selftest_enabled: bool,
) -> Result<u16, String> {
    let listener = TcpListener::bind(("127.0.0.1", 0))
        .map_err(|e| format!("Failed to bind loopback Setup server: {e}"))?;
    let port = listener
        .local_addr()
        .map_err(|e| format!("Failed to read loopback Setup port: {e}"))?
        .port();

    std::thread::spawn(move || {
        for stream in listener.incoming().flatten() {
            let bus = selftest_bus.clone();
            std::thread::spawn(move || {
                handle_loopback_http_connection(stream, bus, selftest_enabled);
            });
        }
    });

    Ok(port)
}

fn handle_loopback_http_connection(
    mut stream: TcpStream,
    selftest_bus: Arc<SelftestEventBus>,
    selftest_enabled: bool,
) {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
    let mut buf = Vec::with_capacity(8192);
    let mut temp = [0u8; 4096];
    let mut header_end = None;
    let mut content_length: usize = 0;

    loop {
        match stream.read(&mut temp) {
            Ok(0) => break,
            Ok(n) => {
                buf.extend_from_slice(&temp[..n]);
                if header_end.is_none() {
                    if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
                        let end = pos + 4;
                        header_end = Some(end);
                        let header_str = String::from_utf8_lossy(&buf[..end]);
                        for line in header_str.lines() {
                            if let Some((k, v)) = line.split_once(':') {
                                if k.trim().eq_ignore_ascii_case("content-length") {
                                    content_length = v.trim().parse::<usize>().unwrap_or(0);
                                }
                            }
                        }
                    }
                }
                if let Some(end) = header_end {
                    if buf.len() >= end + content_length {
                        break;
                    }
                }
                if buf.len() > 512 * 1024 {
                    break;
                }
            }
            Err(_) => break,
        }
    }

    let Some(end) = header_end else {
        return;
    };
    let head = String::from_utf8_lossy(&buf[..end]);
    let first_line = head.lines().next().unwrap_or("");
    let mut parts = first_line.split_whitespace();
    let method = parts.next().unwrap_or("GET");
    let raw_target = parts.next().unwrap_or("/");
    let path_only = raw_target.split('?').next().unwrap_or("/");

    if method == "OPTIONS" {
        let resp = "HTTP/1.1 204 No Content\r\nAccess-Control-Allow-Origin: *\r\nAccess-Control-Allow-Private-Network: true\r\nAccess-Control-Allow-Methods: GET, POST, OPTIONS\r\nAccess-Control-Allow-Headers: *\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
        let _ = stream.write_all(resp.as_bytes());
        return;
    }

    if selftest_enabled && method == "GET" && path_only == "/__selftest_event_get" {
        if let Ok(parsed_url) = Url::parse(&format!("http://127.0.0.1{raw_target}")) {
            for (k, v) in parsed_url.query_pairs() {
                if k == "d" {
                    if let Ok(json) = serde_json::from_str::<serde_json::Value>(&v) {
                        if let Some(ev_id) = json.get("eventId").and_then(|val| val.as_str()) {
                            let payload = json
                                .get("payload")
                                .cloned()
                                .unwrap_or(serde_json::Value::Null);
                            selftest_bus.deliver(ev_id, payload);
                        }
                    }
                }
            }
        }
        // 1x1 transparent GIF so `new Image().src = ...` resolves cleanly on all WebViews including opaque `about:blank`
        let gif: &[u8] = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;";
        let header = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: image/gif\r\nAccess-Control-Allow-Origin: *\r\nCache-Control: no-store\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            gif.len()
        );
        let _ = stream.write_all(header.as_bytes());
        let _ = stream.write_all(gif);
        return;
    }

    if selftest_enabled && method == "POST" && path_only == "/__selftest_event" {
        let body_bytes = &buf[end..buf.len().min(end + content_length)];
        if let Ok(json) = serde_json::from_slice::<serde_json::Value>(body_bytes) {
            if let Some(ev_id) = json.get("eventId").and_then(|v| v.as_str()) {
                let payload = json
                    .get("payload")
                    .cloned()
                    .unwrap_or(serde_json::Value::Null);
                selftest_bus.deliver(ev_id, payload);
            }
        }
        let body = r#"{"ok":true}"#;
        let resp = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nAccess-Control-Allow-Origin: *\r\nAccess-Control-Allow-Private-Network: true\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
            body.len(),
            body
        );
        let _ = stream.write_all(resp.as_bytes());
        return;
    }

    let (status, content_type, body) = match path_only {
        "/__agenthub_setup" => ("200 OK", "text/html; charset=utf-8", setup_page_html()),
        "/__iframe_probe" => ("200 OK", "text/html; charset=utf-8", iframe_probe_html()),
        "/__other" => (
            "200 OK",
            "text/html; charset=utf-8",
            "<!doctype html><html><body>Other</body></html>",
        ),
        _ => ("404 Not Found", "text/plain; charset=utf-8", "not found"),
    };

    let resp = format!(
        "HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nCache-Control: no-store\r\nAccess-Control-Allow-Origin: *\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
        body.len(),
        body
    );
    let _ = stream.write_all(resp.as_bytes());
}

#[derive(Serialize, Deserialize)]
struct SingleInstanceLockInfo {
    port: u16,
    pid: u32,
}

fn acquire_or_forward_single_instance(
    user_data_dir: &Path,
    argv: &[String],
    restarting_hint: bool,
) -> Result<Option<(SingleInstanceGuard, TcpListener)>, String> {
    fs::create_dir_all(user_data_dir).map_err(|e| e.to_string())?;
    let lock_json_path = user_data_dir.join("agenthub-single-instance.json");
    let attempts = if restarting_hint { 25 } else { 1 };

    for attempt in 0..attempts {
        if let Ok(raw) = fs::read_to_string(&lock_json_path) {
            if let Ok(info) = serde_json::from_str::<SingleInstanceLockInfo>(&raw) {
                if info.pid != std::process::id() {
                    if let Ok(mut conn) = TcpStream::connect_timeout(
                        &std::net::SocketAddr::from(([127, 0, 0, 1], info.port)),
                        Duration::from_millis(250),
                    ) {
                        let _ = conn.set_read_timeout(Some(Duration::from_millis(500)));
                        let _ = conn.set_write_timeout(Some(Duration::from_millis(500)));
                        let msg = serde_json::json!({
                            "action": "focus",
                            "argv": argv,
                        });
                        if conn.write_all(msg.to_string().as_bytes()).is_ok() {
                            let _ = conn.shutdown(std::net::Shutdown::Write);
                            let mut ack = String::new();
                            let _ = conn.read_to_string(&mut ack);
                            if ack.contains("\"accepted\":true") {
                                if restarting_hint && attempt + 1 < attempts {
                                    std::thread::sleep(Duration::from_millis(80));
                                    continue;
                                }
                                return Ok(None);
                            }
                        }
                    }
                }
            }
        }
        break;
    }

    let listener = TcpListener::bind(("127.0.0.1", 0)).map_err(|e| e.to_string())?;
    let port = listener.local_addr().map_err(|e| e.to_string())?.port();
    let info = SingleInstanceLockInfo {
        port,
        pid: std::process::id(),
    };
    fs::write(
        &lock_json_path,
        serde_json::to_string(&info).unwrap().as_bytes(),
    )
    .map_err(|e| e.to_string())?;
    let stop_flag = Arc::new(AtomicBool::new(false));
    Ok(Some((
        SingleInstanceGuard {
            lock_json_path,
            stop_flag,
            port,
        },
        listener,
    )))
}

fn spawn_single_instance_listener(
    app: AppHandle<Wry>,
    listener: TcpListener,
    stop_flag: Arc<AtomicBool>,
) {
    std::thread::spawn(move || {
        for mut stream in listener.incoming().flatten() {
            if stop_flag.load(Ordering::SeqCst) {
                break;
            }
            let _ = stream.set_read_timeout(Some(Duration::from_millis(500)));
            let mut body = String::new();
            let _ = stream.read_to_string(&mut body);
            if body.contains("\"focus\"") {
                let state = app.state::<Arc<Mutex<DesktopState>>>();
                {
                    let mut guard = state.lock().unwrap();
                    guard.second_instance_focus_count += 1;
                }
                let _ = stream.write_all(br#"{"accepted":true}"#);
                focus_primary_window(&app);
            }
        }
    });
}

pub fn open_external_http_url(app: &AppHandle<Wry>, raw_url: &str) {
    let Ok(parsed) = Url::parse(raw_url) else {
        return;
    };
    if parsed.scheme() != "http" && parsed.scheme() != "https" {
        return;
    }
    let normalized = parsed.to_string();
    let state = app.state::<Arc<Mutex<DesktopState>>>();
    let selftest_enabled = {
        let mut guard = state.lock().unwrap();
        guard.opened_external_urls.push(normalized.clone());
        guard.selftest_enabled
    };
    if !selftest_enabled {
        let _ = open::that_detached(normalized);
    }
}

pub fn focus_primary_window(app: &AppHandle<Wry>) {
    let target = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let guard = state.lock().unwrap();
        match &guard.desired_visible_role {
            DesiredVisibleRole::Console { .. } => guard
                .active_console_epoch
                .map(|ep| format!("main-ep-{ep}"))
                .or_else(|| guard.active_setup_label.clone()),
            DesiredVisibleRole::Setup => guard.active_setup_label.clone(),
        }
    };
    if let Some(label) = target {
        if let Some(win) = app.get_webview_window(&label) {
            let _ = win.show();
            let _ = win.unminimize();
            let _ = win.set_focus();
        }
    }
}

pub fn is_physically_destroyed(app: &AppHandle<Wry>, label: &str) -> bool {
    let tracker = app.state::<Arc<DestroyedTracker>>();
    tracker.has_destroyed_event(label) && app.get_webview_window(label).is_none()
}

pub fn register_setup_capability_for_seq(
    app: &AppHandle<Wry>,
    seq: u64,
    loopback_port: u16,
) -> Result<String, String> {
    let cap_id = format!("cap-setup-ep-{seq}");
    let window_label = format!("setup-ep-{seq}");
    {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        if !guard.registered_capabilities.insert(cap_id.clone()) {
            return Err(format!("Duplicate capability identifier refused: {cap_id}"));
        }
    }
    let pattern = build_setup_remote_pattern(loopback_port);
    let capability = CapabilityBuilder::new(cap_id.clone())
        .local(false)
        .window(window_label)
        .remote(pattern)
        .permission("allow-setup-commands");
    app.add_capability(capability)
        .map_err(|e| format!("Failed to register {cap_id}: {e}"))?;
    Ok(cap_id)
}

pub fn register_console_capability_for_seq(
    app: &AppHandle<Wry>,
    seq: u64,
    origin: &str,
) -> Result<String, String> {
    let cap_id = format!("cap-console-ep-{seq}");
    let main_label = format!("main-ep-{seq}");
    let island_label = format!("island-ep-{seq}");
    {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        if !guard.registered_capabilities.insert(cap_id.clone()) {
            return Ok(cap_id);
        }
    }
    let capability = CapabilityBuilder::new(cap_id.clone())
        .local(false)
        .windows([main_label, island_label])
        .remote(origin.to_string())
        .permission("allow-console-commands");
    app.add_capability(capability)
        .map_err(|e| format!("Failed to register {cap_id}: {e}"))?;
    Ok(cap_id)
}

fn attach_window_lifecycle_listeners(
    app: &AppHandle<Wry>,
    win: &WebviewWindow<Wry>,
    label: String,
    hide_on_active_close: bool,
) {
    let app_for_event = app.clone();
    let win_for_event = win.clone();
    win.on_window_event(move |event| match event {
        WindowEvent::CloseRequested { api, .. } => {
            let (is_quitting, is_retired, close_mode) = {
                let state = app_for_event.state::<Arc<Mutex<DesktopState>>>();
                let guard = state.lock().unwrap();
                let retired = guard
                    .windows
                    .get(&label)
                    .map(|w| w.retired)
                    .unwrap_or(false);
                let mode = guard
                    .close_test_modes
                    .get(&label)
                    .copied()
                    .unwrap_or(CloseTestMode::Normal);
                (guard.is_quitting, retired, mode)
            };

            if matches!(
                close_mode,
                CloseTestMode::PreventCloseAllowDestroy
                    | CloseTestMode::DelayedAsyncDestroy { .. }
                    | CloseTestMode::PersistentDestroyFailure
            ) {
                api.prevent_close();
                return;
            }

            if hide_on_active_close && !is_quitting && !is_retired {
                api.prevent_close();
                let _ = win_for_event.hide();
            }
        }
        WindowEvent::Destroyed => {
            let tracker = app_for_event.state::<Arc<DestroyedTracker>>();
            tracker.record_destroyed(&label);
        }
        _ => {}
    });
}

fn build_setup_window_once(
    app: &AppHandle<Wry>,
    seq: u64,
    attempt: u32,
    initial_about_blank: bool,
) -> Result<WebviewWindow<Wry>, String> {
    let label = format!("setup-ep-{seq}");
    let (designated_setup_url, wv_data_dir) = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        if guard.inject_window_build_failures_remaining > 0 {
            guard.inject_window_build_failures_remaining -= 1;
            return Err(format!("Injected window creation failure for {label}"));
        }
        let url = guard.designated_setup_url.clone();
        let data_dir = if attempt <= 1 {
            guard
                .user_data_dir
                .join(format!("wv-setup-p{}", std::process::id()))
        } else {
            guard
                .user_data_dir
                .join(format!("wv-setup-p{}-a{attempt}", std::process::id()))
        };
        guard.windows.insert(
            label.clone(),
            EpochWindowState {
                label: label.clone(),
                role: WindowRole::Setup,
                epoch: seq,
                designated_url: url.clone(),
                initial_designated_seen: false,
                tainted: false,
                taint_reason: None,
                retired: false,
            },
        );
        (url, data_dir)
    };

    let initial_url: Url = if initial_about_blank {
        Url::parse("about:blank").unwrap()
    } else {
        Url::parse(&designated_setup_url).map_err(|e| e.to_string())?
    };

    let app_nav = app.clone();
    let label_nav = label.clone();
    let expected_nav = designated_setup_url.clone();

    let app_load = app.clone();
    let label_load = label.clone();
    let expected_load = designated_setup_url.clone();

    let app_new_win = app.clone();
    let app_title = app.clone();

    let win = WebviewWindowBuilder::new(app, label.clone(), WebviewUrl::External(initial_url))
        .data_directory(wv_data_dir)
        .title("AgentHub Setup")
        .inner_size(520.0, 420.0)
        .min_inner_size(420.0, 360.0)
        .resizable(true)
        .visible(false)
        .background_color(Color(245, 247, 250, 255))
        .on_document_title_changed(move |_win, title| {
            if let Some(raw_json) = title.strip_prefix("__AGENTHUB_EV__:") {
                if let Ok(json) = serde_json::from_str::<serde_json::Value>(raw_json) {
                    if let (Some(ev_id), Some(bus)) = (
                        json.get("eventId").and_then(|v| v.as_str()),
                        app_title.try_state::<Arc<SelftestEventBus>>(),
                    ) {
                        let payload = json
                            .get("payload")
                            .cloned()
                            .unwrap_or(serde_json::Value::Null);
                        bus.deliver(ev_id, payload);
                    }
                }
            }
        })
        .on_permission_request(|_webview, _kind| tauri::webview::PermissionResponse::Deny)
        .on_new_window(move |url, _features| {
            open_external_http_url(&app_new_win, url.as_str());
            NewWindowResponse::Deny
        })
        .on_navigation(move |url| {
            let url_str = url.as_str();
            let state = app_nav.state::<Arc<Mutex<DesktopState>>>();
            let mut guard = state.lock().unwrap();
            if guard.selftest_enabled && url.path() == "/__iframe_probe" {
                return true;
            }
            let allow_dev_for_test = guard.allow_deviation_navigation_labels.contains(&label_nav);
            if let Some(entry) = guard.windows.get_mut(&label_nav) {
                if entry.retired && url_str == "about:blank" {
                    return true;
                }
                if !entry.initial_designated_seen {
                    if url_str == "about:blank" || is_trusted_setup_navigation(url_str, &expected_nav) {
                        return true;
                    }
                    entry.tainted = true;
                    entry.taint_reason = Some(format!("initial_navigation_deviation:{url_str}"));
                    return allow_dev_for_test;
                }
                if is_trusted_setup_navigation(url_str, &expected_nav) {
                    return true;
                }
                // Permanent irreversible taint on any deviation once initial_designated_seen is true!
                entry.tainted = true;
                entry.taint_reason = Some(format!("post_initial_navigation_deviation:{url_str}"));
                return allow_dev_for_test;
            }
            false
        })
        .on_page_load(move |window, payload| {
            let url_str = payload.url().as_str();
            if payload.event() == PageLoadEvent::Finished {
                {
                    let state = app_load.state::<Arc<Mutex<DesktopState>>>();
                    let mut guard = state.lock().unwrap();
                    if !(guard.selftest_enabled && payload.url().path() == "/__iframe_probe") {
                        if let Some(entry) = guard.windows.get_mut(&label_load) {
                            if !entry.retired {
                                if !entry.initial_designated_seen {
                                    if is_trusted_setup_navigation(url_str, &expected_load) {
                                        entry.initial_designated_seen = true;
                                    } else if url_str != "about:blank" {
                                        entry.tainted = true;
                                        entry.taint_reason =
                                            Some(format!("page_load_deviation:{url_str}"));
                                    }
                                } else if !is_trusted_setup_navigation(url_str, &expected_load) {
                                    entry.tainted = true;
                                    entry.taint_reason = Some(format!(
                                        "post_initial_page_load_deviation:{url_str}"
                                    ));
                                }
                            }
                        }
                    }
                }
                let should_reveal = {
                    let state = app_load.state::<Arc<Mutex<DesktopState>>>();
                    let guard = state.lock().unwrap();
                    guard.committed_seq == seq
                        && matches!(guard.desired_visible_role, DesiredVisibleRole::Setup)
                        && !guard
                            .windows
                            .get(&label_load)
                            .map(|w| w.retired)
                            .unwrap_or(true)
                };
                if should_reveal {
                    let _ = window.show();
                    let _ = window.set_focus();
                }
            }
        })
        .build()
        .map_err(|e| format!("Failed to build Setup window {label}: {e}"))?;

    attach_window_lifecycle_listeners(app, &win, label.clone(), false);

    if initial_about_blank {
        // `tauri-runtime-wry` skips `with_url` when `url == "about:blank"`, leaving `pending_scripts`
        // unflushed on WKWebView (macOS) and WebKitGTK (Linux). Explicitly calling `navigate("about:blank")`
        // triggers `loadRequest`/`load_uri("about:blank")`, commits the blank document, and flushes `eval()`.
        let _ = win.navigate(Url::parse("about:blank").unwrap());
        let _ = win.show();
    }

    // Spawn lightweight host URL observer for active Setup window to detect fragment/replaceState deviations immediately
    spawn_setup_url_observer(app.clone(), label, designated_setup_url);

    Ok(win)
}

fn spawn_setup_url_observer(app: AppHandle<Wry>, label: String, designated_setup_url: String) {
    tauri::async_runtime::spawn(async move {
        loop {
            tokio::time::sleep(Duration::from_millis(15)).await;
            let still_active = {
                let state = app.state::<Arc<Mutex<DesktopState>>>();
                let guard = state.lock().unwrap();
                match guard.windows.get(&label) {
                    Some(w) => !w.retired && !w.tainted,
                    None => false,
                }
            };
            if !still_active || app.get_webview_window(&label).is_none() {
                break;
            }
            let (tx, rx) = tokio::sync::oneshot::channel();
            let app_main = app.clone();
            let label_main = label.clone();
            if app
                .run_on_main_thread(move || {
                    let res = app_main
                        .get_webview_window(&label_main)
                        .and_then(|w| w.url().ok().map(|u| u.as_str().to_string()));
                    let _ = tx.send(res);
                })
                .is_err()
            {
                break;
            }
            if let Ok(Some(live_url)) = rx.await {
                let state = app.state::<Arc<Mutex<DesktopState>>>();
                let mut guard = state.lock().unwrap();
                if let Some(entry) = guard.windows.get_mut(&label) {
                    if !entry.retired {
                        if !entry.initial_designated_seen && live_url == designated_setup_url {
                            entry.initial_designated_seen = true;
                        } else if entry.initial_designated_seen && live_url != designated_setup_url
                        {
                            entry.tainted = true;
                            entry.taint_reason =
                                Some(format!("host_url_observer_deviation:{live_url}"));
                            break;
                        }
                    }
                }
            }
        }
    });
}

fn build_console_window_once(
    app: &AppHandle<Wry>,
    seq: u64,
    attempt: u32,
    origin: &str,
    view: ConsoleView,
) -> Result<WebviewWindow<Wry>, String> {
    let (label, role, title, width, height, min_w, min_h, always_on_top, skip_taskbar) = match view
    {
        ConsoleView::Main => (
            format!("main-ep-{seq}"),
            WindowRole::ConsoleMain,
            "AgentHub",
            1320.0,
            860.0,
            1040.0,
            680.0,
            false,
            false,
        ),
        ConsoleView::Island => (
            format!("island-ep-{seq}"),
            WindowRole::ConsoleIsland,
            "AgentHub Island",
            460.0,
            740.0,
            360.0,
            520.0,
            true,
            true,
        ),
    };

    let target_url = build_console_url(origin, view)?;

    let wv_data_dir = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        if guard.inject_window_build_failures_remaining > 0 {
            guard.inject_window_build_failures_remaining -= 1;
            return Err(format!("Injected window creation failure for {label}"));
        }
        let data_dir = if attempt <= 1 {
            guard
                .user_data_dir
                .join(format!("wv-console-{seq}-p{}", std::process::id()))
        } else {
            guard
                .user_data_dir
                .join(format!("wv-console-{seq}-p{}-a{attempt}", std::process::id()))
        };
        guard.windows.insert(
            label.clone(),
            EpochWindowState {
                label: label.clone(),
                role,
                epoch: seq,
                designated_url: origin.to_string(),
                initial_designated_seen: false,
                tainted: false,
                taint_reason: None,
                retired: false,
            },
        );
        data_dir
    };

    let app_perm = app.clone();
    let label_perm = label.clone();
    let origin_perm = origin.to_string();

    let app_new_win = app.clone();
    let app_title = app.clone();

    let app_nav = app.clone();
    let label_nav = label.clone();
    let origin_nav = origin.to_string();

    let app_load = app.clone();
    let label_load = label.clone();
    let origin_load = origin.to_string();

    let builder = WebviewWindowBuilder::new(app, label.clone(), WebviewUrl::External(target_url))
        .data_directory(wv_data_dir)
        .title(title)
        .inner_size(width, height)
        .min_inner_size(min_w, min_h)
        .resizable(true)
        .visible(false)
        .always_on_top(always_on_top)
        .skip_taskbar(skip_taskbar)
        .enable_clipboard_access()
        .background_color(Color(16, 21, 29, 255))
        .on_document_title_changed(move |_win, new_title| {
            if let Some(raw_json) = new_title.strip_prefix("__AGENTHUB_EV__:") {
                if let Ok(json) = serde_json::from_str::<serde_json::Value>(raw_json) {
                    if let (Some(ev_id), Some(bus)) = (
                        json.get("eventId").and_then(|v| v.as_str()),
                        app_title.try_state::<Arc<SelftestEventBus>>(),
                    ) {
                        let payload = json
                            .get("payload")
                            .cloned()
                            .unwrap_or(serde_json::Value::Null);
                        bus.deliver(ev_id, payload);
                    }
                }
            }
        })
        .on_permission_request(move |webview, kind| {
            let current_url = webview.url().ok().map(|u| u.as_str().to_string());
            let (retired, tainted) = {
                let state = app_perm.state::<Arc<Mutex<DesktopState>>>();
                let guard = state.lock().unwrap();
                guard
                    .windows
                    .get(&label_perm)
                    .map(|w| (w.retired, w.tainted))
                    .unwrap_or((true, true))
            };
            evaluate_webview_permission(
                true,
                retired,
                tainted,
                current_url.as_deref(),
                Some(origin_perm.as_str()),
                kind,
            )
        })
        .on_new_window(move |url, _features| {
            open_external_http_url(&app_new_win, url.as_str());
            NewWindowResponse::Deny
        })
        .on_navigation(move |url| {
            let url_str = url.as_str();
            let allow_dev_for_test = {
                let state = app_nav.state::<Arc<Mutex<DesktopState>>>();
                let mut guard = state.lock().unwrap();
                if guard.selftest_enabled && url.path() == "/__iframe_probe" {
                    return true;
                }
                let allow_dev = guard.allow_deviation_navigation_labels.contains(&label_nav);
                if let Some(entry) = guard.windows.get_mut(&label_nav) {
                    if entry.retired && url_str == "about:blank" {
                        return true;
                    }
                    if is_trusted_console_navigation(url_str, &origin_nav) {
                        entry.initial_designated_seen = true;
                        return true;
                    }
                    if allow_dev {
                        entry.tainted = true;
                        entry.taint_reason = Some(format!("console_untrusted_escape:{url_str}"));
                    }
                }
                allow_dev
            };
            if !allow_dev_for_test {
                open_external_http_url(&app_nav, url_str);
            }
            allow_dev_for_test
        })
        .on_page_load(move |window, payload| {
            let url_str = payload.url().as_str();
            {
                let state = app_load.state::<Arc<Mutex<DesktopState>>>();
                let mut guard = state.lock().unwrap();
                if let Some(entry) = guard.windows.get_mut(&label_load) {
                    if !entry.retired {
                        if is_trusted_console_navigation(url_str, &origin_load) {
                            entry.initial_designated_seen = true;
                        } else if url_str != "about:blank" {
                            entry.tainted = true;
                            entry.taint_reason =
                                Some(format!("console_page_load_escape:{url_str}"));
                        }
                    }
                }
            }
            if payload.event() == PageLoadEvent::Finished {
                let should_reveal = {
                    let state = app_load.state::<Arc<Mutex<DesktopState>>>();
                    let guard = state.lock().unwrap();
                    guard.committed_seq == seq
                        && matches!(guard.desired_visible_role, DesiredVisibleRole::Console { .. })
                        && !guard
                            .windows
                            .get(&label_load)
                            .map(|w| w.retired)
                            .unwrap_or(true)
                };
                if should_reveal {
                    let _ = window.show();
                    let _ = window.set_focus();
                }
            }
        });

    let win = builder
        .build()
        .map_err(|e| format!("Failed to build Console window {label}: {e}"))?;

    attach_window_lifecycle_listeners(app, &win, label, true);
    Ok(win)
}

async fn escalate_restart_or_bounded_exit(
    app: &AppHandle<Wry>,
    reason: &str,
    transition_kind: &str,
    committed_seq: u64,
) -> ! {
    let user_data_dir = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let guard = state.lock().unwrap();
        guard.user_data_dir.clone()
    };
    let record = RestartOnceLockRecord {
        reason: reason.to_string(),
        old_pid: std::process::id(),
        created_at_ms: now_epoch_ms(),
        transition_kind: transition_kind.to_string(),
        committed_seq,
    };
    let acquired = try_acquire_restart_once_lock(&user_data_dir, &record).unwrap_or(false);
    if acquired {
        selftest::write_prerestart_checkpoint_if_needed(app, &record, "restarting-once");
        if let Some(si) = app.try_state::<Arc<SingleInstanceGuard>>() {
            si.release();
        }
        app.restart();
    } else {
        selftest::finalize_persistent_failure_report_if_needed(
            app,
            reason,
            transition_kind,
            committed_seq,
        );
        if let Some(si) = app.try_state::<Arc<SingleInstanceGuard>>() {
            si.release();
        }
        app.exit(1);
        std::process::exit(1);
    }
}

pub async fn build_setup_window_with_recovery(
    app: &AppHandle<Wry>,
    seq: u64,
    initial_about_blank: bool,
    transition_kind: &str,
) -> Result<WebviewWindow<Wry>, String> {
    register_setup_capability_for_seq(app, seq, {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let guard = state.lock().unwrap();
        guard.loopback_setup_port
    })?;

    let first_attempt = run_build_setup_on_main(app, seq, 1, initial_about_blank).await;
    match first_attempt {
        Ok(win) => Ok(win),
        Err(_first_err) => {
            // 100ms lock-free retry before restart escalation
            tokio::time::sleep(Duration::from_millis(100)).await;
            let still_winner = {
                let state = app.state::<Arc<Mutex<DesktopState>>>();
                let guard = state.lock().unwrap();
                guard.committed_seq == seq
            };
            if !still_winner {
                return Err("Superseded during window build retry".to_string());
            }
            match run_build_setup_on_main(app, seq, 2, initial_about_blank).await {
                Ok(win) => Ok(win),
                Err(second_err) => {
                    escalate_restart_or_bounded_exit(
                        app,
                        &format!("window-build-failed:{second_err}"),
                        transition_kind,
                        seq,
                    )
                    .await
                }
            }
        }
    }
}

pub async fn build_console_window_with_recovery(
    app: &AppHandle<Wry>,
    seq: u64,
    origin: &str,
    view: ConsoleView,
    transition_kind: &str,
) -> Result<WebviewWindow<Wry>, String> {
    register_console_capability_for_seq(app, seq, origin)?;
    let first_attempt = run_build_console_on_main(app, seq, 1, origin, view).await;
    match first_attempt {
        Ok(win) => Ok(win),
        Err(_first_err) => {
            tokio::time::sleep(Duration::from_millis(100)).await;
            let still_winner = {
                let state = app.state::<Arc<Mutex<DesktopState>>>();
                let guard = state.lock().unwrap();
                guard.committed_seq == seq
            };
            if !still_winner {
                return Err("Superseded during console window build retry".to_string());
            }
            match run_build_console_on_main(app, seq, 2, origin, view).await {
                Ok(win) => Ok(win),
                Err(second_err) => {
                    escalate_restart_or_bounded_exit(
                        app,
                        &format!("window-build-failed:{second_err}"),
                        transition_kind,
                        seq,
                    )
                    .await
                }
            }
        }
    }
}

async fn run_build_setup_on_main(
    app: &AppHandle<Wry>,
    seq: u64,
    attempt: u32,
    initial_about_blank: bool,
) -> Result<WebviewWindow<Wry>, String> {
    // Per `tauri-runtime-wry` (`Context::create_window`), `WebviewWindowBuilder::build()`
    // dispatches `Message::CreateWindow` to the event loop via proxy and awaits `rx.recv()`,
    // so it must be invoked from a background thread rather than `run_on_main_thread`.
    let app_clone = app.clone();
    tokio::task::spawn_blocking(move || {
        build_setup_window_once(&app_clone, seq, attempt, initial_about_blank)
    })
    .await
    .map_err(|e| e.to_string())?
}

async fn run_build_console_on_main(
    app: &AppHandle<Wry>,
    seq: u64,
    attempt: u32,
    origin: &str,
    view: ConsoleView,
) -> Result<WebviewWindow<Wry>, String> {
    let app_clone = app.clone();
    let origin_owned = origin.to_string();
    tokio::task::spawn_blocking(move || {
        build_console_window_once(&app_clone, seq, attempt, &origin_owned, view)
    })
    .await
    .map_err(|e| e.to_string())?
}

async fn flush_main_event_loop_fence(app: &AppHandle<Wry>) {
    let (tx, rx) = tokio::sync::oneshot::channel();
    if app
        .run_on_main_thread(move || {
            let _ = tx.send(());
        })
        .is_ok()
    {
        let _ = tokio::time::timeout(Duration::from_secs(10), rx).await;
    }
}

async fn wait_bounded_physical_destroy(
    app: &AppHandle<Wry>,
    label: &str,
    timeout_ms: u64,
) -> (bool, u64) {
    let started = Instant::now();
    loop {
        if is_physically_destroyed(app, label) {
            return (true, started.elapsed().as_millis() as u64);
        }
        let elapsed = started.elapsed().as_millis() as u64;
        if elapsed >= timeout_ms {
            return (
                is_physically_destroyed(app, label),
                started.elapsed().as_millis() as u64,
            );
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
}

fn check_still_winning_seq(app: &AppHandle<Wry>, my_seq: u64) -> bool {
    let state = app.state::<Arc<Mutex<DesktopState>>>();
    let guard = state.lock().unwrap();
    guard.committed_seq == my_seq
}

fn cleanup_unpromoted_window(app: &AppHandle<Wry>, label: &str) {
    if let Some(win) = app.get_webview_window(label) {
        let _ = win.hide();
        let _ = win.destroy();
    }
    let state = app.state::<Arc<Mutex<DesktopState>>>();
    let mut guard = state.lock().unwrap();
    guard.windows.remove(label);
    guard.pending_retired_labels.remove(label);
}

/// Executes the authoritative 3-stage bounded-wait `WindowEvent::Destroyed` retirement cleanup
/// (`v30.0` §2 C6.2):
/// - Stage C1: lock-free `window.close()` + up to `200ms` bounded wait (`20ms` steps).
/// - Stage C2: up to `2` rounds of lock-free `about:blank + hide + destroy()`, each with `250ms` bounded wait.
/// - Stage C3: if still not physically destroyed after `2 x 250ms` and still winning `my_seq`,
///   escalate via `agenthub-restart-once.lock` + lock-free `AppHandle::restart()` (or `app.exit(1)` if lock consumed).
pub async fn run_retirement_cleanup_for_seq(
    app: &AppHandle<Wry>,
    my_seq: u64,
    transition_kind: &str,
) {
    let delay_ms = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let guard = state.lock().unwrap();
        guard
            .delay_retirement_continuation_seqs
            .get(&my_seq)
            .copied()
            .unwrap_or(0)
    };
    if delay_ms > 0 {
        tokio::time::sleep(Duration::from_millis(delay_ms)).await;
    }

    if !check_still_winning_seq(app, my_seq) {
        // Superseded! Leave `pending_retired_labels` untouched for the new winner!
        return;
    }

    let snapshot_labels: Vec<String> = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let guard = state.lock().unwrap();
        if guard.committed_seq != my_seq {
            return;
        }
        guard.pending_retired_labels.iter().cloned().collect()
    };

    let ledger = app.state::<Arc<AuditLedger>>();

    for label in snapshot_labels {
        if !check_still_winning_seq(app, my_seq) {
            return;
        }

        if is_physically_destroyed(app, &label) {
            let state = app.state::<Arc<Mutex<DesktopState>>>();
            let mut guard = state.lock().unwrap();
            if guard.committed_seq == my_seq {
                guard.pending_retired_labels.remove(&label);
            }
            continue;
        }

        // Stage C1: initial close() + main-thread dequeue fence + 200ms bounded wait
        if let Some(win) = app.get_webview_window(&label) {
            let _ = win.close();
            flush_main_event_loop_fence(app).await;
        }
        let (c1_destroyed, c1_elapsed) = wait_bounded_physical_destroy(app, &label, 200).await;
        if !check_still_winning_seq(app, my_seq) {
            return;
        }

        if c1_destroyed {
            {
                let state = app.state::<Arc<Mutex<DesktopState>>>();
                let mut guard = state.lock().unwrap();
                if guard.committed_seq == my_seq {
                    guard.pending_retired_labels.remove(&label);
                }
            }
            ledger.record_retirement_event(RetirementStageEvent {
                seq: my_seq,
                transition_kind: transition_kind.to_string(),
                label: label.clone(),
                stage: "C1".to_string(),
                resolution: "closed-clean".to_string(),
                elapsed_ms: c1_elapsed,
            });
            continue;
        }

        // Notify any waiting self-test probe that C1 200ms expired with bridge still reachable!
        let probe_done_notify = {
            let ready_opt = ledger
                .close_prevented_probe_ready
                .lock()
                .unwrap()
                .remove(&label);
            let done_opt = ledger
                .close_prevented_probe_done
                .lock()
                .unwrap()
                .remove(&label);
            if let Some(ready) = ready_opt {
                ready.notify_waiters();
            }
            done_opt
        };
        if let Some(done_wait) = probe_done_notify {
            let _ = tokio::time::timeout(Duration::from_secs(5), done_wait.notified()).await;
        }

        // Stage C2: 2 rounds of lock-free about:blank + hide() + destroy(), each 250ms bounded wait
        let mut c2_resolved = false;
        for round in 1..=2 {
            if !check_still_winning_seq(app, my_seq) {
                return;
            }

            let close_mode = {
                let state = app.state::<Arc<Mutex<DesktopState>>>();
                let guard = state.lock().unwrap();
                guard
                    .close_test_modes
                    .get(&label)
                    .copied()
                    .unwrap_or(CloseTestMode::Normal)
            };

            if let Some(win) = app.get_webview_window(&label) {
                if let Ok(blank) = Url::parse("about:blank") {
                    let _ = win.navigate(blank);
                }
                let _ = win.hide();
                match close_mode {
                    CloseTestMode::PersistentDestroyFailure => {
                        let tracker = app.state::<Arc<DestroyedTracker>>();
                        tracker
                            .suppressed_destroy_labels
                            .lock()
                            .unwrap()
                            .insert(label.clone());
                    }
                    CloseTestMode::DelayedAsyncDestroy { delay_ms } if round == 1 => {
                        let win_delayed = win.clone();
                        tauri::async_runtime::spawn(async move {
                            tokio::time::sleep(Duration::from_millis(delay_ms)).await;
                            let _ = win_delayed.destroy();
                        });
                    }
                    _ => {
                        let _ = win.destroy();
                        flush_main_event_loop_fence(app).await;
                    }
                }
            }

            let (c2_destroyed, c2_elapsed) =
                wait_bounded_physical_destroy(app, &label, 250).await;
            if !check_still_winning_seq(app, my_seq) {
                return;
            }
            if c2_destroyed {
                {
                    let state = app.state::<Arc<Mutex<DesktopState>>>();
                    let mut guard = state.lock().unwrap();
                    if guard.committed_seq == my_seq {
                        guard.pending_retired_labels.remove(&label);
                    }
                }
                ledger.record_retirement_event(RetirementStageEvent {
                    seq: my_seq,
                    transition_kind: transition_kind.to_string(),
                    label: label.clone(),
                    stage: format!("C2-round-{round}"),
                    resolution: "destroyed-recovered".to_string(),
                    elapsed_ms: c2_elapsed,
                });
                c2_resolved = true;
                break;
            }
        }

        if !c2_resolved {
            if !check_still_winning_seq(app, my_seq) {
                return;
            }
            ledger.record_retirement_event(RetirementStageEvent {
                seq: my_seq,
                transition_kind: transition_kind.to_string(),
                label: label.clone(),
                stage: "C3".to_string(),
                resolution: "escalating-restart".to_string(),
                elapsed_ms: 700,
            });
            escalate_restart_or_bounded_exit(
                app,
                &format!("persistent-destroy-failure:{label}"),
                transition_kind,
                my_seq,
            )
            .await;
        }
    }
}

pub fn trigger_tray_reopen_setup(app: &AppHandle<Wry>) -> u64 {
    let my_seq = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        let next_seq = guard.committed_seq + 1;
        guard.committed_seq = next_seq;
        // CRITICAL: Tray "reopen_setup" preserves `agenthub-desktop.json` on disk and keeps `console_url` for echo!
        guard.desired_visible_role = DesiredVisibleRole::Setup;
        guard.retire_all_existing_windows_into_pending();
        guard.active_setup_epoch = Some(next_seq);
        guard.active_setup_label = Some(format!("setup-ep-{next_seq}"));
        next_seq
    };

    let app_bg = app.clone();
    tauri::async_runtime::spawn(async move {
        let Ok(win) =
            build_setup_window_with_recovery(&app_bg, my_seq, false, "T-TrayReopen").await
        else {
            return;
        };
        if !check_still_winning_seq(&app_bg, my_seq) {
            cleanup_unpromoted_window(&app_bg, win.label());
            return;
        }
        let _ = win.show();
        let _ = win.set_focus();
        run_retirement_cleanup_for_seq(&app_bg, my_seq, "T-TrayReopen").await;
    });

    my_seq
}

fn extract_req_id(headers: &http::HeaderMap, arg_req_id: Option<&str>) -> String {
    if let Some(h) = headers.get("x-agenthub-req-id").and_then(|v| v.to_str().ok()) {
        if !h.trim().is_empty() {
            return h.trim().to_string();
        }
    }
    if let Some(s) = arg_req_id {
        if !s.trim().is_empty() {
            return s.trim().to_string();
        }
    }
    format!("auto-{}", now_epoch_ms())
}

async fn sample_window_url_on_main(
    app: &AppHandle<Wry>,
    label: &str,
) -> Result<String, String> {
    {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let guard = state.lock().unwrap();
        if guard.inject_url_read_failure_labels.contains(label) {
            return Err("Injected webview.url() read failure".to_string());
        }
    }
    let (tx, rx) = tokio::sync::oneshot::channel();
    let app_main = app.clone();
    let label_owned = label.to_string();
    app.run_on_main_thread(move || {
        let res = match app_main.get_webview_window(&label_owned) {
            Some(w) => w.url().map(|u| u.as_str().to_string()).map_err(|e| e.to_string()),
            None => Err("WebviewWindow not found".to_string()),
        };
        let _ = tx.send(res);
    })
    .map_err(|e| e.to_string())?;
    rx.await.map_err(|e| e.to_string())?
}

fn validate_setup_caller_in_lock(
    guard: &mut DesktopState,
    caller_label: &str,
    sampled_url: &Result<String, String>,
) -> Result<(u64, String), (&'static str, String)> {
    let Some(win_entry) = guard.windows.get_mut(caller_label) else {
        return Err(("host-url-guard", "Unknown window label".to_string()));
    };
    if win_entry.retired {
        return Err((
            "handler-retired",
            "AGENTHUB_HANDLER_RETIRED: setup window epoch retired".to_string(),
        ));
    }
    if win_entry.role != WindowRole::Setup {
        return Err((
            "host-url-guard",
            "AGENTHUB_HOST_URL_GUARD: caller role is not Setup".to_string(),
        ));
    }
    let Ok(literal_url) = sampled_url else {
        return Err((
            "host-url-guard",
            "AGENTHUB_HOST_URL_GUARD: webview.url() read failure".to_string(),
        ));
    };

    let designated = guard.designated_setup_url.clone();
    if !win_entry.initial_designated_seen {
        if literal_url == "about:blank" {
            return Err((
                "host-url-guard",
                "AGENTHUB_HOST_URL_GUARD: initial about:blank early call rejected".to_string(),
            ));
        }
        if literal_url == &designated && !win_entry.tainted {
            win_entry.initial_designated_seen = true;
        } else {
            win_entry.tainted = true;
            win_entry.taint_reason = Some(format!("setup_deviation_before_designated:{literal_url}"));
            return Err((
                "host-url-guard",
                format!("AGENTHUB_HOST_URL_GUARD: deviated setup URL {literal_url}"),
            ));
        }
    } else if literal_url != &designated {
        win_entry.tainted = true;
        win_entry.taint_reason = Some(format!("setup_deviation_after_designated:{literal_url}"));
    }

    let epoch = win_entry.epoch;
    let is_tainted = win_entry.tainted;
    let initial_seen = win_entry.initial_designated_seen;

    if guard.active_setup_label.as_deref() != Some(caller_label)
        || guard.active_setup_epoch != Some(epoch)
    {
        return Err((
            "handler-retired",
            "AGENTHUB_HANDLER_RETIRED: setup caller is not active epoch".to_string(),
        ));
    }

    if !initial_seen || is_tainted || literal_url != &designated {
        return Err((
            "host-url-guard",
            "AGENTHUB_HOST_URL_GUARD: setup window tainted or literal URL mismatch".to_string(),
        ));
    }

    Ok((epoch, literal_url.clone()))
}

fn validate_console_caller_in_lock(
    guard: &mut DesktopState,
    caller_label: &str,
    sampled_url: &Result<String, String>,
) -> Result<(u64, String, String), (&'static str, String)> {
    let Some(win_entry) = guard.windows.get_mut(caller_label) else {
        return Err(("host-url-guard", "Unknown console window label".to_string()));
    };
    if win_entry.retired {
        return Err((
            "handler-retired",
            "AGENTHUB_HANDLER_RETIRED: console window epoch retired".to_string(),
        ));
    }
    if !win_entry.role.is_console() {
        return Err((
            "host-url-guard",
            "AGENTHUB_HOST_URL_GUARD: caller role is not Console".to_string(),
        ));
    }
    let epoch = win_entry.epoch;
    let expected_main = format!("main-ep-{epoch}");
    let expected_island = format!("island-ep-{epoch}");
    if guard.active_console_epoch != Some(epoch)
        || (caller_label != expected_main && caller_label != expected_island)
    {
        return Err((
            "handler-retired",
            "AGENTHUB_HANDLER_RETIRED: console caller is not active epoch".to_string(),
        ));
    }
    let Some(origin) = guard.console_url.clone() else {
        return Err((
            "host-url-guard",
            "AGENTHUB_HOST_URL_GUARD: no active console origin".to_string(),
        ));
    };
    let Ok(literal_url) = sampled_url else {
        return Err((
            "host-url-guard",
            "AGENTHUB_HOST_URL_GUARD: console webview.url() read failure".to_string(),
        ));
    };

    let trusted = is_trusted_console_navigation(literal_url, &origin);
    if !win_entry.tainted && trusted {
        win_entry.initial_designated_seen = true;
    } else if win_entry.initial_designated_seen && !trusted {
        win_entry.tainted = true;
        win_entry.taint_reason = Some(format!("console_untrusted_url:{literal_url}"));
    }

    if !win_entry.initial_designated_seen || win_entry.tainted || !trusted {
        return Err((
            "host-url-guard",
            "AGENTHUB_HOST_URL_GUARD: untrusted or tainted console URL".to_string(),
        ));
    }

    Ok((epoch, origin, literal_url.clone()))
}

#[tauri::command]
async fn get_config(
    app: AppHandle<Wry>,
    window: WebviewWindow<Wry>,
    request: tauri::ipc::Request<'_>,
    req_id: Option<String>,
) -> Result<DesktopConfigPayload, String> {
    let resolved_req_id = extract_req_id(request.headers(), req_id.as_deref());
    let caller_label = window.label().to_string();
    let sampled_url = sample_window_url_on_main(&app, &caller_label).await;

    let state = app.state::<Arc<Mutex<DesktopState>>>();
    let ledger = app.state::<Arc<AuditLedger>>();

    let mut guard = state.lock().unwrap();
    let configured_origin = guard.console_url.clone();
    match validate_setup_caller_in_lock(&mut guard, &caller_label, &sampled_url) {
        Ok((_epoch, literal_url)) => {
            let payload = DesktopConfigPayload {
                console_url: guard.console_url.clone(),
                platform: current_node_style_platform().to_string(),
                config_source: guard.config_source.clone(),
                config_locked: guard.config_locked,
                requires_setup: guard.console_url.is_none(),
            };
            drop(guard);
            ledger.record_host_observation(HostHandlerObservation {
                req_id: resolved_req_id,
                window_label: caller_label,
                command: "get_config".to_string(),
                observed_receiver_url: Some(literal_url.clone()),
                authoritative_decision_input: literal_url,
                decision_layer: "handler-admitted".to_string(),
                configured_origin,
                outcome: "ok".to_string(),
                error_string: None,
                target_config_commits: 0,
                side_effects_observed: 0,
            });
            Ok(payload)
        }
        Err((layer, err_msg)) => {
            drop(guard);
            let obs_url = sampled_url.ok();
            ledger.record_host_observation(HostHandlerObservation {
                req_id: resolved_req_id,
                window_label: caller_label,
                command: "get_config".to_string(),
                observed_receiver_url: obs_url.clone(),
                authoritative_decision_input: obs_url
                    .unwrap_or_else(|| "url_read_error".to_string()),
                decision_layer: layer.to_string(),
                configured_origin,
                outcome: "rejected".to_string(),
                error_string: Some(err_msg.clone()),
                target_config_commits: 0,
                side_effects_observed: 0,
            });
            Err(err_msg)
        }
    }
}

async fn maybe_await_prep_pause(app: &AppHandle<Wry>) {
    let (entered_opt, release_opt) = {
        let ledger = app.state::<Arc<AuditLedger>>();
        let entered = ledger.prep_pause_entered.lock().unwrap().take();
        let release = ledger.prep_pause_release.lock().unwrap().take();
        (entered, release)
    };
    if let Some(entered) = entered_opt {
        entered.notify_waiters();
    }
    if let Some(release) = release_opt {
        let _ = tokio::time::timeout(Duration::from_secs(5), release.notified()).await;
    }
}

#[tauri::command]
async fn save_server_url(
    app: AppHandle<Wry>,
    window: WebviewWindow<Wry>,
    request: tauri::ipc::Request<'_>,
    value: String,
    req_id: Option<String>,
) -> Result<SaveServerUrlResult, String> {
    let resolved_req_id = extract_req_id(request.headers(), req_id.as_deref());
    let caller_label = window.label().to_string();
    let initial_url = sample_window_url_on_main(&app, &caller_label).await;

    let ledger = app.state::<Arc<AuditLedger>>();
    let (caller_epoch, user_data_dir, config_locked, initial_configured_origin) = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        let configured_origin = guard.console_url.clone();
        match validate_setup_caller_in_lock(&mut guard, &caller_label, &initial_url) {
            Ok((epoch, _)) => {
                if guard.in_flight_setup_req_id.is_some() {
                    return Ok(SaveServerUrlResult {
                        ok: false,
                        error: Some("已有正在进行的服务器配置请求".to_string()),
                    });
                }
                guard.in_flight_setup_req_id = Some(resolved_req_id.clone());
                (
                    epoch,
                    guard.user_data_dir.clone(),
                    guard.config_locked,
                    configured_origin,
                )
            }
            Err((layer, err_msg)) => {
                drop(guard);
                let obs_url = initial_url.ok();
                ledger.record_host_observation(HostHandlerObservation {
                    req_id: resolved_req_id,
                    window_label: caller_label,
                    command: "save_server_url".to_string(),
                    observed_receiver_url: obs_url.clone(),
                    authoritative_decision_input: obs_url
                        .unwrap_or_else(|| "url_read_error".to_string()),
                    decision_layer: layer.to_string(),
                    configured_origin,
                    outcome: "rejected".to_string(),
                    error_string: Some(err_msg.clone()),
                    target_config_commits: 0,
                    side_effects_observed: 0,
                });
                return Err(err_msg);
            }
        }
    };

    let clear_in_flight = |app: &AppHandle<Wry>, req_id_str: &str| {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        if guard.in_flight_setup_req_id.as_deref() == Some(req_id_str) {
            guard.in_flight_setup_req_id = None;
        }
    };

    if config_locked {
        clear_in_flight(&app, &resolved_req_id);
        return Ok(SaveServerUrlResult {
            ok: false,
            error: Some("当前地址由启动参数或环境变量锁定".to_string()),
        });
    }

    let Some(normalized_origin) = normalize_server_url(Some(&value)) else {
        clear_in_flight(&app, &resolved_req_id);
        return Ok(SaveServerUrlResult {
            ok: false,
            error: Some("请输入有效的服务器根地址（公网地址需使用 HTTPS）".to_string()),
        });
    };

    // Lock-free async preparation: 8s no-redirect 2xx `/healthz` + unique `.tmp` staging + optional test barrier
    if let Err(probe_err) = probe_agenthub_server(&normalized_origin, 8_000).await {
        clear_in_flight(&app, &resolved_req_id);
        return Ok(SaveServerUrlResult {
            ok: false,
            error: Some(probe_err),
        });
    }

    let temp_path = match stage_temp_server_url(&user_data_dir, &normalized_origin, &resolved_req_id)
    {
        Ok(p) => p,
        Err(e) => {
            clear_in_flight(&app, &resolved_req_id);
            return Ok(SaveServerUrlResult {
                ok: false,
                error: Some(e),
            });
        }
    };

    maybe_await_prep_pause(&app).await;

    // Sample `webview.url()` on the main UI thread, then execute the 5-item atomic ownership check inside `Mutex<DesktopState>`!
    let (tx, rx) = tokio::sync::oneshot::channel();
    let app_main = app.clone();
    let caller_label_main = caller_label.clone();
    let req_id_main = resolved_req_id.clone();
    let normalized_main = normalized_origin.clone();
    let temp_path_main = temp_path.clone();

    if let Err(e) = app.run_on_main_thread(move || {
        let sampled_url: Result<String, String> = {
            let state = app_main.state::<Arc<Mutex<DesktopState>>>();
            let guard = state.lock().unwrap();
            if guard.inject_url_read_failure_labels.contains(&caller_label_main) {
                Err("Injected webview.url() read failure".to_string())
            } else {
                drop(guard);
                match app_main.get_webview_window(&caller_label_main) {
                    Some(w) => w.url().map(|u| u.as_str().to_string()).map_err(|err| err.to_string()),
                    None => Err("Setup window missing at commit".to_string()),
                }
            }
        };

        let state = app_main.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        let designated = guard.designated_setup_url.clone();

        if let Ok(ref u) = sampled_url {
            if let Some(w) = guard.windows.get_mut(&caller_label_main) {
                if w.initial_designated_seen && u != &designated {
                    w.tainted = true;
                    w.taint_reason = Some(format!("save_commit_url_deviation:{u}"));
                }
            }
        }

        // Exact 5-item atomic ownership check (`v30.0` §2 C6.2 line 278):
        let retired_now = guard
            .windows
            .get(&caller_label_main)
            .map(|w| w.retired)
            .unwrap_or(true);
        let item1 = guard.active_setup_label.as_deref() == Some(caller_label_main.as_str())
            && guard.active_setup_epoch == Some(caller_epoch);
        let item2 = guard
            .windows
            .get(&caller_label_main)
            .map(|w| !w.retired && w.initial_designated_seen && !w.tainted)
            .unwrap_or(false);
        let item3 = sampled_url
            .as_ref()
            .map(|u| u == &designated)
            .unwrap_or(false);
        let item4 = guard.in_flight_setup_req_id.as_deref() == Some(req_id_main.as_str());
        let next_seq = guard.committed_seq + 1;

        if !(item1 && item2 && item3 && item4) {
            if guard.in_flight_setup_req_id.as_deref() == Some(req_id_main.as_str()) {
                guard.in_flight_setup_req_id = None;
            }
            let _ = fs::remove_file(&temp_path_main);
            let layer = if retired_now || !item1 {
                "handler-retired"
            } else {
                "host-url-guard"
            };
            let _ = tx.send(Err((
                layer.to_string(),
                sampled_url.ok(),
                format!("AGENTHUB_COMMIT_REJECTED:{layer}"),
            )));
            return;
        }

        if let Err(rename_err) = commit_staged_server_url(&guard.user_data_dir, &temp_path_main) {
            guard.in_flight_setup_req_id = None;
            let _ = fs::remove_file(&temp_path_main);
            let _ = tx.send(Err((
                "io-error".to_string(),
                sampled_url.ok(),
                rename_err,
            )));
            return;
        }

        guard.in_flight_setup_req_id = None;
        guard.console_url = Some(normalized_main.clone());
        guard.config_source = "stored".to_string();
        guard.config_locked = false;
        guard.committed_seq = next_seq;
        guard.desired_visible_role = DesiredVisibleRole::Console {
            origin: normalized_main,
        };
        guard.retire_all_existing_windows_into_pending();
        guard.active_console_epoch = Some(next_seq);

        let _ = tx.send(Ok((next_seq, sampled_url.unwrap_or(designated))));
    }) {
        clear_in_flight(&app, &resolved_req_id);
        let _ = fs::remove_file(&temp_path);
        return Err(e.to_string());
    }

    match rx.await.map_err(|e| e.to_string())? {
        Ok((my_seq, verified_url)) => {
            ledger.record_host_observation(HostHandlerObservation {
                req_id: resolved_req_id,
                window_label: caller_label,
                command: "save_server_url".to_string(),
                observed_receiver_url: Some(verified_url.clone()),
                authoritative_decision_input: verified_url,
                decision_layer: "handler-admitted".to_string(),
                configured_origin: Some(normalized_origin.clone()),
                outcome: "ok".to_string(),
                error_string: None,
                target_config_commits: 1,
                side_effects_observed: 1,
            });

            let app_bg = app.clone();
            let target_origin = normalized_origin.clone();
            tauri::async_runtime::spawn(async move {
                // Optional continuation delay for testing supersession (`1 -> 2 -> 3`)
                let pre_build_delay = {
                    let state = app_bg.state::<Arc<Mutex<DesktopState>>>();
                    let guard = state.lock().unwrap();
                    guard
                        .delay_retirement_continuation_seqs
                        .get(&my_seq)
                        .copied()
                        .unwrap_or(0)
                };
                if pre_build_delay > 0 {
                    tokio::time::sleep(Duration::from_millis(pre_build_delay)).await;
                }

                let Ok(win) = build_console_window_with_recovery(
                    &app_bg,
                    my_seq,
                    &target_origin,
                    ConsoleView::Main,
                    "T-Save",
                )
                .await
                else {
                    return;
                };

                if !check_still_winning_seq(&app_bg, my_seq) {
                    // Superseded! Clean up ONLY our own unpromoted `main-ep-{my_seq}` and preserve `pending_retired_labels`!
                    cleanup_unpromoted_window(&app_bg, win.label());
                    return;
                }

                let _ = win.show();
                let _ = win.set_focus();
                run_retirement_cleanup_for_seq(&app_bg, my_seq, "T-Save").await;
            });

            Ok(SaveServerUrlResult {
                ok: true,
                error: None,
            })
        }
        Err((layer, obs_url, err_msg)) => {
            if layer == "io-error" {
                return Ok(SaveServerUrlResult {
                    ok: false,
                    error: Some(err_msg),
                });
            }
            ledger.record_host_observation(HostHandlerObservation {
                req_id: resolved_req_id,
                window_label: caller_label,
                command: "save_server_url".to_string(),
                observed_receiver_url: obs_url.clone(),
                authoritative_decision_input: obs_url
                    .unwrap_or_else(|| "url_read_error".to_string()),
                decision_layer: layer,
                configured_origin: initial_configured_origin,
                outcome: "rejected".to_string(),
                error_string: Some(err_msg.clone()),
                target_config_commits: 0,
                side_effects_observed: 0,
            });
            Err(err_msg)
        }
    }
}

#[tauri::command]
async fn clear_server_url(
    app: AppHandle<Wry>,
    window: WebviewWindow<Wry>,
    request: tauri::ipc::Request<'_>,
    req_id: Option<String>,
) -> Result<bool, String> {
    let resolved_req_id = extract_req_id(request.headers(), req_id.as_deref());
    let caller_label = window.label().to_string();
    let initial_url = sample_window_url_on_main(&app, &caller_label).await;

    let ledger = app.state::<Arc<AuditLedger>>();
    let (caller_epoch, config_locked, initial_configured_origin) = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        let configured_origin = guard.console_url.clone();
        match validate_setup_caller_in_lock(&mut guard, &caller_label, &initial_url) {
            Ok((epoch, _)) => {
                if guard.in_flight_setup_req_id.is_some() {
                    return Ok(false);
                }
                guard.in_flight_setup_req_id = Some(resolved_req_id.clone());
                (epoch, guard.config_locked, configured_origin)
            }
            Err((layer, err_msg)) => {
                drop(guard);
                let obs_url = initial_url.ok();
                ledger.record_host_observation(HostHandlerObservation {
                    req_id: resolved_req_id,
                    window_label: caller_label,
                    command: "clear_server_url".to_string(),
                    observed_receiver_url: obs_url.clone(),
                    authoritative_decision_input: obs_url
                        .unwrap_or_else(|| "url_read_error".to_string()),
                    decision_layer: layer.to_string(),
                    configured_origin,
                    outcome: "rejected".to_string(),
                    error_string: Some(err_msg.clone()),
                    target_config_commits: 0,
                    side_effects_observed: 0,
                });
                return Err(err_msg);
            }
        }
    };

    if config_locked {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        if guard.in_flight_setup_req_id.as_deref() == Some(resolved_req_id.as_str()) {
            guard.in_flight_setup_req_id = None;
        }
        return Ok(false);
    }

    maybe_await_prep_pause(&app).await;

    let (tx, rx) = tokio::sync::oneshot::channel();
    let app_main = app.clone();
    let caller_label_main = caller_label.clone();
    let req_id_main = resolved_req_id.clone();

    app.run_on_main_thread(move || {
        let sampled_url: Result<String, String> = {
            let state = app_main.state::<Arc<Mutex<DesktopState>>>();
            let guard = state.lock().unwrap();
            if guard.inject_url_read_failure_labels.contains(&caller_label_main) {
                Err("Injected webview.url() read failure".to_string())
            } else {
                drop(guard);
                match app_main.get_webview_window(&caller_label_main) {
                    Some(w) => w.url().map(|u| u.as_str().to_string()).map_err(|err| err.to_string()),
                    None => Err("Setup window missing at clear commit".to_string()),
                }
            }
        };

        let state = app_main.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        let designated = guard.designated_setup_url.clone();

        if let Ok(ref u) = sampled_url {
            if let Some(w) = guard.windows.get_mut(&caller_label_main) {
                if w.initial_designated_seen && u != &designated {
                    w.tainted = true;
                    w.taint_reason = Some(format!("clear_commit_url_deviation:{u}"));
                }
            }
        }

        let retired_now = guard
            .windows
            .get(&caller_label_main)
            .map(|w| w.retired)
            .unwrap_or(true);
        let item1 = guard.active_setup_label.as_deref() == Some(caller_label_main.as_str())
            && guard.active_setup_epoch == Some(caller_epoch);
        let item2 = guard
            .windows
            .get(&caller_label_main)
            .map(|w| !w.retired && w.initial_designated_seen && !w.tainted)
            .unwrap_or(false);
        let item3 = sampled_url
            .as_ref()
            .map(|u| u == &designated)
            .unwrap_or(false);
        let item4 = guard.in_flight_setup_req_id.as_deref() == Some(req_id_main.as_str());
        let next_seq = guard.committed_seq + 1;

        if !(item1 && item2 && item3 && item4) {
            if guard.in_flight_setup_req_id.as_deref() == Some(req_id_main.as_str()) {
                guard.in_flight_setup_req_id = None;
            }
            let layer = if retired_now || !item1 {
                "handler-retired"
            } else {
                "host-url-guard"
            };
            let _ = tx.send(Err((
                layer.to_string(),
                sampled_url.ok(),
                format!("AGENTHUB_COMMIT_REJECTED:{layer}"),
            )));
            return;
        }

        let inject_io = guard.inject_clear_io_error;
        let user_data = guard.user_data_dir.clone();
        match clear_stored_server_url(&user_data, inject_io) {
            Ok(outcome) => {
                guard.in_flight_setup_req_id = None;
                let resolved = resolve_startup_console_target(
                    &guard.startup_argv,
                    guard.env_desktop_url.as_deref(),
                    guard.env_public_url.as_deref(),
                    None,
                );
                guard.console_url = resolved.console_url.clone();
                guard.config_source = resolved.source.as_str().to_string();
                guard.config_locked = resolved.locked;
                guard.committed_seq = next_seq;
                guard.retire_all_existing_windows_into_pending();
                match &resolved.console_url {
                    Some(origin) => {
                        guard.desired_visible_role = DesiredVisibleRole::Console {
                            origin: origin.clone(),
                        };
                        guard.active_console_epoch = Some(next_seq);
                    }
                    None => {
                        guard.desired_visible_role = DesiredVisibleRole::Setup;
                        guard.active_setup_epoch = Some(next_seq);
                        guard.active_setup_label = Some(format!("setup-ep-{next_seq}"));
                    }
                }
                let _ = tx.send(Ok((
                    next_seq,
                    outcome.side_effects_count(),
                    sampled_url.unwrap_or(designated),
                    resolved.console_url,
                )));
            }
            Err(io_err) => {
                // I/O error: 0/0, do NOT advance `committed_seq`!
                guard.in_flight_setup_req_id = None;
                let _ = tx.send(Err((
                    "io-error".to_string(),
                    sampled_url.ok(),
                    io_err,
                )));
            }
        }
    })
    .map_err(|e| e.to_string())?;

    match rx.await.map_err(|e| e.to_string())? {
        Ok((my_seq, side_effects, verified_url, post_clear_console)) => {
            ledger.record_host_observation(HostHandlerObservation {
                req_id: resolved_req_id,
                window_label: caller_label,
                command: "clear_server_url".to_string(),
                observed_receiver_url: Some(verified_url.clone()),
                authoritative_decision_input: verified_url,
                decision_layer: "handler-admitted".to_string(),
                configured_origin: post_clear_console.clone(),
                outcome: "ok".to_string(),
                error_string: None,
                target_config_commits: 1,
                side_effects_observed: side_effects,
            });

            // Build `setup-ep-{my_seq}` (or `main-ep-{my_seq}` if locked override) immediately so caller / supersession tests see the activated epoch, then run retirement cleanup!
            if let Some(origin) = post_clear_console {
                let win = build_console_window_with_recovery(
                    &app,
                    my_seq,
                    &origin,
                    ConsoleView::Main,
                    "T-SetupClear",
                )
                .await?;
                if check_still_winning_seq(&app, my_seq) {
                    let _ = win.show();
                    let _ = win.set_focus();
                    let app_bg = app.clone();
                    tauri::async_runtime::spawn(async move {
                        run_retirement_cleanup_for_seq(&app_bg, my_seq, "T-SetupClear").await;
                    });
                } else {
                    cleanup_unpromoted_window(&app, win.label());
                }
            } else {
                let win =
                    build_setup_window_with_recovery(&app, my_seq, false, "T-SetupClear").await?;
                if check_still_winning_seq(&app, my_seq) {
                    let _ = win.show();
                    let _ = win.set_focus();
                    let app_bg = app.clone();
                    tauri::async_runtime::spawn(async move {
                        run_retirement_cleanup_for_seq(&app_bg, my_seq, "T-SetupClear").await;
                    });
                } else {
                    cleanup_unpromoted_window(&app, win.label());
                }
            }

            Ok(true)
        }
        Err((layer, obs_url, err_msg)) => {
            ledger.record_host_observation(HostHandlerObservation {
                req_id: resolved_req_id,
                window_label: caller_label,
                command: "clear_server_url".to_string(),
                observed_receiver_url: obs_url.clone(),
                authoritative_decision_input: obs_url
                    .unwrap_or_else(|| "url_read_error".to_string()),
                decision_layer: layer,
                configured_origin: initial_configured_origin,
                outcome: "rejected".to_string(),
                error_string: Some(err_msg.clone()),
                target_config_commits: 0,
                side_effects_observed: 0,
            });
            Err(err_msg)
        }
    }
}

#[tauri::command]
async fn show_main(
    app: AppHandle<Wry>,
    window: WebviewWindow<Wry>,
    request: tauri::ipc::Request<'_>,
    req_id: Option<String>,
) -> Result<(), String> {
    let resolved_req_id = extract_req_id(request.headers(), req_id.as_deref());
    let caller_label = window.label().to_string();
    let sampled_url = sample_window_url_on_main(&app, &caller_label).await;

    let ledger = app.state::<Arc<AuditLedger>>();
    let check = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        let configured_origin = guard.console_url.clone();
        validate_console_caller_in_lock(&mut guard, &caller_label, &sampled_url)
            .map_err(|(l, e)| (l, e, configured_origin))
    };

    match check {
        Ok((epoch, origin, literal_url)) => {
            let main_label = format!("main-ep-{epoch}");
            if let Some(main_win) = app.get_webview_window(&main_label) {
                let _ = main_win.show();
                let _ = main_win.unminimize();
                let _ = main_win.set_focus();
            }
            ledger.record_host_observation(HostHandlerObservation {
                req_id: resolved_req_id,
                window_label: caller_label,
                command: "show_main".to_string(),
                observed_receiver_url: Some(literal_url.clone()),
                authoritative_decision_input: literal_url,
                decision_layer: "handler-admitted".to_string(),
                configured_origin: Some(origin),
                outcome: "ok".to_string(),
                error_string: None,
                target_config_commits: 0,
                side_effects_observed: 0,
            });
            Ok(())
        }
        Err((layer, err_msg, configured_origin)) => {
            let obs_url = sampled_url.ok();
            ledger.record_host_observation(HostHandlerObservation {
                req_id: resolved_req_id,
                window_label: caller_label,
                command: "show_main".to_string(),
                observed_receiver_url: obs_url.clone(),
                authoritative_decision_input: obs_url
                    .unwrap_or_else(|| "url_read_error".to_string()),
                decision_layer: layer.to_string(),
                configured_origin,
                outcome: "rejected".to_string(),
                error_string: Some(err_msg.clone()),
                target_config_commits: 0,
                side_effects_observed: 0,
            });
            Err(err_msg)
        }
    }
}

pub async fn ensure_and_show_island_for_epoch(
    app: &AppHandle<Wry>,
    epoch: u64,
    origin: &str,
) -> Result<(), String> {
    let island_label = format!("island-ep-{epoch}");
    if let Some(existing) = app.get_webview_window(&island_label) {
        let _ = existing.show();
        let _ = existing.set_focus();
        return Ok(());
    }
    let win = build_console_window_with_recovery(
        app,
        epoch,
        origin,
        ConsoleView::Island,
        "IslandLazyCreate",
    )
    .await?;
    if check_still_winning_seq(app, epoch) {
        let _ = win.show();
        let _ = win.set_focus();
    } else {
        cleanup_unpromoted_window(app, win.label());
    }
    Ok(())
}

#[tauri::command]
async fn show_island(
    app: AppHandle<Wry>,
    window: WebviewWindow<Wry>,
    request: tauri::ipc::Request<'_>,
    req_id: Option<String>,
) -> Result<(), String> {
    let resolved_req_id = extract_req_id(request.headers(), req_id.as_deref());
    let caller_label = window.label().to_string();
    let sampled_url = sample_window_url_on_main(&app, &caller_label).await;

    let ledger = app.state::<Arc<AuditLedger>>();
    let check = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        let configured_origin = guard.console_url.clone();
        validate_console_caller_in_lock(&mut guard, &caller_label, &sampled_url)
            .map_err(|(l, e)| (l, e, configured_origin))
    };

    match check {
        Ok((epoch, origin, literal_url)) => {
            ensure_and_show_island_for_epoch(&app, epoch, &origin).await?;
            ledger.record_host_observation(HostHandlerObservation {
                req_id: resolved_req_id,
                window_label: caller_label,
                command: "show_island".to_string(),
                observed_receiver_url: Some(literal_url.clone()),
                authoritative_decision_input: literal_url,
                decision_layer: "handler-admitted".to_string(),
                configured_origin: Some(origin),
                outcome: "ok".to_string(),
                error_string: None,
                target_config_commits: 0,
                side_effects_observed: 0,
            });
            Ok(())
        }
        Err((layer, err_msg, configured_origin)) => {
            let obs_url = sampled_url.ok();
            ledger.record_host_observation(HostHandlerObservation {
                req_id: resolved_req_id,
                window_label: caller_label,
                command: "show_island".to_string(),
                observed_receiver_url: obs_url.clone(),
                authoritative_decision_input: obs_url
                    .unwrap_or_else(|| "url_read_error".to_string()),
                decision_layer: layer.to_string(),
                configured_origin,
                outcome: "rejected".to_string(),
                error_string: Some(err_msg.clone()),
                target_config_commits: 0,
                side_effects_observed: 0,
            });
            Err(err_msg)
        }
    }
}

#[tauri::command]
async fn open_external_console(
    app: AppHandle<Wry>,
    window: WebviewWindow<Wry>,
    request: tauri::ipc::Request<'_>,
    req_id: Option<String>,
) -> Result<(), String> {
    let resolved_req_id = extract_req_id(request.headers(), req_id.as_deref());
    let caller_label = window.label().to_string();
    let sampled_url = sample_window_url_on_main(&app, &caller_label).await;

    let ledger = app.state::<Arc<AuditLedger>>();
    let check = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        let configured_origin = guard.console_url.clone();
        validate_console_caller_in_lock(&mut guard, &caller_label, &sampled_url)
            .map_err(|(l, e)| (l, e, configured_origin))
    };

    match check {
        Ok((_epoch, origin, literal_url)) => {
            open_external_http_url(&app, &origin);
            ledger.record_host_observation(HostHandlerObservation {
                req_id: resolved_req_id,
                window_label: caller_label,
                command: "open_external_console".to_string(),
                observed_receiver_url: Some(literal_url.clone()),
                authoritative_decision_input: literal_url,
                decision_layer: "handler-admitted".to_string(),
                configured_origin: Some(origin),
                outcome: "ok".to_string(),
                error_string: None,
                target_config_commits: 0,
                side_effects_observed: 0,
            });
            Ok(())
        }
        Err((layer, err_msg, configured_origin)) => {
            let obs_url = sampled_url.ok();
            ledger.record_host_observation(HostHandlerObservation {
                req_id: resolved_req_id,
                window_label: caller_label,
                command: "open_external_console".to_string(),
                observed_receiver_url: obs_url.clone(),
                authoritative_decision_input: obs_url
                    .unwrap_or_else(|| "url_read_error".to_string()),
                decision_layer: layer.to_string(),
                configured_origin,
                outcome: "rejected".to_string(),
                error_string: Some(err_msg.clone()),
                target_config_commits: 0,
                side_effects_observed: 0,
            });
            Err(err_msg)
        }
    }
}

#[tauri::command]
async fn ipc_transport_ping(
    app: AppHandle<Wry>,
    window: WebviewWindow<Wry>,
    request: tauri::ipc::Request<'_>,
    req_id: Option<String>,
) -> Result<TransportPingResult, String> {
    let resolved_req_id = extract_req_id(request.headers(), req_id.as_deref());
    let caller_label = window.label().to_string();
    let sampled_url = sample_window_url_on_main(&app, &caller_label).await;

    let ledger = app.state::<Arc<AuditLedger>>();
    let role_opt = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let guard = state.lock().unwrap();
        guard.windows.get(&caller_label).map(|w| w.role)
    };

    let state = app.state::<Arc<Mutex<DesktopState>>>();
    let mut guard = state.lock().unwrap();
    let configured_origin = guard.console_url.clone();

    match role_opt {
        Some(WindowRole::Setup) => {
            match validate_setup_caller_in_lock(&mut guard, &caller_label, &sampled_url) {
                Ok((epoch, literal_url)) => {
                    drop(guard);
                    ledger.record_host_observation(HostHandlerObservation {
                        req_id: resolved_req_id,
                        window_label: caller_label.clone(),
                        command: "ipc_transport_ping".to_string(),
                        observed_receiver_url: Some(literal_url.clone()),
                        authoritative_decision_input: literal_url.clone(),
                        decision_layer: "handler-admitted".to_string(),
                        configured_origin,
                        outcome: "ok".to_string(),
                        error_string: None,
                        target_config_commits: 0,
                        side_effects_observed: 0,
                    });
                    Ok(TransportPingResult {
                        ok: true,
                        role: "setup".to_string(),
                        epoch,
                        window_label: caller_label,
                        url: literal_url,
                    })
                }
                Err((layer, err_msg)) => {
                    drop(guard);
                    let obs_url = sampled_url.ok();
                    ledger.record_host_observation(HostHandlerObservation {
                        req_id: resolved_req_id,
                        window_label: caller_label,
                        command: "ipc_transport_ping".to_string(),
                        observed_receiver_url: obs_url.clone(),
                        authoritative_decision_input: obs_url
                            .unwrap_or_else(|| "url_read_error".to_string()),
                        decision_layer: layer.to_string(),
                        configured_origin,
                        outcome: "rejected".to_string(),
                        error_string: Some(err_msg.clone()),
                        target_config_commits: 0,
                        side_effects_observed: 0,
                    });
                    Err(err_msg)
                }
            }
        }
        Some(WindowRole::ConsoleMain | WindowRole::ConsoleIsland) => {
            match validate_console_caller_in_lock(&mut guard, &caller_label, &sampled_url) {
                Ok((epoch, origin, literal_url)) => {
                    drop(guard);
                    ledger.record_host_observation(HostHandlerObservation {
                        req_id: resolved_req_id,
                        window_label: caller_label.clone(),
                        command: "ipc_transport_ping".to_string(),
                        observed_receiver_url: Some(literal_url.clone()),
                        authoritative_decision_input: literal_url.clone(),
                        decision_layer: "handler-admitted".to_string(),
                        configured_origin: Some(origin),
                        outcome: "ok".to_string(),
                        error_string: None,
                        target_config_commits: 0,
                        side_effects_observed: 0,
                    });
                    Ok(TransportPingResult {
                        ok: true,
                        role: "console".to_string(),
                        epoch,
                        window_label: caller_label,
                        url: literal_url,
                    })
                }
                Err((layer, err_msg)) => {
                    drop(guard);
                    let obs_url = sampled_url.ok();
                    ledger.record_host_observation(HostHandlerObservation {
                        req_id: resolved_req_id,
                        window_label: caller_label,
                        command: "ipc_transport_ping".to_string(),
                        observed_receiver_url: obs_url.clone(),
                        authoritative_decision_input: obs_url
                            .unwrap_or_else(|| "url_read_error".to_string()),
                        decision_layer: layer.to_string(),
                        configured_origin,
                        outcome: "rejected".to_string(),
                        error_string: Some(err_msg.clone()),
                        target_config_commits: 0,
                        side_effects_observed: 0,
                    });
                    Err(err_msg)
                }
            }
        }
        None => {
            drop(guard);
            let obs_url = sampled_url.ok();
            let err_msg = "AGENTHUB_HOST_URL_GUARD: unregistered window".to_string();
            ledger.record_host_observation(HostHandlerObservation {
                req_id: resolved_req_id,
                window_label: caller_label,
                command: "ipc_transport_ping".to_string(),
                observed_receiver_url: obs_url.clone(),
                authoritative_decision_input: obs_url
                    .unwrap_or_else(|| "url_read_error".to_string()),
                decision_layer: "host-url-guard".to_string(),
                configured_origin,
                outcome: "rejected".to_string(),
                error_string: Some(err_msg.clone()),
                target_config_commits: 0,
                side_effects_observed: 0,
            });
            Err(err_msg)
        }
    }
}

fn setup_tray_and_menus(app: &AppHandle<Wry>) {
    let Ok(open_console) = MenuItem::with_id(app, "open_console", "打开控制台", true, None::<&str>)
    else {
        return;
    };
    let Ok(open_island) = MenuItem::with_id(
        app,
        "open_island",
        "打开 AgentHub Island",
        true,
        None::<&str>,
    ) else {
        return;
    };
    let Ok(reopen_setup) = MenuItem::with_id(app, "reopen_setup", "服务器设置", true, None::<&str>)
    else {
        return;
    };
    let Ok(open_browser) =
        MenuItem::with_id(app, "open_browser", "在浏览器打开", true, None::<&str>)
    else {
        return;
    };
    let Ok(check_updates) =
        MenuItem::with_id(app, "check_updates", "检查更新…", true, None::<&str>)
    else {
        return;
    };
    let Ok(sep) = PredefinedMenuItem::separator(app) else {
        return;
    };
    let Ok(quit_item) = MenuItem::with_id(app, "quit_app", "退出 AgentHub", true, None::<&str>)
    else {
        return;
    };

    if let Ok(tray_menu) = Menu::with_items(
        app,
        &[
            &open_console,
            &open_island,
            &reopen_setup,
            &open_browser,
            &check_updates,
            &sep,
            &quit_item,
        ],
    ) {
        let icon = tauri::image::Image::new_owned(generate_tray_rgba_32x32(), 32, 32);
        let _ = TrayIconBuilder::with_id("agenthub-tray")
            .tooltip("AgentHub")
            .icon(icon)
            .menu(&tray_menu)
            .on_menu_event(|app_handle, event| handle_host_menu_action(app_handle, event.id.as_ref()))
            .on_tray_icon_event(|tray, event| {
                if let TrayIconEvent::Click {
                    button: MouseButton::Left,
                    button_state: MouseButtonState::Up,
                    ..
                } = event
                {
                    handle_host_menu_action(tray.app_handle(), "open_island");
                }
            })
            .build(app);
    }

    if let Ok(app_sub) = Submenu::with_items(
        app,
        "AgentHub",
        true,
        &[
            &open_console,
            &open_island,
            &reopen_setup,
            &open_browser,
            &check_updates,
            &sep,
            &quit_item,
        ],
    ) {
        if let Ok(app_menu) = Menu::with_items(app, &[&app_sub]) {
            let _ = app.set_menu(app_menu);
        }
    }
}

pub fn handle_host_menu_action(app: &AppHandle<Wry>, action_id: &str) {
    match action_id {
        "open_console" => focus_primary_window(app),
        "open_island" => {
            let target = {
                let state = app.state::<Arc<Mutex<DesktopState>>>();
                let guard = state.lock().unwrap();
                match (&guard.active_console_epoch, &guard.console_url) {
                    (Some(ep), Some(origin)) => Some((*ep, origin.clone())),
                    _ => None,
                }
            };
            if let Some((ep, origin)) = target {
                let app_bg = app.clone();
                tauri::async_runtime::spawn(async move {
                    let _ = ensure_and_show_island_for_epoch(&app_bg, ep, &origin).await;
                });
            } else {
                focus_primary_window(app);
            }
        }
        "reopen_setup" => {
            let _ = trigger_tray_reopen_setup(app);
        }
        "open_browser" => {
            let origin_opt = {
                let state = app.state::<Arc<Mutex<DesktopState>>>();
                let guard = state.lock().unwrap();
                guard.console_url.clone()
            };
            if let Some(origin) = origin_opt {
                open_external_http_url(app, &origin);
            } else {
                let _ = trigger_tray_reopen_setup(app);
            }
        }
        "check_updates" => {
            let origin_opt = {
                let state = app.state::<Arc<Mutex<DesktopState>>>();
                let guard = state.lock().unwrap();
                guard.console_url.clone()
            };
            let app_bg = app.clone();
            tauri::async_runtime::spawn(async move {
                let res = updater::check_for_desktop_update(
                    origin_opt.as_deref(),
                    env!("CARGO_PKG_VERSION"),
                    None,
                    10_000,
                )
                .await;
                if let updater::DesktopUpdateCheckResult::UpdateAvailable {
                    updates_page_url, ..
                } = res
                {
                    open_external_http_url(&app_bg, &updates_page_url);
                }
            });
        }
        "quit_app" => {
            {
                let state = app.state::<Arc<Mutex<DesktopState>>>();
                let mut guard = state.lock().unwrap();
                guard.is_quitting = true;
            }
            if let Some(si) = app.try_state::<Arc<SingleInstanceGuard>>() {
                si.release();
            }
            app.exit(0);
        }
        _ => {}
    }
}

fn extract_cli_flag(argv: &[String], prefix: &str) -> Option<String> {
    argv.iter()
        .map(|s| s.trim())
        .find_map(|s| s.strip_prefix(prefix).map(|v| v.to_string()))
}

pub fn run() {
    let argv: Vec<String> = std::env::args().collect();
    let selftest_scenario = extract_cli_flag(&argv, "--self-test-scenario=");
    let selftest_report = extract_cli_flag(&argv, "--self-test-report=").map(PathBuf::from);
    let selftest_target_origin = extract_cli_flag(&argv, "--selftest-target-origin=");
    let selftest_enabled = selftest_scenario.is_some();

    let custom_user_data = extract_cli_flag(&argv, "--user-data-dir=").map(PathBuf::from);
    let default_user_data = std::env::var_os("APPDATA")
        .or_else(|| std::env::var_os("HOME"))
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir)
        .join("xin.ifix.agenthub.desktop");
    let user_data_dir = custom_user_data.unwrap_or(default_user_data);
    let _ = fs::create_dir_all(&user_data_dir);

    let restarting_hint = config::read_restart_once_lock(&user_data_dir).is_some();
    let single_instance_pair =
        match acquire_or_forward_single_instance(&user_data_dir, &argv, restarting_hint) {
            Ok(Some(pair)) => pair,
            Ok(None) => {
                // Second instance forwarded focus to primary instance -> exit 0!
                return;
            }
            Err(err) => {
                eprintln!("Failed to initialize single-instance lock: {err}");
                return;
            }
        };

    let selftest_bus = Arc::new(SelftestEventBus::default());
    let loopback_setup_port = start_loopback_setup_server(selftest_bus.clone(), selftest_enabled)
        .expect("failed to bind loopback setup server");
    let designated_setup_url = build_designated_setup_url(loopback_setup_port);

    let env_desktop = std::env::var("AGENTHUB_DESKTOP_URL").ok();
    let env_public = std::env::var("AGENTHUB_PUBLIC_BASE_URL").ok();
    let stored_url = read_stored_server_url(&user_data_dir);
    let startup_target = resolve_startup_console_target(
        &argv,
        env_desktop.as_deref(),
        env_public.as_deref(),
        stored_url.as_deref(),
    );

    let mut initial_state = DesktopState::new(
        user_data_dir.clone(),
        argv.clone(),
        env_desktop,
        env_public,
        loopback_setup_port,
        designated_setup_url,
        startup_target.console_url.clone(),
        startup_target.source.as_str().to_string(),
        startup_target.locked,
        selftest_enabled,
    );

    selftest::configure_initial_fault_hooks_for_scenario(
        &mut initial_state,
        selftest_scenario.as_deref(),
    );

    let initial_about_blank_for_3step =
        selftest_scenario.as_deref() == Some("full-ipc-and-lifecycle-matrix");

    let invoke_script = build_invoke_system_script(selftest_enabled);
    let desktop_state = Arc::new(Mutex::new(initial_state));
    let destroyed_tracker = Arc::new(DestroyedTracker::default());
    let audit_ledger = Arc::new(AuditLedger::default());
    let (si_guard, si_listener) = single_instance_pair;
    let si_guard_arc = Arc::new(si_guard);

    let app = tauri::Builder::default()
        .invoke_system(invoke_script)
        .manage(desktop_state.clone())
        .manage(destroyed_tracker)
        .manage(audit_ledger)
        .manage(selftest_bus)
        .manage(si_guard_arc.clone())
        .manage(selftest::SelftestRuntimeConfig {
            scenario: selftest_scenario.clone(),
            report_path: selftest_report.clone(),
            target_origin: selftest_target_origin,
            build_mode: current_build_mode().to_string(),
        })
        .invoke_handler(tauri::generate_handler![
            get_config,
            save_server_url,
            clear_server_url,
            show_main,
            show_island,
            open_external_console,
            ipc_transport_ping,
        ])
        .setup(move |app| {
            let handle = app.handle().clone();
            spawn_single_instance_listener(
                handle.clone(),
                si_listener,
                si_guard_arc.stop_flag.clone(),
            );
            setup_tray_and_menus(&handle);

            // Initial window creation for `committed_seq = 1`
            let startup_console = startup_target.console_url.clone();
            {
                let mut guard = desktop_state.lock().unwrap();
                if startup_console.is_some() {
                    guard.active_console_epoch = Some(1);
                } else {
                    guard.active_setup_epoch = Some(1);
                    guard.active_setup_label = Some("setup-ep-1".to_string());
                }
            }

            let boot_handle = handle.clone();
            let scenario_clone = selftest_scenario.clone();
            tauri::async_runtime::spawn(async move {
                // Allow event loop Ready turn to finish pumping initial OS events before first CreateWindow
                tokio::time::sleep(Duration::from_millis(25)).await;
                #[cfg(target_os = "macos")]
                {
                    let _ = boot_handle.show();
                }
                if let Some(origin) = startup_console {
                    match build_console_window_with_recovery(
                        &boot_handle,
                        1,
                        &origin,
                        ConsoleView::Main,
                        "InitialBootConsole",
                    )
                    .await
                    {
                        Ok(win) => {
                            let _ = win.show();
                            let _ = win.set_focus();
                        }
                        Err(err) => {
                            eprintln!("[boot] InitialBootConsole error: {err}");
                        }
                    }
                } else {
                    match build_setup_window_with_recovery(
                        &boot_handle,
                        1,
                        initial_about_blank_for_3step,
                        "InitialBootSetup",
                    )
                    .await
                    {
                        Ok(win) => {
                            let _ = win.show();
                            let _ = win.set_focus();
                        }
                        Err(err) => {
                            eprintln!("[boot] InitialBootSetup error: {err}");
                        }
                    }
                }

                if let Some(scenario) = scenario_clone {
                    selftest::run_selftest_scenario(boot_handle, scenario).await;
                }
            });

            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building AgentHub Tauri application");

    app.run(|app_handle, event| {
        if let tauri::RunEvent::ExitRequested { api, code, .. } = event {
            // Keep tray app alive when windows close unless quitting or explicit exit code (restart / exit(0) / exit(1))!
            if code.is_none() {
                let is_quitting = {
                    let state = app_handle.state::<Arc<Mutex<DesktopState>>>();
                    let guard = state.lock().unwrap();
                    guard.is_quitting
                };
                if !is_quitting {
                    api.prevent_exit();
                }
            }
        }
    });
}
