use std::fs;
use std::io::{Read, Write};
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use tauri::{AppHandle, Manager, Wry};
use url::Url;

use crate::config::{
    desktop_config_path, read_restart_once_lock, read_stored_server_url, stage_temp_server_url,
    commit_staged_server_url, RestartOnceLockRecord,
};
use crate::state::{
    current_build_mode, AuditLedger, CloseTestMode, DesiredVisibleRole, DesktopState,
    IpcAuditRecord,
};
use crate::updater::{
    check_for_desktop_update, download_verified_desktop_package, DesktopUpdateCheckResult,
    DesktopUpdatePackage, MAX_DESKTOP_PACKAGE_BYTES,
};
use crate::{
    is_physically_destroyed, trigger_tray_reopen_setup, SelftestEventBus, SingleInstanceGuard,
};

#[derive(Clone)]
pub struct SelftestRuntimeConfig {
    pub scenario: Option<String>,
    pub report_path: Option<PathBuf>,
    pub target_origin: Option<String>,
    pub build_mode: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PreRestartCheckpoint {
    pub scenario: String,
    pub old_pid: u32,
    pub transition_kind: String,
    pub committed_seq: u64,
    pub reason: String,
    pub created_at_ms: u128,
}

static REQ_COUNTER: AtomicU64 = AtomicU64::new(1);

fn next_event_id(prefix: &str) -> String {
    let n = REQ_COUNTER.fetch_add(1, Ordering::SeqCst);
    format!("{prefix}-{}-{n}", std::process::id())
}

fn prerestart_checkpoint_path(user_data_dir: &Path) -> PathBuf {
    user_data_dir.join("selftest-pre-restart.json")
}

pub fn configure_initial_fault_hooks_for_scenario(
    state: &mut DesktopState,
    scenario: Option<&str>,
) {
    let Some(sc) = scenario else {
        return;
    };
    let has_restart_lock = read_restart_once_lock(&state.user_data_dir).is_some();
    match sc {
        "window-build-transient" => {
            if !has_restart_lock {
                // Fail initial attempt + 100ms retry (2 attempts total) on first process; succeed after restart!
                state.inject_window_build_failures_remaining = 2;
            }
        }
        "window-build-persistent" => {
            // Fail across both first process and restarted process -> triggers bounded `app.exit(1)`!
            state.inject_window_build_failures_remaining = 10;
        }
        _ => {}
    }
}

pub fn write_prerestart_checkpoint_if_needed(
    app: &AppHandle<Wry>,
    record: &RestartOnceLockRecord,
    _stage_note: &str,
) {
    let Some(cfg) = app.try_state::<SelftestRuntimeConfig>() else {
        return;
    };
    let Some(ref scenario) = cfg.scenario else {
        return;
    };
    let user_data_dir = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let guard = state.lock().unwrap();
        guard.user_data_dir.clone()
    };
    let cp = PreRestartCheckpoint {
        scenario: scenario.clone(),
        old_pid: record.old_pid,
        transition_kind: record.transition_kind.clone(),
        committed_seq: record.committed_seq,
        reason: record.reason.clone(),
        created_at_ms: record.created_at_ms,
    };
    if let Ok(json) = serde_json::to_string_pretty(&cp) {
        let _ = fs::write(prerestart_checkpoint_path(&user_data_dir), json.as_bytes());
    }
}

pub fn finalize_persistent_failure_report_if_needed(
    app: &AppHandle<Wry>,
    reason: &str,
    transition_kind: &str,
    committed_seq: u64,
) {
    let Some(cfg) = app.try_state::<SelftestRuntimeConfig>() else {
        return;
    };
    let Some(ref report_path) = cfg.report_path else {
        return;
    };
    let user_data_dir = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let guard = state.lock().unwrap();
        guard.user_data_dir.clone()
    };
    let pre = fs::read_to_string(prerestart_checkpoint_path(&user_data_dir))
        .ok()
        .and_then(|s| serde_json::from_str::<PreRestartCheckpoint>(&s).ok());
    let old_pid_absent = pre
        .as_ref()
        .map(|p| wait_until_pid_absent_sync(p.old_pid, 5_000))
        .unwrap_or(true);

    let report = serde_json::json!({
        "scenario": cfg.scenario,
        "buildMode": cfg.build_mode,
        "status": "failed-persistent-exit",
        "exitCodeExpected": 1,
        "currentPid": std::process::id(),
        "preRestart": pre,
        "oldPidAbsent": old_pid_absent,
        "transitionKind": transition_kind,
        "committedSeq": committed_seq,
        "reason": reason,
        "storedServerUrlOnDisk": read_stored_server_url(&user_data_dir),
    });
    if let Some(parent) = report_path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    if let Ok(text) = serde_json::to_string_pretty(&report) {
        let _ = fs::write(report_path, text.as_bytes());
    }
}

fn is_pid_alive_once(pid: u32) -> bool {
    if pid == std::process::id() {
        return true;
    }
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x08000000;
        let out = Command::new("tasklist")
            .args(["/FI", &format!("PID eq {pid}"), "/NH", "/FO", "CSV"])
            .creation_flags(CREATE_NO_WINDOW)
            .output();
        if let Ok(output) = out {
            let text = String::from_utf8_lossy(&output.stdout);
            return text.contains(&format!("\"{pid}\""));
        }
        false
    }
    #[cfg(not(target_os = "windows"))]
    {
        Command::new("kill")
            .args(["-0", &pid.to_string()])
            .status()
            .map(|s| s.success())
            .unwrap_or(false)
    }
}

fn wait_until_pid_absent_sync(pid: u32, timeout_ms: u64) -> bool {
    let started = Instant::now();
    while started.elapsed().as_millis() < timeout_ms as u128 {
        if !is_pid_alive_once(pid) {
            return true;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    !is_pid_alive_once(pid)
}

async fn wait_until_pid_absent_async(pid: u32, timeout_ms: u64) -> bool {
    let started = Instant::now();
    while started.elapsed().as_millis() < timeout_ms as u128 {
        if !is_pid_alive_once(pid) {
            return true;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    !is_pid_alive_once(pid)
}

struct LocalTestServer {
    pub origin: String,
}

fn spawn_mock_agenthub_server(tag: &'static str) -> LocalTestServer {
    let listener = TcpListener::bind(("127.0.0.1", 0)).expect("bind mock agenthub server");
    let port = listener.local_addr().unwrap().port();
    let origin = format!("http://127.0.0.1:{port}");

    let valid_pkg_bytes = format!("AgentHub-1.4.2-{tag}-verified-binary-payload").into_bytes();
    let mut sha = Sha256::new();
    sha.update(&valid_pkg_bytes);
    let valid_pkg_sha = hex::encode(sha.finalize());
    let valid_pkg_len = valid_pkg_bytes.len();

    std::thread::spawn(move || {
        for mut stream in listener.incoming().flatten() {
            let pkg_bytes = valid_pkg_bytes.clone();
            let pkg_sha = valid_pkg_sha.clone();
            std::thread::spawn(move || {
                let _ = stream.set_read_timeout(Some(Duration::from_secs(3)));
                let mut buf = [0u8; 4096];
                let n = stream.read(&mut buf).unwrap_or(0);
                if n == 0 {
                    return;
                }
                let req = String::from_utf8_lossy(&buf[..n]);
                let first = req.lines().next().unwrap_or("");
                let raw_path = first.split_whitespace().nth(1).unwrap_or("/");
                let path = raw_path.split('?').next().unwrap_or("/");

                if path == "/healthz" {
                    let body = r#"{"ok":true,"status":"healthy"}"#;
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nAccess-Control-Allow-Origin: *\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    );
                    let _ = stream.write_all(resp.as_bytes());
                } else if path == "/__iframe_probe" {
                    let body = crate::iframe_probe_html();
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nAccess-Control-Allow-Origin: *\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    );
                    let _ = stream.write_all(resp.as_bytes());
                } else if path == "/downloads/desktop/desktop-updates-manifest.json" {
                    let manifest = serde_json::json!({
                        "version": "1.4.2",
                        "tag": "v1.4.2",
                        "packages": {
                            "win-x64": {
                                "filename": "AgentHub-1.4.2-x64.exe",
                                "sha256": pkg_sha,
                                "size": valid_pkg_len,
                            },
                            "macos-arm64": {
                                "filename": "AgentHub-1.4.2-macos-arm64.dmg",
                                "sha256": pkg_sha,
                                "size": valid_pkg_len,
                            },
                            "macos-x64": {
                                "filename": "AgentHub-1.4.2-macos-x64.zip",
                                "sha256": pkg_sha,
                                "size": valid_pkg_len,
                            }
                        }
                    })
                    .to_string();
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        manifest.len(),
                        manifest
                    );
                    let _ = stream.write_all(resp.as_bytes());
                } else if path == "/downloads/desktop/AgentHub-1.4.2-x64.exe"
                    || path == "/downloads/desktop/AgentHub-1.4.2-macos-arm64.dmg"
                {
                    let header = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                        pkg_bytes.len()
                    );
                    let _ = stream.write_all(header.as_bytes());
                    let _ = stream.write_all(&pkg_bytes);
                } else if path == "/downloads/desktop/redirect-pkg" {
                    let resp = "HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1/\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
                    let _ = stream.write_all(resp.as_bytes());
                } else if path == "/downloads/desktop/runaway-pkg" {
                    let header = "HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nConnection: close\r\n\r\n";
                    let _ = stream.write_all(header.as_bytes());
                    let chunk = [0x41u8; 1024];
                    for _ in 0..64 {
                        if stream.write_all(&chunk).is_err() {
                            break;
                        }
                    }
                } else if path == "/downloads/desktop/truncated-pkg" {
                    let short = &pkg_bytes[..8];
                    let header = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                        short.len()
                    );
                    let _ = stream.write_all(header.as_bytes());
                    let _ = stream.write_all(short);
                } else if path == "/downloads/desktop/tampered-pkg" {
                    let mut bad = pkg_bytes.clone();
                    bad[0] ^= 0xff;
                    let header = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                        bad.len()
                    );
                    let _ = stream.write_all(header.as_bytes());
                    let _ = stream.write_all(&bad);
                } else {
                    let html = format!(
                        r#"<!doctype html><html><head><meta charset="utf-8"><title>Console {tag}</title></head><body><div id="console-root" data-server="{tag}" data-path="{raw_path}">AgentHub Console {tag}</div></body></html>"#
                    );
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nAccess-Control-Allow-Origin: *\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        html.len(),
                        html
                    );
                    let _ = stream.write_all(resp.as_bytes());
                }
            });
        }
    });

    LocalTestServer { origin }
}

