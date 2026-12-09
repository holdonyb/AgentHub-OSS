use std::fs;
use std::path::{Path, PathBuf};
use std::str::FromStr;

use serde::{Deserialize, Serialize};
use tauri::webview::{PermissionKind, PermissionResponse};
use url::Url;

pub const CONFIG_FILENAME: &str = "agenthub-desktop.json";
pub const RESTART_ONCE_LOCK_FILENAME: &str = "agenthub-restart-once.lock";
pub const DEFAULT_CONSOLE_URL: &str = "https://agenthub.example.com";

pub const ALLOWED_CONSOLE_PERMISSIONS: &[&str] = &[
    "media",
    "clipboard-sanitized-write",
    "clipboard-read",
    "notifications",
    "fullscreen",
    "pointerLock",
    "keyboardLock",
];

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum StartupConsoleSource {
    Argv,
    DesktopEnv,
    PublicEnv,
    Stored,
    Setup,
}

impl StartupConsoleSource {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Argv => "argv",
            Self::DesktopEnv => "desktop_env",
            Self::PublicEnv => "public_env",
            Self::Stored => "stored",
            Self::Setup => "setup",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct StartupConsoleTarget {
    pub source: StartupConsoleSource,
    pub console_url: Option<String>,
    pub locked: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ConsoleView {
    Main,
    Island,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ClearDiskOutcome {
    Absent,
    Removed,
}

impl ClearDiskOutcome {
    pub fn side_effects_count(&self) -> u32 {
        match self {
            Self::Absent => 0,
            Self::Removed => 1,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RestartOnceLockRecord {
    pub reason: String,
    pub old_pid: u32,
    pub created_at_ms: u128,
    pub transition_kind: String,
    pub committed_seq: u64,
}

fn parse_ipv4_octets(hostname: &str) -> Option<[u8; 4]> {
    let parts: Vec<&str> = hostname.split('.').collect();
    if parts.len() != 4 {
        return None;
    }
    let mut octets = [0u8; 4];
    for (idx, part) in parts.iter().enumerate() {
        if part.is_empty() || !part.bytes().all(|b| b.is_ascii_digit()) {
            return None;
        }
        let val: u16 = part.parse().ok()?;
        if val > 255 {
            return None;
        }
        octets[idx] = val as u8;
    }
    Some(octets)
}

pub fn is_allowed_insecure_host(hostname: &str) -> bool {
    let normalized = hostname
        .trim()
        .to_ascii_lowercase()
        .trim_start_matches('[')
        .trim_end_matches(']')
        .to_string();
    if normalized.is_empty() {
        return false;
    }
    if normalized == "localhost" || normalized == "127.0.0.1" || normalized == "::1" {
        return true;
    }
    if (normalized.len() > ".local".len() && normalized.ends_with(".local"))
        || (normalized.len() > ".ts.net".len() && normalized.ends_with(".ts.net"))
    {
        return true;
    }
    if let Some([a, b, _, _]) = parse_ipv4_octets(&normalized) {
        if a == 10 {
            return true;
        }
        if a == 172 && (16..=31).contains(&b) {
            return true;
        }
        if a == 192 && b == 168 {
            return true;
        }
        if a == 100 && (64..=127).contains(&b) {
            return true;
        }
    }
    false
}

pub fn format_url_origin(url: &Url) -> Option<String> {
    let scheme = url.scheme();
    if scheme != "http" && scheme != "https" {
        return None;
    }
    let host = url.host_str()?;
    let port_suffix = url.port().map(|p| format!(":{p}")).unwrap_or_default();
    Some(format!("{scheme}://{host}{port_suffix}"))
}

pub fn normalize_server_url(value: Option<&str>) -> Option<String> {
    let raw = value?.trim();
    if raw.is_empty() {
        return None;
    }
    // Explicitly reject any query or fragment, including bare '?', '#', '?#'
    if raw.contains('?') || raw.contains('#') {
        return None;
    }
    let parsed = Url::parse(raw).ok()?;
    if parsed.scheme() != "http" && parsed.scheme() != "https" {
        return None;
    }
    let host = parsed.host_str()?;
    if host.is_empty() {
        return None;
    }
    if !parsed.username().is_empty()
        || parsed.password().is_some()
        || parsed.query().is_some()
        || parsed.fragment().is_some()
    {
        return None;
    }
    if parsed.path() != "" && parsed.path() != "/" {
        return None;
    }
    if parsed.scheme() == "http" && !is_allowed_insecure_host(host) {
        return None;
    }
    format_url_origin(&parsed)
}

pub fn extract_argv_url(argv: &[String]) -> Option<String> {
    argv.iter()
        .map(|s| s.trim())
        .find_map(|s| s.strip_prefix("--url=").map(|v| v.to_string()))
}

pub fn resolve_startup_console_target(
    argv: &[String],
    desktop_env_url: Option<&str>,
    public_env_url: Option<&str>,
    stored_url: Option<&str>,
) -> StartupConsoleTarget {
    let argv_candidate = extract_argv_url(argv);
    let candidates: [(StartupConsoleSource, Option<&str>, bool); 4] = [
        (StartupConsoleSource::Argv, argv_candidate.as_deref(), true),
        (StartupConsoleSource::DesktopEnv, desktop_env_url, true),
        (StartupConsoleSource::PublicEnv, public_env_url, true),
        (StartupConsoleSource::Stored, stored_url, false),
    ];

    for (source, candidate, locked) in candidates {
        if let Some(console_url) = normalize_server_url(candidate) {
            return StartupConsoleTarget {
                source,
                console_url: Some(console_url),
                locked,
            };
        }
    }

    StartupConsoleTarget {
        source: StartupConsoleSource::Setup,
        console_url: None,
        locked: false,
    }
}

pub fn build_designated_setup_url(loopback_port: u16) -> String {
    format!("http://127.0.0.1:{loopback_port}/__agenthub_setup")
}

pub fn build_setup_remote_pattern(loopback_port: u16) -> String {
    format!("{}?{{}}#{{}}", build_designated_setup_url(loopback_port))
}

pub fn build_console_url(base_origin: &str, view: ConsoleView) -> Result<Url, String> {
    let mut url = Url::parse(base_origin).map_err(|e| format!("Invalid console URL: {e}"))?;
    if view == ConsoleView::Island {
        url.query_pairs_mut().append_pair("view", "island");
    }
    Ok(url)
}

pub fn is_trusted_setup_navigation(target_url: &str, designated_setup_url: &str) -> bool {
    !designated_setup_url.is_empty() && target_url == designated_setup_url
}

pub fn is_trusted_console_navigation(target_url: &str, console_origin: &str) -> bool {
    let Ok(target) = Url::parse(target_url) else {
        return false;
    };
    let Ok(configured) = Url::parse(console_origin) else {
        return false;
    };
    if target.scheme() != "http" && target.scheme() != "https" {
        return false;
    }
    let Some(target_origin) = format_url_origin(&target) else {
        return false;
    };
    let Some(configured_origin) = format_url_origin(&configured) else {
        return false;
    };
    if target_origin != configured_origin {
        return false;
    }
    let pathname = target.path();
    if pathname == "/chief" || pathname.starts_with("/chief/") {
        return false;
    }
    true
}

pub fn is_allowed_console_permission_request(
    permission: &str,
    requesting_url: Option<&str>,
    console_origin: Option<&str>,
) -> bool {
    let (Some(req_url), Some(origin)) = (requesting_url, console_origin) else {
        return false;
    };
    if !ALLOWED_CONSOLE_PERMISSIONS.contains(&permission) {
        return false;
    }
    is_trusted_console_navigation(req_url, origin)
}

pub fn map_permission_kind_to_electron_name(kind: PermissionKind) -> Option<&'static str> {
    match kind {
        PermissionKind::Microphone
        | PermissionKind::Camera
        | PermissionKind::DisplayCapture
        | PermissionKind::Autoplay => Some("media"),
        PermissionKind::ClipboardRead => Some("clipboard-read"),
        PermissionKind::Notifications => Some("notifications"),
        PermissionKind::PointerLock => Some("pointerLock"),
        _ => None,
    }
}

pub fn evaluate_webview_permission(
    is_console_role: bool,
    retired: bool,
    tainted: bool,
    current_url: Option<&str>,
    console_origin: Option<&str>,
    kind: PermissionKind,
) -> PermissionResponse {
    if !is_console_role || retired || tainted {
        return PermissionResponse::Deny;
    }
    let Some(perm_name) = map_permission_kind_to_electron_name(kind) else {
        return PermissionResponse::Deny;
    };
    if is_allowed_console_permission_request(perm_name, current_url, console_origin) {
        PermissionResponse::Allow
    } else {
        PermissionResponse::Deny
    }
}

pub fn desktop_config_path(user_data_dir: &Path) -> PathBuf {
    user_data_dir.join(CONFIG_FILENAME)
}

pub fn desktop_temp_config_path(user_data_dir: &Path, req_id: &str) -> Result<PathBuf, String> {
    let sanitized: String = req_id
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || c == '.' || c == '_' || c == '-' {
                c
            } else {
                '_'
            }
        })
        .collect();
    if sanitized.is_empty() {
        return Err("Empty reqId for temporary config file".to_string());
    }
    Ok(user_data_dir.join(format!("{CONFIG_FILENAME}.{sanitized}.tmp")))
}

#[derive(Debug, Serialize, Deserialize)]
struct StoredDesktopConfig {
    #[serde(rename = "serverUrl")]
    server_url: Option<String>,
}

pub fn read_stored_server_url(user_data_dir: &Path) -> Option<String> {
    let path = desktop_config_path(user_data_dir);
    let raw = fs::read_to_string(path).ok()?;
    let parsed: StoredDesktopConfig = serde_json::from_str(&raw).ok()?;
    normalize_server_url(parsed.server_url.as_deref())
}

pub fn stage_temp_server_url(
    user_data_dir: &Path,
    normalized_origin: &str,
    req_id: &str,
) -> Result<PathBuf, String> {
    let checked = normalize_server_url(Some(normalized_origin))
        .ok_or_else(|| "Invalid AgentHub server URL".to_string())?;
    fs::create_dir_all(user_data_dir)
        .map_err(|e| format!("Failed to create user data directory: {e}"))?;
    let temp_path = desktop_temp_config_path(user_data_dir, req_id)?;
    let body = format!(
        "{}\n",
        serde_json::to_string_pretty(&serde_json::json!({ "serverUrl": checked }))
            .map_err(|e| e.to_string())?
    );
    fs::write(&temp_path, body.as_bytes())
        .map_err(|e| format!("Failed to write temporary desktop config: {e}"))?;
    Ok(temp_path)
}

pub fn commit_staged_server_url(user_data_dir: &Path, temp_path: &Path) -> Result<(), String> {
    let final_path = desktop_config_path(user_data_dir);
    fs::rename(temp_path, final_path)
        .map_err(|e| format!("Failed to atomically rename desktop config: {e}"))
}

pub fn clear_stored_server_url(
    user_data_dir: &Path,
    inject_io_error: bool,
) -> Result<ClearDiskOutcome, String> {
    if inject_io_error {
        return Err("Injected clear_server_url I/O failure".to_string());
    }
    let final_path = desktop_config_path(user_data_dir);
    if !final_path.exists() {
        return Ok(ClearDiskOutcome::Absent);
    }
    fs::remove_file(&final_path)
        .map_err(|e| format!("Failed to remove stored desktop config: {e}"))?;
    Ok(ClearDiskOutcome::Removed)
}

pub fn restart_once_lock_path(user_data_dir: &Path) -> PathBuf {
    user_data_dir.join(RESTART_ONCE_LOCK_FILENAME)
}

pub fn read_restart_once_lock(user_data_dir: &Path) -> Option<RestartOnceLockRecord> {
    let raw = fs::read_to_string(restart_once_lock_path(user_data_dir)).ok()?;
    serde_json::from_str(&raw).ok()
}

pub fn try_acquire_restart_once_lock(
    user_data_dir: &Path,
    record: &RestartOnceLockRecord,
) -> Result<bool, String> {
    fs::create_dir_all(user_data_dir).map_err(|e| e.to_string())?;
    let lock_path = restart_once_lock_path(user_data_dir);
    if lock_path.exists() {
        return Ok(false);
    }
    let json = serde_json::to_string_pretty(record).map_err(|e| e.to_string())?;
    match fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&lock_path)
    {
        Ok(mut file) => {
            use std::io::Write;
            file.write_all(json.as_bytes()).map_err(|e| e.to_string())?;
            file.sync_all().map_err(|e| e.to_string())?;
            Ok(true)
        }
        Err(err) if err.kind() == std::io::ErrorKind::AlreadyExists => Ok(false),
        Err(err) => Err(err.to_string()),
    }
}

pub fn verify_tauri_utils_setup_url_pattern(loopback_port: u16, candidate_url: &str) -> bool {
    let pattern_str = build_setup_remote_pattern(loopback_port);
    let Ok(pattern) = tauri_utils::url::UrlPattern::from_str(&pattern_str) else {
        return false;
    };
    let Ok(parsed) = Url::parse(candidate_url) else {
        return false;
    };
    pattern.test(&parsed)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tauri_utils_urlpattern_matches_exact_setup_and_rejects_nonempty_query_or_hash() {
        let port = 45123;
        let base = build_designated_setup_url(port);
        assert!(verify_tauri_utils_setup_url_pattern(port, &base));

        // Non-empty query, non-empty hash, wrong path, or wrong origin are rejected at framework UrlPattern layer
        assert!(!verify_tauri_utils_setup_url_pattern(
            port,
            &format!("{base}?a=1")
        ));
        assert!(!verify_tauri_utils_setup_url_pattern(
            port,
            &format!("{base}#frag")
        ));
        assert!(!verify_tauri_utils_setup_url_pattern(
            port,
            "http://127.0.0.1:45123/__other"
        ));
        assert!(!verify_tauri_utils_setup_url_pattern(
            port,
            "http://127.0.0.1:45123/"
        ));

        // Bare delimiters (?, #, ?#) pass empty-group UrlPattern, so host literal string guard must reject them!
        assert!(verify_tauri_utils_setup_url_pattern(
            port,
            &format!("{base}?")
        ));
        assert!(verify_tauri_utils_setup_url_pattern(
            port,
            &format!("{base}#")
        ));
        assert!(verify_tauri_utils_setup_url_pattern(
            port,
            &format!("{base}?#")
        ));
        assert!(!is_trusted_setup_navigation(&format!("{base}?"), &base));
        assert!(!is_trusted_setup_navigation(&format!("{base}#"), &base));
        assert!(!is_trusted_setup_navigation(&format!("{base}?#"), &base));
        assert!(is_trusted_setup_navigation(&base, &base));
    }

    #[test]
    fn normalizes_allowed_server_urls_and_rejects_invalid_inputs() {
        assert_eq!(
            normalize_server_url(Some(" https://agenthub.example.com/ ")),
            Some("https://agenthub.example.com".to_string())
        );
        assert_eq!(
            normalize_server_url(Some("http://127.0.0.1:43080/")),
            Some("http://127.0.0.1:43080".to_string())
        );
        assert_eq!(
            normalize_server_url(Some("http://[::1]:43080")),
            Some("http://[::1]:43080".to_string())
        );
        assert_eq!(
            normalize_server_url(Some("http://100.99.254.119:8019")),
            Some("http://100.99.254.119:8019".to_string())
        );
        assert_eq!(
            normalize_server_url(Some("http://worker.tail1234.ts.net:8019")),
            Some("http://worker.tail1234.ts.net:8019".to_string())
        );

        for invalid in [
            "",
            "http://agenthub.example.com",
            "http://172.15.0.1:8019",
            "http://172.32.0.1:8019",
            "http://100.63.255.255:8019",
            "http://100.128.0.1:8019",
            "https://user:pass@agenthub.example.com",
            "https://agenthub.example.com/subpath",
            "https://agenthub.example.com?",
            "https://agenthub.example.com#",
            "https://agenthub.example.com?#",
            "https://agenthub.example.com?a=1",
            "https://agenthub.example.com#frag",
        ] {
            assert_eq!(normalize_server_url(Some(invalid)), None, "should reject {invalid}");
        }
    }

    #[test]
    fn console_navigation_blocks_chief_and_allows_chiefly_and_island() {
        let origin = "http://127.0.0.1:43080";
        assert!(is_trusted_console_navigation(
            "http://127.0.0.1:43080/?view=island",
            origin
        ));
        assert!(is_trusted_console_navigation(
            "http://127.0.0.1:43080/chiefly",
            origin
        ));
        assert!(!is_trusted_console_navigation(
            "http://127.0.0.1:43080/chief",
            origin
        ));
        assert!(!is_trusted_console_navigation(
            "http://127.0.0.1:43080/chief/room",
            origin
        ));
        assert!(!is_trusted_console_navigation(
            "http://127.0.0.1:49999/",
            origin
        ));
    }

    #[test]
    fn atomic_temp_config_and_clear_outcomes_match_spec() {
        let dir = std::env::temp_dir().join(format!(
            "agenthub_tauri_cfg_test_{}_{}",
            std::process::id(),
            1001
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        assert_eq!(
            clear_stored_server_url(&dir, false).unwrap(),
            ClearDiskOutcome::Absent
        );
        assert!(clear_stored_server_url(&dir, true).is_err());

        let tmp = stage_temp_server_url(&dir, "http://127.0.0.1:43080", "req-test-1").unwrap();
        assert_eq!(read_stored_server_url(&dir), None);
        commit_staged_server_url(&dir, &tmp).unwrap();
        assert_eq!(
            read_stored_server_url(&dir),
            Some("http://127.0.0.1:43080".to_string())
        );
        assert!(clear_stored_server_url(&dir, true).is_err());
        assert_eq!(
            read_stored_server_url(&dir),
            Some("http://127.0.0.1:43080".to_string())
        );
        assert_eq!(
            clear_stored_server_url(&dir, false).unwrap(),
            ClearDiskOutcome::Removed
        );
        assert_eq!(read_stored_server_url(&dir), None);

        let _ = fs::remove_dir_all(&dir);
    }
}