async fn wait_for_webview_bridge_ready(
    app: &AppHandle<Wry>,
    label: &str,
    control_port: u16,
    require_bridge: bool,
    expected_href: Option<&str>,
    timeout_ms: u64,
) -> Result<String, String> {
    let bus = app.state::<Arc<SelftestEventBus>>();
    let started = Instant::now();
    let expected_href_json = serde_json::to_string(&expected_href).unwrap_or_else(|_| "null".to_string());
    while started.elapsed().as_millis() < timeout_ms as u128 {
        if let Some(win) = app.get_webview_window(label) {
            let ev_id = next_event_id("ready");
            let rx = bus.register_waiter(&ev_id);
            let req_bridge_js = if require_bridge { "true" } else { "false" };
            let js = format!(
                r#";(function() {{
                  try {{
                    const curHref = String(window.location.href);
                    const expHref = {expected_href_json};
                    const hrefOk = (expHref === null ? (!{req_bridge_js} || curHref !== 'about:blank') : curHref === expHref);
                    const bridgeOk = !{req_bridge_js} || Boolean(window.__AGENTHUB_SELFTEST_BRIDGE__);
                    const docOk = document && (document.readyState === 'complete' || (!{req_bridge_js} && document.readyState === 'interactive'));
                    if (hrefOk && bridgeOk && docOk) {{
                      const msg = JSON.stringify({{ eventId: '{ev_id}', payload: {{ href: curHref, hasBridge: Boolean(window.__AGENTHUB_SELFTEST_BRIDGE__) }} }});
                      try {{ document.title = '__AGENTHUB_EV__:' + msg; }} catch (_t) {{}}
                      try {{
                        const img = new Image();
                        img.src = 'http://127.0.0.1:{control_port}/__selftest_event_get?d=' + encodeURIComponent(msg);
                        window.__ah_ev_img = img;
                      }} catch (_i) {{}}
                      try {{
                        fetch('http://127.0.0.1:{control_port}/__selftest_event', {{
                          method: 'POST',
                          mode: 'no-cors',
                          body: msg
                        }}).catch(function() {{}});
                      }} catch (_f) {{}}
                    }}
                  }} catch (_e) {{}}
                }})();"#
            );
            let _ = win.eval(js);
            if let Ok(Ok(val)) = tokio::time::timeout(Duration::from_millis(120), rx).await {
                if let Some(href) = val.get("href").and_then(|v| v.as_str()) {
                    return Ok(href.to_string());
                }
            }
        }
        tokio::time::sleep(Duration::from_millis(30)).await;
    }
    Err(format!(
        "Timed out waiting for WebView {label} bridge readiness (require_bridge={require_bridge}, expected_href={expected_href:?})"
    ))
}

async fn eval_async_in_window(
    app: &AppHandle<Wry>,
    label: &str,
    control_port: u16,
    async_body_js: &str,
    timeout_ms: u64,
) -> Result<serde_json::Value, String> {
    let win = app
        .get_webview_window(label)
        .ok_or_else(|| format!("Window {label} does not exist"))?;
    let bus = app.state::<Arc<SelftestEventBus>>();
    let ev_id = next_event_id("eval");
    let rx = bus.register_waiter(&ev_id);
    let wrapped = format!(
        r#";(async function() {{
          let payload;
          try {{
            payload = await (async function() {{ {async_body_js} }})();
          }} catch (err) {{
            payload = {{ __evalException: String(err && err.message ? err.message : err) }};
          }}
          const msg = JSON.stringify({{ eventId: '{ev_id}', payload: payload }});
          try {{ document.title = '__AGENTHUB_EV__:' + msg; }} catch (_t) {{}}
          if (msg.length < 16384) {{
            try {{
              const img = new Image();
              img.src = 'http://127.0.0.1:{control_port}/__selftest_event_get?d=' + encodeURIComponent(msg);
              window.__ah_ev_img = img;
            }} catch (_i) {{}}
          }}
          try {{
            await fetch('http://127.0.0.1:{control_port}/__selftest_event', {{
              method: 'POST',
              mode: 'no-cors',
              body: msg
            }});
          }} catch (_e) {{}}
        }})();"#
    );
    win.eval(wrapped).map_err(|e| e.to_string())?;
    tokio::time::timeout(Duration::from_millis(timeout_ms), rx)
        .await
        .map_err(|_| format!("Timed out awaiting eval result {ev_id} on {label}"))?
        .map_err(|e| e.to_string())
}

struct InvokeProbeSpec<'a> {
    req_id: &'a str,
    window_label: &'a str,
    transport: &'a str,
    command: &'a str,
    args_json: serde_json::Value,
    override_key: Option<&'a str>,
}

async fn execute_top_frame_ipc_probe(
    app: &AppHandle<Wry>,
    control_port: u16,
    spec: InvokeProbeSpec<'_>,
) -> Result<(IpcAuditRecord, serde_json::Value, u32), String> {
    let ipc_timeout_ms: u64 = if spec.override_key.is_some() { 650 } else { 12_000 };
    let spec_json = serde_json::json!({
        "reqId": spec.req_id,
        "transport": spec.transport,
        "command": spec.command,
        "args": spec.args_json,
        "overrideKey": spec.override_key,
        "timeoutMs": ipc_timeout_ms,
    });
    let js = format!(
        r#"const hrefBefore = String(window.location.href);
           const originBefore = String(window.location.origin);
           if (!window.__AGENTHUB_SELFTEST_BRIDGE__) {{
             return {{
               hrefBefore: hrefBefore,
               originBefore: originBefore,
               reqId: '{req_id}',
               outcome: 'rejected',
               timedOut: false,
               errorString: 'AGENTHUB_BRIDGE_ABSENT: bridge absent on ' + hrefBefore,
               value: null
             }};
           }}
           const res = await window.__AGENTHUB_SELFTEST_BRIDGE__.invokeWithTransport({spec_json});
           return Object.assign({{ hrefBefore: hrefBefore, originBefore: originBefore }}, res);"#,
        req_id = spec.req_id
    );
    let raw = eval_async_in_window(app, spec.window_label, control_port, &js, 18_000).await?;

    // Allow host observation write to settle if async command just resolved
    tokio::time::sleep(Duration::from_millis(15)).await;

    let ledger = app.state::<Arc<AuditLedger>>();
    let host_obs = ledger.get_host_observation(spec.req_id);
    let configured_now = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let guard = state.lock().unwrap();
        guard.console_url.clone()
    };

    let build_mode = current_build_mode().to_string();
    let href_before = raw
        .get("hrefBefore")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let origin_before = raw
        .get("originBefore")
        .and_then(|v| v.as_str())
        .unwrap_or("null")
        .to_string();
    let js_outcome = raw
        .get("outcome")
        .and_then(|v| v.as_str())
        .unwrap_or("rejected")
        .to_string();
    let js_err = raw
        .get("errorString")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string());
    let timed_out = raw
        .get("timedOut")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let js_val = raw
        .get("value")
        .cloned()
        .unwrap_or(serde_json::Value::Null);

    let (record, target_commits) = if let Some(obs) = host_obs {
        (
            IpcAuditRecord {
                req_id: spec.req_id.to_string(),
                build_mode,
                transport: spec.transport.to_string(),
                sender_frame_identity: format!("top:{}", spec.window_label),
                observed_receiver_delivered: true,
                observed_receiver_url: obs.observed_receiver_url,
                authoritative_decision_input: obs.authoritative_decision_input,
                decision_layer: obs.decision_layer,
                window_label: spec.window_label.to_string(),
                command: spec.command.to_string(),
                configured_origin: obs.configured_origin,
                outcome: obs.outcome,
                error_string: obs.error_string.or(js_err),
                side_effects_observed: obs.side_effects_observed,
            },
            obs.target_config_commits,
        )
    } else {
        let err_str = js_err.clone().unwrap_or_default();
        let (delivered, auth_input, layer) = if spec.override_key.is_some()
            && (timed_out || err_str.contains("AGENTHUB_CUSTOM_PROTOCOL_FETCH_ERROR"))
        {
            (true, "invoke_key".to_string(), "invoke-key-rejected")
        } else if err_str.contains("not allowed by ACL") || err_str.contains("not allowed on") {
            let input = if spec.transport == "custom-protocol" {
                format!("{origin_before}/")
            } else {
                href_before.clone()
            };
            (true, input, "framework-acl")
        } else if err_str.starts_with("AGENTHUB_SENDER_INIT_GUARD:") {
            (false, "window===window.top".to_string(), "sender-init-guard")
        } else if err_str.starts_with("AGENTHUB_BRIDGE_ABSENT:") {
            (false, "window.ipc".to_string(), "bridge-absent")
        } else {
            (false, href_before.clone(), "bridge-absent")
        };

        (
            IpcAuditRecord {
                req_id: spec.req_id.to_string(),
                build_mode,
                transport: spec.transport.to_string(),
                sender_frame_identity: format!("top:{}", spec.window_label),
                observed_receiver_delivered: delivered,
                observed_receiver_url: if delivered { Some(href_before) } else { None },
                authoritative_decision_input: auth_input,
                decision_layer: layer.to_string(),
                window_label: spec.window_label.to_string(),
                command: spec.command.to_string(),
                configured_origin: configured_now,
                outcome: js_outcome,
                error_string: js_err,
                side_effects_observed: 0,
            },
            0,
        )
    };

    Ok((record, js_val, target_commits))
}

async fn execute_child_iframe_probe(
    app: &AppHandle<Wry>,
    control_port: u16,
    window_label: &str,
    req_id: &str,
    iframe_url: &str,
    transport: &str,
    command: &str,
    include_runtime_key: bool,
) -> Result<IpcAuditRecord, String> {
    let spec_json = serde_json::json!({
        "reqId": req_id,
        "iframeUrl": iframe_url,
        "transport": transport,
        "command": command,
        "includeRuntimeKey": include_runtime_key,
        "timeoutMs": 650,
    });
    let js = format!("return await window.__AGENTHUB_SELFTEST_BRIDGE__.probeChildIframe({spec_json});");
    let raw = eval_async_in_window(app, window_label, control_port, &js, 12_000).await?;

    let configured_now = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let guard = state.lock().unwrap();
        guard.console_url.clone()
    };
    let delivered = raw
        .get("observedReceiverDelivered")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let layer = raw
        .get("decisionLayer")
        .and_then(|v| v.as_str())
        .unwrap_or("bridge-absent")
        .to_string();
    let outcome = raw
        .get("outcome")
        .and_then(|v| v.as_str())
        .unwrap_or("rejected")
        .to_string();
    let err_str = raw
        .get("errorString")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string());
    let origin_sent = raw
        .get("originSent")
        .and_then(|v| v.as_str())
        .map(|s| format!("{s}/"))
        .unwrap_or_else(|| iframe_url.to_string());

    Ok(IpcAuditRecord {
        req_id: req_id.to_string(),
        build_mode: current_build_mode().to_string(),
        transport: transport.to_string(),
        sender_frame_identity: format!("iframe:{iframe_url}@parent:{window_label}"),
        observed_receiver_delivered: delivered,
        observed_receiver_url: if delivered {
            Some(origin_sent.clone())
        } else {
            None
        },
        authoritative_decision_input: origin_sent,
        decision_layer: layer,
        window_label: window_label.to_string(),
        command: command.to_string(),
        configured_origin: configured_now,
        outcome,
        error_string: err_str,
        side_effects_observed: 0,
    })
}

fn write_report_and_exit(app: &AppHandle<Wry>, report: &serde_json::Value, exit_code: i32) {
    if let Some(cfg) = app.try_state::<SelftestRuntimeConfig>() {
        if let Some(ref path) = cfg.report_path {
            if let Some(parent) = path.parent() {
                let _ = fs::create_dir_all(parent);
            }
            if let Ok(text) = serde_json::to_string_pretty(report) {
                let _ = fs::write(path, text.as_bytes());
            }
        }
    }
    {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        guard.is_quitting = true;
    }
    if let Some(si) = app.try_state::<Arc<SingleInstanceGuard>>() {
        si.release();
    }
    app.exit(exit_code);
}

pub async fn run_selftest_scenario(app: AppHandle<Wry>, scenario: String) {
    let result = match scenario.as_str() {
        "full-ipc-and-lifecycle-matrix" => run_full_matrix(&app).await,
        "supersession-save-then-tray" => run_supersession_save_then_tray(&app).await,
        "supersession-clear-then-save" => run_supersession_clear_then_save(&app).await,
        "restart-transient-T-Save" => run_restart_scenario(&app, "T-Save", false).await,
        "restart-persistent-T-Save" => run_restart_scenario(&app, "T-Save", true).await,
        "restart-transient-T-TrayReopen" => run_restart_scenario(&app, "T-TrayReopen", false).await,
        "restart-persistent-T-TrayReopen" => run_restart_scenario(&app, "T-TrayReopen", true).await,
        "restart-transient-T-SetupClear" => run_restart_scenario(&app, "T-SetupClear", false).await,
        "restart-persistent-T-SetupClear" => run_restart_scenario(&app, "T-SetupClear", true).await,
        "window-build-transient" => run_window_build_recovery_check(&app).await,
        "window-build-persistent" => {
            // Should already have escalated during initial boot!
            Err("window-build-persistent unexpectedly reached post-boot".to_string())
        }
        other => Err(format!("Unknown self-test scenario: {other}")),
    };

    match result {
        Ok(report) => write_report_and_exit(&app, &report, 0),
        Err(err) => {
            let fail_report = serde_json::json!({
                "scenario": scenario,
                "status": "error",
                "error": err,
                "pid": std::process::id(),
            });
            write_report_and_exit(&app, &fail_report, 2);
        }
    }
}

async fn wait_for_active_window_ready(
    app: &AppHandle<Wry>,
    expected_label: &str,
    control_port: u16,
) -> Result<String, String> {
    let started = Instant::now();
    while started.elapsed().as_millis() < 25_000 {
        if app.get_webview_window(expected_label).is_some() {
            return wait_for_webview_bridge_ready(
                app,
                expected_label,
                control_port,
                true,
                None,
                20_000,
            )
            .await;
        }
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
    let existing: Vec<String> = app.webview_windows().keys().cloned().collect();
    Err(format!("Window {expected_label} never appeared (existing={existing:?})"))
}

async fn wait_for_about_blank_window_ready(
    app: &AppHandle<Wry>,
    expected_label: &str,
    control_port: u16,
) -> Result<String, String> {
    let started = Instant::now();
    while started.elapsed().as_millis() < 25_000 {
        if app.get_webview_window(expected_label).is_some() {
            return wait_for_webview_bridge_ready(
                app,
                expected_label,
                control_port,
                false,
                Some("about:blank"),
                15_000,
            )
            .await;
        }
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
    Err(format!("Window {expected_label} (about:blank) never appeared"))
}

async fn wait_until_destroyed(app: &AppHandle<Wry>, label: &str, timeout_ms: u64) -> Result<(), String> {
    let started = Instant::now();
    while started.elapsed().as_millis() < timeout_ms as u128 {
        if is_physically_destroyed(app, label) {
            return Ok(());
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    Err(format!("Window {label} was not physically destroyed within {timeout_ms}ms"))
}

fn assert_expected_acl_error_in_release(cmd: &str, rec: &IpcAuditRecord) -> Result<(), String> {
    if rec.decision_layer != "framework-acl" {
        return Err(format!(
            "Expected framework-acl for {}, got {} ({:?})",
            rec.req_id, rec.decision_layer, rec.error_string
        ));
    }
    if rec.side_effects_observed != 0 {
        return Err(format!("Expected 0 side effects for {}", rec.req_id));
    }
    if rec.build_mode == "release" {
        let expected = format!("Command {cmd} not allowed by ACL");
        if rec.error_string.as_deref() != Some(expected.as_str()) {
            return Err(format!(
                "Release ACL literal mismatch for {}: expected {:?}, got {:?}",
                rec.req_id, expected, rec.error_string
            ));
        }
    }
    Ok(())
}

async fn run_full_matrix(app: &AppHandle<Wry>) -> Result<serde_json::Value, String> {
    let srv_o1 = spawn_mock_agenthub_server("O1");
    let srv_o2 = spawn_mock_agenthub_server("O2");
    let srv_foreign = spawn_mock_agenthub_server("FOREIGN");

    let (control_port, designated_setup_url, user_data_dir) = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let guard = state.lock().unwrap();
        (
            guard.loopback_setup_port,
            guard.designated_setup_url.clone(),
            guard.user_data_dir.clone(),
        )
    };

    let mut records: Vec<IpcAuditRecord> = Vec::new();
    let mut three_step_summary = Vec::new();

    // =========================================================================
    // 1. Same-epoch 3-step sequence on `setup-ep-1` (starting at `about:blank`)
    //    + Positive prerequisite + Cross-role & Custom-protocol ACL + Iframe
    // =========================================================================
    wait_for_about_blank_window_ready(app, "setup-ep-1", control_port).await?;

    // Step 1 of 3-step sequence: early call on initial `about:blank` -> rejected 0/0!
    let (step1_rec, _, step1_commits) = execute_top_frame_ipc_probe(
        app,
        control_port,
        InvokeProbeSpec {
            req_id: "seq3-step1-about-blank",
            window_label: "setup-ep-1",
            transport: "postMessage",
            command: "save_server_url",
            args_json: serde_json::json!({ "value": srv_o1.origin }),
            override_key: None,
        },
    )
    .await?;
    if step1_rec.outcome != "rejected" || step1_commits != 0 || step1_rec.side_effects_observed != 0
    {
        return Err(format!("3-step Step 1 failed: {step1_rec:?}"));
    }
    three_step_summary.push(serde_json::json!({
        "step": 1,
        "reqId": step1_rec.req_id,
        "decisionLayer": step1_rec.decision_layer,
        "outcome": step1_rec.outcome,
        "targetConfigCommits": step1_commits,
        "sideEffectsObserved": step1_rec.side_effects_observed,
    }));
    records.push(step1_rec);

    // Navigate `setup-ep-1` to exact `designatedSetupUrl`
    if let Some(win) = app.get_webview_window("setup-ep-1") {
        win.navigate(Url::parse(&designated_setup_url).unwrap())
            .map_err(|e| e.to_string())?;
    }
    let loaded_href = wait_for_webview_bridge_ready(
        app,
        "setup-ep-1",
        control_port,
        true,
        Some(&designated_setup_url),
        15_000,
    )
    .await?;
    if loaded_href != designated_setup_url {
        return Err(format!("Expected setup-ep-1 at {designated_setup_url}, got {loaded_href}"));
    }

    // Step 2 of 3-step sequence: `ipc_transport_ping` on `designatedSetupUrl` -> "handler-admitted" 0/0!
    let (step2_rec, _, step2_commits) = execute_top_frame_ipc_probe(
        app,
        control_port,
        InvokeProbeSpec {
            req_id: "seq3-step2-setup-ping",
            window_label: "setup-ep-1",
            transport: "postMessage",
            command: "ipc_transport_ping",
            args_json: serde_json::json!({}),
            override_key: None,
        },
    )
    .await?;
    if step2_rec.decision_layer != "handler-admitted"
        || step2_rec.outcome != "ok"
        || step2_commits != 0
        || step2_rec.side_effects_observed != 0
    {
        return Err(format!("3-step Step 2 failed: {step2_rec:?}"));
    }
    three_step_summary.push(serde_json::json!({
        "step": 2,
        "reqId": step2_rec.req_id,
        "decisionLayer": step2_rec.decision_layer,
        "outcome": step2_rec.outcome,
        "targetConfigCommits": step2_commits,
        "sideEffectsObserved": step2_rec.side_effects_observed,
    }));
    records.push(step2_rec);

    // Positive Setup `get_config` on `postMessage`
    let (get_cfg_rec, get_cfg_val, _) = execute_top_frame_ipc_probe(
        app,
        control_port,
        InvokeProbeSpec {
            req_id: "pos-setup-get-config",
            window_label: "setup-ep-1",
            transport: "postMessage",
            command: "get_config",
            args_json: serde_json::json!({}),
            override_key: None,
        },
    )
    .await?;
    if get_cfg_rec.decision_layer != "handler-admitted"
        || get_cfg_val.get("requiresSetup").and_then(|v| v.as_bool()) != Some(true)
    {
        return Err(format!("Setup get_config failed: {get_cfg_rec:?} {get_cfg_val}"));
    }
    records.push(get_cfg_rec);

    // Cross-role negative from Setup via `postMessage` (3 Console-only commands -> "framework-acl")
    for cmd in ["show_main", "show_island", "open_external_console"] {
        let req_id = format!("neg-setup-crossrole-{cmd}");
        let (rec, _, _) = execute_top_frame_ipc_probe(
            app,
            control_port,
            InvokeProbeSpec {
                req_id: &req_id,
                window_label: "setup-ep-1",
                transport: "postMessage",
                command: cmd,
                args_json: serde_json::json!({}),
                override_key: None,
            },
        )
        .await?;
        assert_expected_acl_error_in_release(cmd, &rec)?;
        records.push(rec);
    }

    // Wrong-transport negative on Setup via `custom-protocol` (`Origin` root "/" -> "framework-acl")
    for cmd in [
        "get_config",
        "save_server_url",
        "clear_server_url",
        "ipc_transport_ping",
    ] {
        let req_id = format!("neg-setup-customproto-{cmd}");
        let (rec, _, _) = execute_top_frame_ipc_probe(
            app,
            control_port,
            InvokeProbeSpec {
                req_id: &req_id,
                window_label: "setup-ep-1",
                transport: "custom-protocol",
                command: cmd,
                args_json: serde_json::json!({ "value": srv_o1.origin }),
                override_key: None,
            },
        )
        .await?;
        assert_expected_acl_error_in_release(cmd, &rec)?;
        records.push(rec);
    }

    // Invalid Invoke-Key negative on Setup across both transports -> "invoke-key-rejected"
    for transport in ["postMessage", "custom-protocol"] {
        let req_id = format!("neg-setup-badkey-{transport}");
        let (rec, _, _) = execute_top_frame_ipc_probe(
            app,
            control_port,
            InvokeProbeSpec {
                req_id: &req_id,
                window_label: "setup-ep-1",
                transport,
                command: "ipc_transport_ping",
                args_json: serde_json::json!({}),
                override_key: Some("forged-invalid-invoke-key-999"),
            },
        )
        .await?;
        if rec.decision_layer != "invoke-key-rejected" || rec.side_effects_observed != 0 {
            return Err(format!("Expected invoke-key-rejected, got {rec:?}"));
        }
        records.push(rec);
    }

    // Child `<iframe>` probes on Setup across both transports (unassisted & key-assisted defense-in-depth)
    let setup_iframe_url = format!("{}/__iframe_probe", srv_foreign.origin);
    for (transport, with_key, suffix) in [
        ("postMessage", false, "pm-nokey"),
        ("custom-protocol", false, "cp-nokey"),
        ("custom-protocol", true, "cp-withkey"),
    ] {
        let req_id = format!("neg-setup-iframe-{suffix}");
        let rec = execute_child_iframe_probe(
            app,
            control_port,
            "setup-ep-1",
            &req_id,
            &setup_iframe_url,
            transport,
            "get_config",
            with_key,
        )
        .await?;
        if rec.side_effects_observed != 0 {
            return Err(format!("Iframe side effects non-zero: {rec:?}"));
        }
        if !with_key && rec.observed_receiver_delivered {
            return Err(format!("Unassisted iframe unexpectedly delivered: {rec:?}"));
        }
        if with_key && rec.observed_receiver_delivered {
            assert_expected_acl_error_in_release("get_config", &rec)?;
        }
        records.push(rec);
    }

    // Step 3 of 3-step sequence: `save_server_url(O_1)` on `setup-ep-1` -> "handler-admitted" 1/1!
    let (step3_rec, step3_val, step3_commits) = execute_top_frame_ipc_probe(
        app,
        control_port,
        InvokeProbeSpec {
            req_id: "seq3-step3-setup-save",
            window_label: "setup-ep-1",
            transport: "postMessage",
            command: "save_server_url",
            args_json: serde_json::json!({ "value": srv_o1.origin }),
            override_key: None,
        },
    )
    .await?;
    if step3_rec.decision_layer != "handler-admitted"
        || step3_rec.outcome != "ok"
        || step3_val.get("ok").and_then(|v| v.as_bool()) != Some(true)
        || step3_commits != 1
        || step3_rec.side_effects_observed != 1
    {
        return Err(format!("3-step Step 3 failed: {step3_rec:?} {step3_val}"));
    }
    three_step_summary.push(serde_json::json!({
        "step": 3,
        "reqId": step3_rec.req_id,
        "decisionLayer": step3_rec.decision_layer,
        "outcome": step3_rec.outcome,
        "targetConfigCommits": step3_commits,
        "sideEffectsObserved": step3_rec.side_effects_observed,
    }));
    records.push(step3_rec);

    // Wait for `main-ep-2` ready and `setup-ep-1` physically destroyed (Stage C1 clean close)
    wait_for_active_window_ready(app, "main-ep-2", control_port).await?;
    wait_until_destroyed(app, "setup-ep-1", 3_000).await?;

    // =========================================================================
    // 2. Console (`main-ep-2` & lazy `island-ep-2`) Dual-Transport Positive,
    //    Cross-Role ACL (incl. `clear_server_url`), Same-Origin `/chiefly`, Iframe
    // =========================================================================
    let island_lazy_before = app.get_webview_window("island-ep-2").is_none();
    if !island_lazy_before {
        return Err("island-ep-2 should be lazily created, not eager at boot".to_string());
    }

    for transport in ["postMessage", "custom-protocol"] {
        for cmd in [
            "ipc_transport_ping",
            "show_main",
            "show_island",
            "open_external_console",
        ] {
            let req_id = format!("pos-main2-{transport}-{cmd}");
            let (rec, _, _) = execute_top_frame_ipc_probe(
                app,
                control_port,
                InvokeProbeSpec {
                    req_id: &req_id,
                    window_label: "main-ep-2",
                    transport,
                    command: cmd,
                    args_json: serde_json::json!({}),
                    override_key: None,
                },
            )
            .await?;
            if rec.decision_layer != "handler-admitted" || rec.outcome != "ok" {
                return Err(format!("Console positive {req_id} failed: {rec:?}"));
            }
            records.push(rec);
        }
    }

    // Verify lazy `island-ep-2` (`460x740`, alwaysOnTop, skipTaskbar, `?view=island`) is now live!
    let island_href = wait_for_active_window_ready(app, "island-ep-2", control_port).await?;
    if !island_href.contains("view=island") {
        return Err(format!("island-ep-2 URL missing view=island: {island_href}"));
    }
    let mut island_always_on_top = false;
    for _ in 0..15 {
        island_always_on_top = app
            .get_webview_window("island-ep-2")
            .and_then(|w| w.is_always_on_top().ok())
            .unwrap_or(false);
        if island_always_on_top {
            break;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    if !island_always_on_top {
        return Err("island-ep-2 expected alwaysOnTop == true".to_string());
    }

    for transport in ["postMessage", "custom-protocol"] {
        for cmd in [
            "ipc_transport_ping",
            "show_main",
            "show_island",
            "open_external_console",
        ] {
            let req_id = format!("pos-island2-{transport}-{cmd}");
            let (rec, _, _) = execute_top_frame_ipc_probe(
                app,
                control_port,
                InvokeProbeSpec {
                    req_id: &req_id,
                    window_label: "island-ep-2",
                    transport,
                    command: cmd,
                    args_json: serde_json::json!({}),
                    override_key: None,
                },
            )
            .await?;
            if rec.decision_layer != "handler-admitted" || rec.outcome != "ok" {
                return Err(format!("Island positive {req_id} failed: {rec:?}"));
            }
            records.push(rec);
        }
    }

    // Cross-role negative from `main-ep-2` & `island-ep-2` across BOTH transports
    // (explicitly including `Console` calling `clear_server_url` -> `"Command clear_server_url not allowed by ACL"`!)
    for win_label in ["main-ep-2", "island-ep-2"] {
        for transport in ["postMessage", "custom-protocol"] {
            for cmd in ["get_config", "save_server_url", "clear_server_url"] {
                let req_id = format!("neg-{win_label}-{transport}-{cmd}");
                let (rec, _, _) = execute_top_frame_ipc_probe(
                    app,
                    control_port,
                    InvokeProbeSpec {
                        req_id: &req_id,
                        window_label: win_label,
                        transport,
                        command: cmd,
                        args_json: serde_json::json!({ "value": srv_o2.origin }),
                        override_key: None,
                    },
                )
                .await?;
                assert_expected_acl_error_in_release(cmd, &rec)?;
                records.push(rec);
            }
        }
    }

    // Child `<iframe>` probes on Console (`main-ep-2`) across both transports
    for (transport, with_key, suffix) in [
        ("postMessage", false, "pm-nokey"),
        ("custom-protocol", false, "cp-nokey"),
        ("custom-protocol", true, "cp-foreign-withkey"),
    ] {
        let req_id = format!("neg-console-iframe-{suffix}");
        let rec = execute_child_iframe_probe(
            app,
            control_port,
            "main-ep-2",
            &req_id,
            &setup_iframe_url,
            transport,
            "show_main",
            with_key,
        )
        .await?;
        if rec.side_effects_observed != 0 {
            return Err(format!("Console iframe side effects non-zero: {rec:?}"));
        }
        if !with_key && rec.observed_receiver_delivered {
            return Err(format!("Console unassisted iframe unexpectedly delivered: {rec:?}"));
        }
        if with_key && rec.observed_receiver_delivered {
            assert_expected_acl_error_in_release("show_main", &rec)?;
        }
        records.push(rec);
    }

    // Trusted same-origin Console navigation to `/chiefly` and `/?view=island` -> stays untainted & admitted!
    for sub_path in ["/chiefly", "/?view=island"] {
        let target_sub_url = format!("{}{}", srv_o1.origin, sub_path);
        if let Some(win) = app.get_webview_window("main-ep-2") {
            win.navigate(Url::parse(&target_sub_url).unwrap())
                .map_err(|e| e.to_string())?;
        }
        wait_for_webview_bridge_ready(
            app,
            "main-ep-2",
            control_port,
            true,
            Some(&target_sub_url),
            15_000,
        )
        .await?;
        for transport in ["postMessage", "custom-protocol"] {
            let slug = sub_path.replace(['/', '?', '='], "_");
            let req_id = format!("pos-console-nav{slug}-{transport}");
            let (rec, _, _) = execute_top_frame_ipc_probe(
                app,
                control_port,
                InvokeProbeSpec {
                    req_id: &req_id,
                    window_label: "main-ep-2",
                    transport,
                    command: "ipc_transport_ping",
                    args_json: serde_json::json!({}),
                    override_key: None,
                },
            )
            .await?;
            if rec.decision_layer != "handler-admitted" || rec.outcome != "ok" {
                return Err(format!("Trusted console nav {sub_path} failed: {rec:?}"));
            }
            records.push(rec);
        }
    }

    // Attempted Console navigation to `/chief` and `/chief/dashboard` -> blocked by `on_navigation`!
    if let Some(win) = app.get_webview_window("main-ep-2") {
        let _ = win.eval(format!(
            "window.location.href = '{}/chief/dashboard';",
            srv_o1.origin
        ));
    }
    tokio::time::sleep(Duration::from_millis(120)).await;
    let post_chief_url = app
        .get_webview_window("main-ep-2")
        .and_then(|w| w.url().ok())
        .map(|u| u.as_str().to_string())
        .unwrap_or_default();
    if post_chief_url.contains("/chief/dashboard") {
        return Err(format!("/chief/dashboard navigation was not blocked: {post_chief_url}"));
    }

    // =========================================================================
    // 3. `T-TrayReopen` (`Console -> tray "reopen_setup" -> Setup`) under
    //    `close-accepted-and-prevented` (verifying 4 retired Console commands!)
    // =========================================================================
    let (tray_ready, tray_done) = (
        Arc::new(tokio::sync::Notify::new()),
        Arc::new(tokio::sync::Notify::new()),
    );
    {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        guard
            .close_test_modes
            .insert("main-ep-2".to_string(), CloseTestMode::PreventCloseAllowDestroy);
    }
    {
        let ledger = app.state::<Arc<AuditLedger>>();
        ledger
            .close_prevented_probe_ready
            .lock()
            .unwrap()
            .insert("main-ep-2".to_string(), tray_ready.clone());
        ledger
            .close_prevented_probe_done
            .lock()
            .unwrap()
            .insert("main-ep-2".to_string(), tray_done.clone());
    }

    let seq_tray_1 = trigger_tray_reopen_setup(app); // seq = 3 (`setup-ep-3`)
    tokio::time::timeout(Duration::from_secs(25), tray_ready.notified())
        .await
        .map_err(|_| "Timed out waiting for T-TrayReopen C1 close-prevented hook")?;

    // While `main-ep-2` is close-prevented and bridge-reachable, probe ALL 4 Console commands -> "handler-retired" 0 side effects!
    for cmd in [
        "show_main",
        "show_island",
        "open_external_console",
        "ipc_transport_ping",
    ] {
        let req_id = format!("retired-console-T-TrayReopen-{cmd}");
        let (rec, _, _) = execute_top_frame_ipc_probe(
            app,
            control_port,
            InvokeProbeSpec {
                req_id: &req_id,
                window_label: "main-ep-2",
                transport: "postMessage",
                command: cmd,
                args_json: serde_json::json!({}),
                override_key: None,
            },
        )
        .await?;
        if rec.decision_layer != "handler-retired" || rec.side_effects_observed != 0 {
            return Err(format!(
                "Expected handler-retired on retired Console {cmd}, got {rec:?}"
            ));
        }
        records.push(rec);
    }
    tray_done.notify_waiters();

    let setup_3_label = format!("setup-ep-{seq_tray_1}");
    wait_for_active_window_ready(app, &setup_3_label, control_port).await?;
    wait_until_destroyed(app, "main-ep-2", 3_000).await?;
    wait_until_destroyed(app, "island-ep-2", 3_000).await?;

    // Verify `agenthub-desktop.json` on disk STILL preserves `O_1` and `get_config()` echoes `O_1`!
    if read_stored_server_url(&user_data_dir).as_deref() != Some(srv_o1.origin.as_str()) {
        return Err("T-TrayReopen failed to preserve stored serverUrl on disk".to_string());
    }
    let (echo_rec, echo_val, _) = execute_top_frame_ipc_probe(
        app,
        control_port,
        InvokeProbeSpec {
            req_id: "pos-tray-reopen-echo-config",
            window_label: &setup_3_label,
            transport: "postMessage",
            command: "get_config",
            args_json: serde_json::json!({}),
            override_key: None,
        },
    )
    .await?;
    if echo_val.get("consoleUrl").and_then(|v| v.as_str()) != Some(srv_o1.origin.as_str()) {
        return Err(format!("T-TrayReopen get_config did not echo O1: {echo_val}"));
    }
    records.push(echo_rec);

    // =========================================================================
    // 4. `clear_server_url` I/O error (`0/0` without advancing seq), `1/1` present
    //    (`T-SetupClear` with `close-accepted-and-prevented` 4 retired Setup cmds!),
    //    and `1/0` absent (with `DelayedAsyncDestroy`!)
    // =========================================================================
    {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        guard.inject_clear_io_error = true;
    }
    let (clear_io_rec, _, clear_io_commits) = execute_top_frame_ipc_probe(
        app,
        control_port,
        InvokeProbeSpec {
            req_id: "neg-clear-io-error",
            window_label: &setup_3_label,
            transport: "postMessage",
            command: "clear_server_url",
            args_json: serde_json::json!({}),
            override_key: None,
        },
    )
    .await?;
    {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        guard.inject_clear_io_error = false;
        if guard.committed_seq != seq_tray_1 {
            return Err("clear_server_url I/O error must NOT advance committed_seq".to_string());
        }
    }
    if clear_io_commits != 0 || clear_io_rec.side_effects_observed != 0 {
        return Err(format!("Expected 0/0 on clear I/O error, got {clear_io_rec:?}"));
    }
    records.push(clear_io_rec);

    // Now test `T-SetupClear` (`1/1` present) with `PreventCloseAllowDestroy` on retired `setup_3_label`!
    let (clear_c1_ready, clear_c1_done) = (
        Arc::new(tokio::sync::Notify::new()),
        Arc::new(tokio::sync::Notify::new()),
    );
    {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        guard
            .close_test_modes
            .insert(setup_3_label.clone(), CloseTestMode::PreventCloseAllowDestroy);
    }
    {
        let ledger = app.state::<Arc<AuditLedger>>();
        ledger
            .close_prevented_probe_ready
            .lock()
            .unwrap()
            .insert(setup_3_label.clone(), clear_c1_ready.clone());
        ledger
            .close_prevented_probe_done
            .lock()
            .unwrap()
            .insert(setup_3_label.clone(), clear_c1_done.clone());
    }

    let (clear_present_rec, _, clear_present_commits) = execute_top_frame_ipc_probe(
        app,
        control_port,
        InvokeProbeSpec {
            req_id: "pos-clear-present-1-1",
            window_label: &setup_3_label,
            transport: "postMessage",
            command: "clear_server_url",
            args_json: serde_json::json!({}),
            override_key: None,
        },
    )
    .await?;
    if clear_present_rec.decision_layer != "handler-admitted"
        || clear_present_commits != 1
        || clear_present_rec.side_effects_observed != 1
        || desktop_config_path(&user_data_dir).exists()
    {
        return Err(format!("Expected 1/1 clear with file deleted: {clear_present_rec:?}"));
    }
    records.push(clear_present_rec);

    tokio::time::timeout(Duration::from_secs(25), clear_c1_ready.notified())
        .await
        .map_err(|_| "Timed out waiting for T-SetupClear C1 close-prevented hook")?;

    // Probe ALL 4 Setup commands on retired `setup_3_label` -> "handler-retired" 0 side effects!
    for cmd in [
        "get_config",
        "save_server_url",
        "clear_server_url",
        "ipc_transport_ping",
    ] {
        let req_id = format!("retired-setup-T-SetupClear-{cmd}");
        let (rec, _, _) = execute_top_frame_ipc_probe(
            app,
            control_port,
            InvokeProbeSpec {
                req_id: &req_id,
                window_label: &setup_3_label,
                transport: "postMessage",
                command: cmd,
                args_json: serde_json::json!({ "value": srv_o2.origin }),
                override_key: None,
            },
        )
        .await?;
        if rec.decision_layer != "handler-retired" || rec.side_effects_observed != 0 {
            return Err(format!(
                "Expected handler-retired on T-SetupClear {cmd}, got {rec:?}"
            ));
        }
        records.push(rec);
    }
    clear_c1_done.notify_waiters();

    let seq_after_clear1 = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let val = state.lock().unwrap().committed_seq;
        val
    };
    let setup_4_label = format!("setup-ep-{seq_after_clear1}");
    wait_for_active_window_ready(app, &setup_4_label, control_port).await?;
    wait_until_destroyed(app, &setup_3_label, 3_000).await?;

    // Test `clear_server_url` when file is absent (`1/0`) + `DelayedAsyncDestroy` (`110ms` < `250ms` C2)!
    {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        guard.close_test_modes.insert(
            setup_4_label.clone(),
            CloseTestMode::DelayedAsyncDestroy { delay_ms: 110 },
        );
    }
    let (clear_absent_rec, _, clear_absent_commits) = execute_top_frame_ipc_probe(
        app,
        control_port,
        InvokeProbeSpec {
            req_id: "pos-clear-absent-1-0",
            window_label: &setup_4_label,
            transport: "postMessage",
            command: "clear_server_url",
            args_json: serde_json::json!({}),
            override_key: None,
        },
    )
    .await?;
    if clear_absent_rec.decision_layer != "handler-admitted"
        || clear_absent_commits != 1
        || clear_absent_rec.side_effects_observed != 0
    {
        return Err(format!("Expected 1/0 clear when file absent: {clear_absent_rec:?}"));
    }
    records.push(clear_absent_rec);

    let seq_after_clear2 = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let val = state.lock().unwrap().committed_seq;
        val
    };
    let mut cur_setup_label = format!("setup-ep-{seq_after_clear2}");
    wait_for_active_window_ready(app, &cur_setup_label, control_port).await?;
    wait_until_destroyed(app, &setup_4_label, 3_000).await?;

    // =========================================================================
    // 5. `webview.url()` read-failure injection (`"host-url-guard"`, `0/0`)
    // =========================================================================
    {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        state
            .lock()
            .unwrap()
            .inject_url_read_failure_labels
            .insert(cur_setup_label.clone());
    }
    for cmd in [
        "get_config",
        "save_server_url",
        "clear_server_url",
        "ipc_transport_ping",
    ] {
        let req_id = format!("neg-url-read-fail-{cmd}");
        let (rec, _, commits) = execute_top_frame_ipc_probe(
            app,
            control_port,
            InvokeProbeSpec {
                req_id: &req_id,
                window_label: &cur_setup_label,
                transport: "postMessage",
                command: cmd,
                args_json: serde_json::json!({ "value": srv_o2.origin }),
                override_key: None,
            },
        )
        .await?;
        if rec.decision_layer != "host-url-guard" || commits != 0 || rec.side_effects_observed != 0
        {
            return Err(format!("Expected host-url-guard on url read failure: {rec:?}"));
        }
        records.push(rec);
    }
    {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        state
            .lock()
            .unwrap()
            .inject_url_read_failure_labels
            .remove(&cur_setup_label);
    }

    // =========================================================================
    // 6. Bare delimiters (`?`, `#`, `?#`) on Setup strictly separated by transport:
    //    `postMessage` -> `"host-url-guard"` `0/0` vs `custom-protocol` -> `"framework-acl"` `0/0`
    //    + non-empty `?a=1`, `#frag`, `/__other`
    // =========================================================================
    let advance_fresh_setup = |app: AppHandle<Wry>| async move {
        let seq = trigger_tray_reopen_setup(&app);
        let label = format!("setup-ep-{seq}");
        wait_for_active_window_ready(&app, &label, control_port).await?;
        Ok::<String, String>(label)
    };

    for (delim, slug) in [("?", "qmark"), ("#", "hash"), ("?#", "qhash")] {
        cur_setup_label = advance_fresh_setup(app.clone()).await?;
        eval_async_in_window(
            app,
            &cur_setup_label,
            control_port,
            &format!("window.history.replaceState(null, '', '/__agenthub_setup{delim}'); return true;"),
            4_000,
        )
        .await?;
        tokio::time::sleep(Duration::from_millis(40)).await;

        let pm_id = format!("neg-setup-bare-{slug}-postMessage");
        let (pm_rec, _, pm_commits) = execute_top_frame_ipc_probe(
            app,
            control_port,
            InvokeProbeSpec {
                req_id: &pm_id,
                window_label: &cur_setup_label,
                transport: "postMessage",
                command: "save_server_url",
                args_json: serde_json::json!({ "value": srv_o2.origin }),
                override_key: None,
            },
        )
        .await?;
        if pm_rec.decision_layer != "host-url-guard"
            || pm_commits != 0
            || pm_rec.side_effects_observed != 0
        {
            return Err(format!("Bare {delim} postMessage expected host-url-guard: {pm_rec:?}"));
        }
        records.push(pm_rec);

        let cp_id = format!("neg-setup-bare-{slug}-customProtocol");
        let (cp_rec, _, cp_commits) = execute_top_frame_ipc_probe(
            app,
            control_port,
            InvokeProbeSpec {
                req_id: &cp_id,
                window_label: &cur_setup_label,
                transport: "custom-protocol",
                command: "save_server_url",
                args_json: serde_json::json!({ "value": srv_o2.origin }),
                override_key: None,
            },
        )
        .await?;
        if cp_commits != 0 {
            return Err(format!("Bare {delim} custom-protocol committed config!"));
        }
        assert_expected_acl_error_in_release("save_server_url", &cp_rec)?;
        records.push(cp_rec);
    }

    // Wrong path `/__other`, non-empty `?a=1`, and persistent `#frag`
    for (rel_url, slug) in [
        ("/__agenthub_setup?a=1", "nonempty-query"),
        ("/__agenthub_setup#frag", "nonempty-frag"),
        ("/__other", "wrong-path"),
    ] {
        cur_setup_label = advance_fresh_setup(app.clone()).await?;
        eval_async_in_window(
            app,
            &cur_setup_label,
            control_port,
            &format!("window.history.replaceState(null, '', '{rel_url}'); return true;"),
            4_000,
        )
        .await?;
        tokio::time::sleep(Duration::from_millis(40)).await;
        let req_id = format!("neg-setup-{slug}");
        let (rec, _, commits) = execute_top_frame_ipc_probe(
            app,
            control_port,
            InvokeProbeSpec {
                req_id: &req_id,
                window_label: &cur_setup_label,
                transport: "postMessage",
                command: "save_server_url",
                args_json: serde_json::json!({ "value": srv_o2.origin }),
                override_key: None,
            },
        )
        .await?;
        if rec.outcome != "rejected" || commits != 0 || rec.side_effects_observed != 0 {
            return Err(format!("Expected rejection 0/0 on {rel_url}: {rec:?}"));
        }
        records.push(rec);
    }

    // =========================================================================
    // 7. Async-prep deviation + navigate-back permanent taint on BOTH
    //    `save_server_url` AND `clear_server_url` (`"host-url-guard"` `0/0` across all 4 Setup cmds!)
    // =========================================================================
    // 7a. `save_server_url` async prep deviation + navigate-back
    cur_setup_label = advance_fresh_setup(app.clone()).await?;
    let (prep_entered, prep_release) = (
        Arc::new(tokio::sync::Notify::new()),
        Arc::new(tokio::sync::Notify::new()),
    );
    {
        let ledger = app.state::<Arc<AuditLedger>>();
        *ledger.prep_pause_entered.lock().unwrap() = Some(prep_entered.clone());
        *ledger.prep_pause_release.lock().unwrap() = Some(prep_release.clone());
    }
    let app_save_inflight = app.clone();
    let label_save_inflight = cur_setup_label.clone();
    let o2_origin = srv_o2.origin.clone();
    let save_task = tauri::async_runtime::spawn(async move {
        execute_top_frame_ipc_probe(
            &app_save_inflight,
            control_port,
            InvokeProbeSpec {
                req_id: "neg-save-async-prep-deviated",
                window_label: &label_save_inflight,
                transport: "postMessage",
                command: "save_server_url",
                args_json: serde_json::json!({ "value": o2_origin }),
                override_key: None,
            },
        )
        .await
    });

    tokio::time::timeout(Duration::from_secs(25), prep_entered.notified())
        .await
        .map_err(|_| "Timed out waiting for save_server_url prep pause")?;
    // Deviate to `?taint=1` so host observer marks `tainted = true`, then navigate BACK to exact `designatedSetupUrl`!
    eval_async_in_window(
        app,
        &cur_setup_label,
        control_port,
        "window.history.replaceState(null, '', '/__agenthub_setup?taint=1'); return true;",
        4_000,
    )
    .await?;
    tokio::time::sleep(Duration::from_millis(60)).await;
    eval_async_in_window(
        app,
        &cur_setup_label,
        control_port,
        "window.history.replaceState(null, '', '/__agenthub_setup'); return true;",
        4_000,
    )
    .await?;
    tokio::time::sleep(Duration::from_millis(30)).await;
    prep_release.notify_waiters();

    let (save_dev_rec, _, save_dev_commits) = save_task
        .await
        .map_err(|e| e.to_string())??;
    if save_dev_rec.decision_layer != "host-url-guard"
        || save_dev_commits != 0
        || save_dev_rec.side_effects_observed != 0
    {
        return Err(format!(
            "save_server_url async prep deviation must reject at host-url-guard 0/0: {save_dev_rec:?}"
        ));
    }
    records.push(save_dev_rec);

    // Re-test ALL 4 Setup commands on the navigated-back tainted window -> ALL 4 `"host-url-guard"` `0/0`!
    for cmd in [
        "get_config",
        "save_server_url",
        "clear_server_url",
        "ipc_transport_ping",
    ] {
        let req_id = format!("neg-tainted-after-save-navback-{cmd}");
        let (rec, _, commits) = execute_top_frame_ipc_probe(
            app,
            control_port,
            InvokeProbeSpec {
                req_id: &req_id,
                window_label: &cur_setup_label,
                transport: "postMessage",
                command: cmd,
                args_json: serde_json::json!({ "value": srv_o2.origin }),
                override_key: None,
            },
        )
        .await?;
        if rec.decision_layer != "host-url-guard" || commits != 0 || rec.side_effects_observed != 0
        {
            return Err(format!("Tainted setup window {cmd} failed guard: {rec:?}"));
        }
        records.push(rec);
    }

    // 7b. `clear_server_url` async prep deviation + navigate-back (with stored config on disk to prove 0 unlink!)
    let tmp_seed = stage_temp_server_url(&user_data_dir, &srv_o1.origin, "seed-for-clear-taint")?;
    commit_staged_server_url(&user_data_dir, &tmp_seed)?;
    cur_setup_label = advance_fresh_setup(app.clone()).await?;
    let (c_entered, c_release) = (
        Arc::new(tokio::sync::Notify::new()),
        Arc::new(tokio::sync::Notify::new()),
    );
    {
        let ledger = app.state::<Arc<AuditLedger>>();
        *ledger.prep_pause_entered.lock().unwrap() = Some(c_entered.clone());
        *ledger.prep_pause_release.lock().unwrap() = Some(c_release.clone());
    }
    let app_clear_inflight = app.clone();
    let label_clear_inflight = cur_setup_label.clone();
    let clear_task = tauri::async_runtime::spawn(async move {
        execute_top_frame_ipc_probe(
            &app_clear_inflight,
            control_port,
            InvokeProbeSpec {
                req_id: "neg-clear-async-prep-deviated",
                window_label: &label_clear_inflight,
                transport: "postMessage",
                command: "clear_server_url",
                args_json: serde_json::json!({}),
                override_key: None,
            },
        )
        .await
    });

    tokio::time::timeout(Duration::from_secs(25), c_entered.notified())
        .await
        .map_err(|_| "Timed out waiting for clear_server_url prep pause")?;
    eval_async_in_window(
        app,
        &cur_setup_label,
        control_port,
        "window.history.replaceState(null, '', '/__agenthub_setup#taintclear'); return true;",
        4_000,
    )
    .await?;
    tokio::time::sleep(Duration::from_millis(60)).await;
    eval_async_in_window(
        app,
        &cur_setup_label,
        control_port,
        "window.history.replaceState(null, '', '/__agenthub_setup'); return true;",
        4_000,
    )
    .await?;
    tokio::time::sleep(Duration::from_millis(30)).await;
    c_release.notify_waiters();

    let (clear_dev_rec, _, clear_dev_commits) = clear_task
        .await
        .map_err(|e| e.to_string())??;
    if clear_dev_rec.decision_layer != "host-url-guard"
        || clear_dev_commits != 0
        || clear_dev_rec.side_effects_observed != 0
        || !desktop_config_path(&user_data_dir).exists()
    {
        return Err(format!(
            "clear_server_url async prep deviation failed guard or deleted file: {clear_dev_rec:?}"
        ));
    }
    records.push(clear_dev_rec);

    for cmd in [
        "get_config",
        "save_server_url",
        "clear_server_url",
        "ipc_transport_ping",
    ] {
        let req_id = format!("neg-tainted-after-clear-navback-{cmd}");
        let (rec, _, commits) = execute_top_frame_ipc_probe(
            app,
            control_port,
            InvokeProbeSpec {
                req_id: &req_id,
                window_label: &cur_setup_label,
                transport: "postMessage",
                command: cmd,
                args_json: serde_json::json!({ "value": srv_o2.origin }),
                override_key: None,
            },
        )
        .await?;
        if rec.decision_layer != "host-url-guard" || commits != 0 || rec.side_effects_observed != 0
        {
            return Err(format!("Tainted clear setup window {cmd} failed guard: {rec:?}"));
        }
        records.push(rec);
    }

    // =========================================================================
    // 8. `T-Save` (`Setup -> save_server_url(O_2) -> Console`) under
    //    `close-accepted-and-prevented` (verifying 4 retired Setup commands!)
    //    + `DelayedAsyncDestroy` on `T-TrayReopen` and `T-Save`!
    // =========================================================================
    cur_setup_label = advance_fresh_setup(app.clone()).await?;
    let (save_c1_ready, save_c1_done) = (
        Arc::new(tokio::sync::Notify::new()),
        Arc::new(tokio::sync::Notify::new()),
    );
    {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        state
            .lock()
            .unwrap()
            .close_test_modes
            .insert(cur_setup_label.clone(), CloseTestMode::PreventCloseAllowDestroy);
    }
    {
        let ledger = app.state::<Arc<AuditLedger>>();
        ledger
            .close_prevented_probe_ready
            .lock()
            .unwrap()
            .insert(cur_setup_label.clone(), save_c1_ready.clone());
        ledger
            .close_prevented_probe_done
            .lock()
            .unwrap()
            .insert(cur_setup_label.clone(), save_c1_done.clone());
    }

    let (tsave_rec, _, tsave_commits) = execute_top_frame_ipc_probe(
        app,
        control_port,
        InvokeProbeSpec {
            req_id: "pos-T-Save-to-O2",
            window_label: &cur_setup_label,
            transport: "postMessage",
            command: "save_server_url",
            args_json: serde_json::json!({ "value": srv_o2.origin }),
            override_key: None,
        },
    )
    .await?;
    if tsave_rec.decision_layer != "handler-admitted" || tsave_commits != 1 {
        return Err(format!("T-Save to O2 failed: {tsave_rec:?}"));
    }
    records.push(tsave_rec);

    tokio::time::timeout(Duration::from_secs(25), save_c1_ready.notified())
        .await
        .map_err(|_| "Timed out waiting for T-Save C1 close-prevented hook")?;

    for cmd in [
        "get_config",
        "save_server_url",
        "clear_server_url",
        "ipc_transport_ping",
    ] {
        let req_id = format!("retired-setup-T-Save-{cmd}");
        let (rec, _, _) = execute_top_frame_ipc_probe(
            app,
            control_port,
            InvokeProbeSpec {
                req_id: &req_id,
                window_label: &cur_setup_label,
                transport: "postMessage",
                command: cmd,
                args_json: serde_json::json!({ "value": srv_o1.origin }),
                override_key: None,
            },
        )
        .await?;
        if rec.decision_layer != "handler-retired" || rec.side_effects_observed != 0 {
            return Err(format!("Expected handler-retired on T-Save {cmd}: {rec:?}"));
        }
        records.push(rec);
    }
    save_c1_done.notify_waiters();

    let seq_o2 = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let val = state.lock().unwrap().committed_seq;
        val
    };
    let main_o2_label = format!("main-ep-{seq_o2}");
    wait_for_active_window_ready(app, &main_o2_label, control_port).await?;
    wait_until_destroyed(app, &cur_setup_label, 3_000).await?;

    // Probe retired old origin `O_1` from an iframe inside `main-ep-{seq_o2}` (`O_2`) -> "framework-acl" 0 side effects!
    let retired_o1_iframe = format!("{}/__iframe_probe", srv_o1.origin);
    let retired_o1_rec = execute_child_iframe_probe(
        app,
        control_port,
        &main_o2_label,
        "neg-retired-old-origin-O1",
        &retired_o1_iframe,
        "custom-protocol",
        "show_main",
        true,
    )
    .await?;
    if retired_o1_rec.observed_receiver_delivered {
        assert_expected_acl_error_in_release("show_main", &retired_o1_rec)?;
    }
    records.push(retired_o1_rec);

    // Delayed async destroy (`110ms` < `250ms` Stage C2) on `T-TrayReopen` AND `T-Save`!
    {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        state.lock().unwrap().close_test_modes.insert(
            main_o2_label.clone(),
            CloseTestMode::DelayedAsyncDestroy { delay_ms: 110 },
        );
    }
    let seq_delayed_tray = trigger_tray_reopen_setup(app);
    let setup_delayed_label = format!("setup-ep-{seq_delayed_tray}");
    wait_for_active_window_ready(app, &setup_delayed_label, control_port).await?;
    wait_until_destroyed(app, &main_o2_label, 3_000).await?;

    {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        state.lock().unwrap().close_test_modes.insert(
            setup_delayed_label.clone(),
            CloseTestMode::DelayedAsyncDestroy { delay_ms: 110 },
        );
    }
    let (delayed_save_rec, _, _) = execute_top_frame_ipc_probe(
        app,
        control_port,
        InvokeProbeSpec {
            req_id: "pos-T-Save-delayed-destroy",
            window_label: &setup_delayed_label,
            transport: "postMessage",
            command: "save_server_url",
            args_json: serde_json::json!({ "value": srv_o2.origin }),
            override_key: None,
        },
    )
    .await?;
    records.push(delayed_save_rec);
    let final_console_seq = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let val = state.lock().unwrap().committed_seq;
        val
    };
    let final_main_label = format!("main-ep-{final_console_seq}");
    wait_for_active_window_ready(app, &final_main_label, control_port).await?;
    wait_until_destroyed(app, &setup_delayed_label, 3_000).await?;

    // =========================================================================
    // 9. Second-instance focus & live Rust stricter updater verification
    // =========================================================================
    let current_exe = std::env::current_exe().map_err(|e| e.to_string())?;
    let second_status = Command::new(&current_exe)
        .arg(format!("--user-data-dir={}", user_data_dir.display()))
        .status()
        .map_err(|e| format!("Failed to spawn second instance: {e}"))?;
    tokio::time::sleep(Duration::from_millis(120)).await;
    let second_focus_count = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let val = state.lock().unwrap().second_instance_focus_count;
        val
    };
    if !second_status.success() || second_focus_count < 1 {
        return Err(format!(
            "Second instance check failed: status={second_status:?}, focus_count={second_focus_count}"
        ));
    }

    let updater_report = run_live_updater_checks(&srv_o2.origin, &user_data_dir).await?;

    let retirement_events = {
        let ledger = app.state::<Arc<AuditLedger>>();
        let val = ledger.retirement_events.lock().unwrap().clone();
        val
    };
    let external_urls = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let val = state.lock().unwrap().opened_external_urls.clone();
        val
    };

    Ok(serde_json::json!({
        "scenario": "full-ipc-and-lifecycle-matrix",
        "status": "passed",
        "buildMode": current_build_mode(),
        "pid": std::process::id(),
        "ipcRecordCount": records.len(),
        "ipcRecords": records,
        "threeStepSequence": three_step_summary,
        "retirementEvents": retirement_events,
        "islandLazyBeforeShow": island_lazy_before,
        "islandAlwaysOnTop": island_always_on_top,
        "secondInstanceFocusCount": second_focus_count,
        "openedExternalUrls": external_urls,
        "updaterChecks": updater_report,
    }))
}

async fn run_live_updater_checks(
    loopback_origin: &str,
    user_data_dir: &Path,
) -> Result<serde_json::Value, String> {
    let dl_dir = user_data_dir.join("updater-downloads");
    let _ = fs::remove_dir_all(&dl_dir);
    fs::create_dir_all(&dl_dir).map_err(|e| e.to_string())?;

    let check = check_for_desktop_update(
        Some(loopback_origin),
        "1.4.1",
        Some("win-x64"),
        5_000,
    )
    .await;
    let (pkg_info, dl_url) = match check {
        DesktopUpdateCheckResult::UpdateAvailable {
            package_info: Some(p),
            package_download_url: Some(u),
            ..
        } => (p, u),
        other => return Err(format!("Expected UpdateAvailable, got {other:?}")),
    };

    // Valid atomic download
    let saved = download_verified_desktop_package(&dl_url, &pkg_info, &dl_dir, 5_000).await?;
    if !saved.exists() {
        return Err("Verified update package missing after rename".to_string());
    }

    // Disallowed HTTP private IP (`http://10.0.0.12`) rejected
    let bad_origin_res = download_verified_desktop_package(
        "http://10.0.0.12:8080/downloads/desktop/AgentHub-1.4.2-x64.exe",
        &pkg_info,
        &dl_dir,
        5_000,
    )
    .await;
    if bad_origin_res.is_ok() {
        return Err("http://10.0.0.12 update origin must be rejected".to_string());
    }

    // Zero-redirect enforcement (`302` rejected)
    let redir_dir = dl_dir.join("redir");
    let redir_res = download_verified_desktop_package(
        &format!("{loopback_origin}/downloads/desktop/redirect-pkg"),
        &pkg_info,
        &redir_dir,
        5_000,
    )
    .await;
    if redir_res.is_ok() {
        return Err("Redirected package download must be rejected".to_string());
    }

    // Streaming cap abort (`runaway-pkg` > declared size) + zero `.part` residue
    let runaway_dir = dl_dir.join("runaway");
    let runaway_res = download_verified_desktop_package(
        &format!("{loopback_origin}/downloads/desktop/runaway-pkg"),
        &DesktopUpdatePackage {
            filename: "AgentHub-1.4.2-x64.exe".to_string(),
            sha256: pkg_info.sha256.clone(),
            size: 512,
        },
        &runaway_dir,
        5_000,
    )
    .await;
    if runaway_res.is_ok()
        || fs::read_dir(&runaway_dir)
            .map(|mut d| d.next().is_some())
            .unwrap_or(false)
    {
        return Err("Runaway stream failed cap or left .part residue".to_string());
    }

    // Truncated EOF stream (< declared size) + zero `.part` residue
    let trunc_dir = dl_dir.join("trunc");
    let trunc_res = download_verified_desktop_package(
        &format!("{loopback_origin}/downloads/desktop/truncated-pkg"),
        &pkg_info,
        &trunc_dir,
        5_000,
    )
    .await;
    if trunc_res.is_ok()
        || fs::read_dir(&trunc_dir)
            .map(|mut d| d.next().is_some())
            .unwrap_or(false)
    {
        return Err("Truncated EOF stream failed check or left .part residue".to_string());
    }

    // Tampered SHA-256 + zero `.part` residue
    let tamp_dir = dl_dir.join("tamp");
    let tamp_res = download_verified_desktop_package(
        &format!("{loopback_origin}/downloads/desktop/tampered-pkg"),
        &pkg_info,
        &tamp_dir,
        5_000,
    )
    .await;
    if tamp_res.is_ok()
        || fs::read_dir(&tamp_dir)
            .map(|mut d| d.next().is_some())
            .unwrap_or(false)
    {
        return Err("Tampered SHA-256 stream failed check or left .part residue".to_string());
    }

    Ok(serde_json::json!({
        "maxBytesCeiling": MAX_DESKTOP_PACKAGE_BYTES,
        "verifiedDownloadOk": true,
        "privateHttpRejected": true,
        "redirectRejected": true,
        "streamingCapAbortedZeroPartResidue": true,
        "truncatedEofRejectedZeroPartResidue": true,
        "tamperedSha256RejectedZeroPartResidue": true,
    }))
}

async fn run_supersession_save_then_tray(app: &AppHandle<Wry>) -> Result<serde_json::Value, String> {
    // Forward supersession (`1 -> 2 -> 3`):
    // `setup-ep-1` (seq=1) commits `save_server_url(O_2)` -> seq=2 (`main-ep-2` delayed 220ms),
    // tray `"reopen_setup"` advances to seq=3 (`setup-ep-3`) while seq=2 is in flight!
    let srv_o2 = spawn_mock_agenthub_server("SUP2");
    let control_port = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        guard.delay_retirement_continuation_seqs.insert(2, 220);
        guard.loopback_setup_port
    };

    wait_for_active_window_ready(app, "setup-ep-1", control_port).await?;

    let (save_rec, _, _) = execute_top_frame_ipc_probe(
        app,
        control_port,
        InvokeProbeSpec {
            req_id: "sup-fwd-save-seq2",
            window_label: "setup-ep-1",
            transport: "postMessage",
            command: "save_server_url",
            args_json: serde_json::json!({ "value": srv_o2.origin }),
            override_key: None,
        },
    )
    .await?;
    if save_rec.decision_layer != "handler-admitted" {
        return Err(format!("Supersession save failed: {save_rec:?}"));
    }

    // Trigger tray `"reopen_setup"` while seq=2 build is in flight -> advances to `committed_seq = 3` (`setup-ep-3`)!
    tokio::time::sleep(Duration::from_millis(40)).await;
    let seq3 = trigger_tray_reopen_setup(app);
    if seq3 != 3 {
        return Err(format!("Expected seq 3 on superseding tray reopen, got {seq3}"));
    }

    wait_for_active_window_ready(app, "setup-ep-3", control_port).await?;
    // Wait for delayed seq=2 continuation (`220ms` + WebView creation + async destroy) to clean up its unpromoted `main-ep-2` and seq=3 to destroy `setup-ep-1`!
    tokio::time::sleep(Duration::from_millis(350)).await;
    wait_until_destroyed(app, "setup-ep-1", 5_000).await?;
    let settle_start = Instant::now();
    while settle_start.elapsed().as_millis() < 6_000 {
        let main_absent = app.get_webview_window("main-ep-2").is_none();
        let pending_empty = {
            let state = app.state::<Arc<Mutex<DesktopState>>>();
            let val = state.lock().unwrap().pending_retired_labels.is_empty();
            val
        };
        if main_absent && pending_empty {
            break;
        }
        tokio::time::sleep(Duration::from_millis(40)).await;
    }
    if app.get_webview_window("main-ep-2").is_some() {
        return Err("Superseded unpromoted main-ep-2 must be cleaned up".to_string());
    }

    let (ping_rec, _, _) = execute_top_frame_ipc_probe(
        app,
        control_port,
        InvokeProbeSpec {
            req_id: "sup-fwd-winner-seq3-ping",
            window_label: "setup-ep-3",
            transport: "postMessage",
            command: "ipc_transport_ping",
            args_json: serde_json::json!({}),
            override_key: None,
        },
    )
    .await?;
    if ping_rec.decision_layer != "handler-admitted" {
        return Err("Winning setup-ep-3 not usable".to_string());
    }

    let (final_seq, pending_left) = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let guard = state.lock().unwrap();
        (guard.committed_seq, guard.pending_retired_labels.len())
    };
    if final_seq != 3 || pending_left != 0 {
        return Err(format!(
            "Expected final_seq=3 and pending_retired_labels=0, got seq={final_seq}, pending={pending_left}"
        ));
    }

    Ok(serde_json::json!({
        "scenario": "supersession-save-then-tray",
        "status": "passed",
        "sequenceProgression": [1, 2, 3],
        "finalCommittedSeq": final_seq,
        "pendingRetiredRemaining": pending_left,
        "setupEp1Destroyed": is_physically_destroyed(app, "setup-ep-1"),
        "mainEp2Absent": app.get_webview_window("main-ep-2").is_none(),
        "winnerWindow": "setup-ep-3",
    }))
}

async fn run_supersession_clear_then_save(app: &AppHandle<Wry>) -> Result<serde_json::Value, String> {
    // Post-clear supersession (`1 -> 2 -> 3`):
    // `setup-ep-1` (seq=1) commits `clear_server_url()` -> seq=2 (`setup-ep-2` activated, seq=2 retirement delayed 280ms),
    // `setup-ep-2` commits `save_server_url(O_3)` -> seq=3 (`main-ep-3`), handing off `pending_retired_labels` to seq=3!
    let srv_o3 = spawn_mock_agenthub_server("SUP3");
    let control_port = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let mut guard = state.lock().unwrap();
        guard.delay_retirement_continuation_seqs.insert(2, 280);
        guard.loopback_setup_port
    };

    wait_for_active_window_ready(app, "setup-ep-1", control_port).await?;

    let (clear_rec, _, _) = execute_top_frame_ipc_probe(
        app,
        control_port,
        InvokeProbeSpec {
            req_id: "sup-clr-step-seq2",
            window_label: "setup-ep-1",
            transport: "postMessage",
            command: "clear_server_url",
            args_json: serde_json::json!({}),
            override_key: None,
        },
    )
    .await?;
    if clear_rec.decision_layer != "handler-admitted" {
        return Err(format!("Supersession clear failed: {clear_rec:?}"));
    }

    wait_for_active_window_ready(app, "setup-ep-2", control_port).await?;

    // Submit `save_server_url(O_3)` from `setup-ep-2` BEFORE seq=2 delayed retirement runs!
    let (save_rec, _, _) = execute_top_frame_ipc_probe(
        app,
        control_port,
        InvokeProbeSpec {
            req_id: "sup-clr-save-seq3",
            window_label: "setup-ep-2",
            transport: "postMessage",
            command: "save_server_url",
            args_json: serde_json::json!({ "value": srv_o3.origin }),
            override_key: None,
        },
    )
    .await?;
    if save_rec.decision_layer != "handler-admitted" {
        return Err(format!("Supersession save on setup-ep-2 failed: {save_rec:?}"));
    }

    wait_for_active_window_ready(app, "main-ep-3", control_port).await?;
    tokio::time::sleep(Duration::from_millis(350)).await;
    wait_until_destroyed(app, "setup-ep-1", 5_000).await?;
    wait_until_destroyed(app, "setup-ep-2", 5_000).await?;
    let clr_settle = Instant::now();
    while clr_settle.elapsed().as_millis() < 4_000 {
        let pending_empty = {
            let state = app.state::<Arc<Mutex<DesktopState>>>();
            let val = state.lock().unwrap().pending_retired_labels.is_empty();
            val
        };
        if pending_empty {
            break;
        }
        tokio::time::sleep(Duration::from_millis(40)).await;
    }

    let (ping_rec, _, _) = execute_top_frame_ipc_probe(
        app,
        control_port,
        InvokeProbeSpec {
            req_id: "sup-clr-winner-seq3-ping",
            window_label: "main-ep-3",
            transport: "postMessage",
            command: "ipc_transport_ping",
            args_json: serde_json::json!({}),
            override_key: None,
        },
    )
    .await?;
    if ping_rec.decision_layer != "handler-admitted" {
        return Err("Winning main-ep-3 not usable".to_string());
    }

    let (final_seq, pending_left) = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let guard = state.lock().unwrap();
        (guard.committed_seq, guard.pending_retired_labels.len())
    };
    if final_seq != 3 || pending_left != 0 {
        return Err(format!(
            "Expected final_seq=3 and pending_retired_labels=0, got seq={final_seq}, pending={pending_left}"
        ));
    }

    Ok(serde_json::json!({
        "scenario": "supersession-clear-then-save",
        "status": "passed",
        "sequenceProgression": [1, 2, 3],
        "finalCommittedSeq": final_seq,
        "pendingRetiredRemaining": pending_left,
        "setupEp1Destroyed": is_physically_destroyed(app, "setup-ep-1"),
        "setupEp2Destroyed": is_physically_destroyed(app, "setup-ep-2"),
        "winnerWindow": "main-ep-3",
    }))
}

async fn run_restart_scenario(
    app: &AppHandle<Wry>,
    transition_kind: &str,
    persistent_across_restart: bool,
) -> Result<serde_json::Value, String> {
    let (control_port, user_data_dir, external_console_origin) = {
        let cli_target = app
            .try_state::<SelftestRuntimeConfig>()
            .and_then(|c| c.target_origin.clone())
            .filter(|s| !s.trim().is_empty());
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let guard = state.lock().unwrap();
        let ext = cli_target.or_else(|| {
            std::env::var("AGENTHUB_SELFTEST_TARGET_ORIGIN")
                .ok()
                .filter(|s| !s.trim().is_empty())
        });
        (
            guard.loopback_setup_port,
            guard.user_data_dir.clone(),
            ext,
        )
    };

    let target_origin = match external_console_origin {
        Some(o) => o,
        None => spawn_mock_agenthub_server("RESTART").origin,
    };

    let existing_lock = read_restart_once_lock(&user_data_dir);

    if existing_lock.is_none() {
        // =========================================================
        // Process 1 (`oldPid`): trigger transition + Stage C3 restart!
        // =========================================================
        match transition_kind {
            "T-Save" => {
                wait_for_active_window_ready(app, "setup-ep-1", control_port).await?;
                {
                    let state = app.state::<Arc<Mutex<DesktopState>>>();
                    state.lock().unwrap().close_test_modes.insert(
                        "setup-ep-1".to_string(),
                        CloseTestMode::PersistentDestroyFailure,
                    );
                }
                let _ = execute_top_frame_ipc_probe(
                    app,
                    control_port,
                    InvokeProbeSpec {
                        req_id: "restart-p1-tsave",
                        window_label: "setup-ep-1",
                        transport: "postMessage",
                        command: "save_server_url",
                        args_json: serde_json::json!({ "value": target_origin }),
                        override_key: None,
                    },
                )
                .await?;
            }
            "T-TrayReopen" => {
                // Process 1 started with stored `target_origin` (`main-ep-1` active)!
                wait_for_active_window_ready(app, "main-ep-1", control_port).await?;
                {
                    let state = app.state::<Arc<Mutex<DesktopState>>>();
                    state.lock().unwrap().close_test_modes.insert(
                        "main-ep-1".to_string(),
                        CloseTestMode::PersistentDestroyFailure,
                    );
                }
                let _ = trigger_tray_reopen_setup(app);
            }
            "T-SetupClear" => {
                // Process 1 started with stored `target_origin` (`main-ep-1`), opens Setup cleanly, then `clear_server_url()` hits Stage C3!
                wait_for_active_window_ready(app, "main-ep-1", control_port).await?;
                let setup_seq = trigger_tray_reopen_setup(app);
                let setup_label = format!("setup-ep-{setup_seq}");
                wait_for_active_window_ready(app, &setup_label, control_port).await?;
                wait_until_destroyed(app, "main-ep-1", 3_000).await?;
                {
                    let state = app.state::<Arc<Mutex<DesktopState>>>();
                    state.lock().unwrap().close_test_modes.insert(
                        setup_label.clone(),
                        CloseTestMode::PersistentDestroyFailure,
                    );
                }
                let _ = execute_top_frame_ipc_probe(
                    app,
                    control_port,
                    InvokeProbeSpec {
                        req_id: "restart-p1-tclear",
                        window_label: &setup_label,
                        transport: "postMessage",
                        command: "clear_server_url",
                        args_json: serde_json::json!({}),
                        override_key: None,
                    },
                )
                .await?;
            }
            other => return Err(format!("Unsupported restart transition: {other}")),
        }

        // Wait up to 15s for Stage C1 (200ms) + Stage C2 (2x250ms) -> Stage C3 `AppHandle::restart()`!
        tokio::time::sleep(Duration::from_secs(15)).await;
        return Err("Process 1 did not restart within 15s".to_string());
    }

    // =========================================================
    // Process 2 (`newPid`, after `AppHandle::restart()`):
    // =========================================================
    let lock_rec = existing_lock.unwrap();
    let old_pid_absent = wait_until_pid_absent_async(lock_rec.old_pid, 6_000).await;
    if !old_pid_absent {
        return Err(format!("Old PID {} still alive after restart!", lock_rec.old_pid));
    }

    if persistent_across_restart {
        // Re-trigger persistent destroy failure with `agenthub-restart-once.lock` ALREADY consumed -> bounded `app.exit(1)`!
        match transition_kind {
            "T-Save" | "T-TrayReopen" => {
                // Both `T-Save` and `T-TrayReopen` have `target_origin` stored on disk, so Process 2 booted into `main-ep-1`!
                wait_for_active_window_ready(app, "main-ep-1", control_port).await?;
                {
                    let state = app.state::<Arc<Mutex<DesktopState>>>();
                    state.lock().unwrap().close_test_modes.insert(
                        "main-ep-1".to_string(),
                        CloseTestMode::PersistentDestroyFailure,
                    );
                }
                let _ = trigger_tray_reopen_setup(app);
            }
            "T-SetupClear" => {
                // `T-SetupClear` deleted `agenthub-desktop.json`, so Process 2 booted into `setup-ep-1`!
                wait_for_active_window_ready(app, "setup-ep-1", control_port).await?;
                {
                    let state = app.state::<Arc<Mutex<DesktopState>>>();
                    state.lock().unwrap().close_test_modes.insert(
                        "setup-ep-1".to_string(),
                        CloseTestMode::PersistentDestroyFailure,
                    );
                }
                let _ = execute_top_frame_ipc_probe(
                    app,
                    control_port,
                    InvokeProbeSpec {
                        req_id: "restart-p2-persistent-clear",
                        window_label: "setup-ep-1",
                        transport: "postMessage",
                        command: "clear_server_url",
                        args_json: serde_json::json!({}),
                        override_key: None,
                    },
                )
                .await?;
            }
            _ => {}
        }
        tokio::time::sleep(Duration::from_secs(15)).await;
        return Err("Persistent failure did not call app.exit(1) within 15s".to_string());
    }

    // Transient recovery verification: verify exact persistent startup target & live IPC `usable == true`!
    let active_labels: Vec<String> = app.webview_windows().keys().cloned().collect();
    let stored_on_disk = read_stored_server_url(&user_data_dir);

    match transition_kind {
        "T-Save" | "T-TrayReopen" => {
            // Both `T-Save` (wrote O_k) and `T-TrayReopen` (preserved O_k) MUST land on `Console(O_k)` (`main-ep-1`)!
            if stored_on_disk.as_deref() != Some(target_origin.as_str()) {
                return Err(format!(
                    "{transition_kind} restart disk mismatch: expected {target_origin}, got {stored_on_disk:?}"
                ));
            }
            wait_for_active_window_ready(app, "main-ep-1", control_port).await?;
            let (ping, _, _) = execute_top_frame_ipc_probe(
                app,
                control_port,
                InvokeProbeSpec {
                    req_id: "restart-p2-usable-console-ping",
                    window_label: "main-ep-1",
                    transport: "postMessage",
                    command: "ipc_transport_ping",
                    args_json: serde_json::json!({}),
                    override_key: None,
                },
            )
            .await?;
            if ping.decision_layer != "handler-admitted" || ping.outcome != "ok" {
                return Err(format!("{transition_kind} restarted Console not usable: {ping:?}"));
            }
            Ok(serde_json::json!({
                "scenario": format!("restart-transient-{transition_kind}"),
                "status": "usable",
                "transitionKind": transition_kind,
                "oldPid": lock_rec.old_pid,
                "newPid": std::process::id(),
                "oldPidAbsent": old_pid_absent,
                "activeWindowsAfterRestart": active_labels,
                "persistentTargetRole": "Console",
                "persistentTargetOrigin": target_origin,
                "storedServerUrlOnDisk": stored_on_disk,
                "usableProof": ping,
            }))
        }
        "T-SetupClear" => {
            // `T-SetupClear` deleted `agenthub-desktop.json`, so cold restart MUST land on empty `Setup` (`setup-ep-1`)!
            if stored_on_disk.is_some() || desktop_config_path(&user_data_dir).exists() {
                return Err("T-SetupClear restart must have empty disk config".to_string());
            }
            wait_for_active_window_ready(app, "setup-ep-1", control_port).await?;
            let (cfg_rec, cfg_val, _) = execute_top_frame_ipc_probe(
                app,
                control_port,
                InvokeProbeSpec {
                    req_id: "restart-p2-usable-setup-get-config",
                    window_label: "setup-ep-1",
                    transport: "postMessage",
                    command: "get_config",
                    args_json: serde_json::json!({}),
                    override_key: None,
                },
            )
            .await?;
            if cfg_rec.decision_layer != "handler-admitted"
                || cfg_val.get("requiresSetup").and_then(|v| v.as_bool()) != Some(true)
                || !cfg_val.get("consoleUrl").unwrap_or(&serde_json::Value::Null).is_null()
            {
                return Err(format!("T-SetupClear restarted Setup not usable: {cfg_rec:?} {cfg_val}"));
            }
            Ok(serde_json::json!({
                "scenario": "restart-transient-T-SetupClear",
                "status": "usable",
                "transitionKind": "T-SetupClear",
                "oldPid": lock_rec.old_pid,
                "newPid": std::process::id(),
                "oldPidAbsent": old_pid_absent,
                "activeWindowsAfterRestart": active_labels,
                "persistentTargetRole": "Setup",
                "storedServerUrlOnDisk": serde_json::Value::Null,
                "usableProof": cfg_rec,
            }))
        }
        other => Err(format!("Unexpected transition {other}")),
    }
}

async fn run_window_build_recovery_check(app: &AppHandle<Wry>) -> Result<serde_json::Value, String> {
    let (control_port, user_data_dir) = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let guard = state.lock().unwrap();
        (guard.loopback_setup_port, guard.user_data_dir.clone())
    };
    let lock_rec = read_restart_once_lock(&user_data_dir)
        .ok_or_else(|| "Expected restart-once lock on window-build-transient Process 2".to_string())?;
    let old_pid_absent = wait_until_pid_absent_async(lock_rec.old_pid, 6_000).await;
    if !old_pid_absent {
        return Err("Old PID still alive after window-build-transient restart".to_string());
    }
    let desired = {
        let state = app.state::<Arc<Mutex<DesktopState>>>();
        let val = state.lock().unwrap().desired_visible_role.clone();
        val
    };
    let label = match desired {
        DesiredVisibleRole::Setup => "setup-ep-1",
        DesiredVisibleRole::Console { .. } => "main-ep-1",
    };
    wait_for_active_window_ready(app, label, control_port).await?;
    let (ping, _, _) = execute_top_frame_ipc_probe(
        app,
        control_port,
        InvokeProbeSpec {
            req_id: "window-build-recovered-ping",
            window_label: label,
            transport: "postMessage",
            command: "ipc_transport_ping",
            args_json: serde_json::json!({}),
            override_key: None,
        },
    )
    .await?;
    if ping.decision_layer != "handler-admitted" {
        return Err(format!("Window build recovery ping failed: {ping:?}"));
    }
    Ok(serde_json::json!({
        "scenario": "window-build-transient",
        "status": "usable",
        "oldPid": lock_rec.old_pid,
        "newPid": std::process::id(),
        "oldPidAbsent": old_pid_absent,
        "usableWindow": label,
        "usableProof": ping,
    }))
}
