use std::collections::BTreeMap;
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use url::Url;

use crate::config::format_url_origin;

pub const MAX_DESKTOP_PACKAGE_BYTES: u64 = 600 * 1024 * 1024; // 629_145_600
const MAX_SAFE_JS_INTEGER: u64 = 9_007_199_254_740_991;
const KNOWN_PLATFORM_KEYS: &[&str] = &["win-x64", "macos-arm64", "macos-x64"];

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DesktopUpdatePackage {
    pub filename: String,
    pub sha256: String,
    pub size: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DesktopUpdatesManifest {
    pub version: String,
    pub tag: String,
    pub packages: BTreeMap<String, DesktopUpdatePackage>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "status", rename_all = "kebab-case")]
pub enum DesktopUpdateCheckResult {
    UpdateAvailable {
        #[serde(rename = "currentVersion")]
        current_version: String,
        #[serde(rename = "latestVersion")]
        latest_version: String,
        tag: String,
        #[serde(rename = "platformKey")]
        platform_key: Option<String>,
        #[serde(rename = "packageInfo")]
        package_info: Option<DesktopUpdatePackage>,
        #[serde(rename = "updatesPageUrl")]
        updates_page_url: String,
        #[serde(rename = "packageDownloadUrl")]
        package_download_url: Option<String>,
    },
    UpToDate {
        #[serde(rename = "currentVersion")]
        current_version: String,
        #[serde(rename = "latestVersion")]
        latest_version: String,
        #[serde(rename = "updatesPageUrl")]
        updates_page_url: String,
    },
    Error {
        error: String,
    },
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedSemver {
    major: u64,
    minor: u64,
    patch: u64,
    prerelease: Vec<String>,
}

pub fn is_allowed_update_origin(raw_url: Option<&str>) -> Option<String> {
    let trimmed = raw_url?.trim();
    if trimmed.is_empty() {
        return None;
    }
    let parsed = Url::parse(trimmed).ok()?;
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return None;
    }
    let host = parsed.host_str()?.trim().to_ascii_lowercase();
    if host.is_empty() {
        return None;
    }
    if parsed.scheme() == "https" {
        return format_url_origin(&parsed);
    }
    if parsed.scheme() == "http" && (host == "localhost" || host == "127.0.0.1") {
        return format_url_origin(&parsed);
    }
    None
}

pub fn parse_semver_strict(raw: &str) -> Option<ParsedSemver> {
    let cleaned = raw.trim().strip_prefix('v').unwrap_or(raw.trim());
    if cleaned.is_empty() {
        return None;
    }
    let (core, prerelease_opt) = match cleaned.split_once('-') {
        Some((c, p)) => (c, Some(p)),
        None => (cleaned, None),
    };
    if core.contains('+') {
        return None;
    }
    let nums: Vec<&str> = core.split('.').collect();
    if nums.len() != 3 {
        return None;
    }
    let parse_num = |s: &str| -> Option<u64> {
        if s.is_empty() || !s.bytes().all(|b| b.is_ascii_digit()) {
            return None;
        }
        if s.len() > 1 && s.starts_with('0') {
            return None;
        }
        s.parse::<u64>().ok()
    };
    let major = parse_num(nums[0])?;
    let minor = parse_num(nums[1])?;
    let patch = parse_num(nums[2])?;
    let prerelease = if let Some(pre) = prerelease_opt {
        if pre.is_empty()
            || !pre
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'.' || b == b'-')
        {
            return None;
        }
        let parts: Vec<String> = pre
            .split('.')
            .filter(|s| !s.is_empty())
            .map(|s| s.to_string())
            .collect();
        if parts.is_empty() || pre.split('.').any(|s| s.is_empty()) {
            return None;
        }
        parts
    } else {
        Vec::new()
    };

    Some(ParsedSemver {
        major,
        minor,
        patch,
        prerelease,
    })
}

pub fn compare_semver(left_raw: &str, right_raw: &str) -> Result<i32, String> {
    let left = parse_semver_strict(left_raw)
        .ok_or_else(|| format!("无效的版本号格式: {left_raw} vs {right_raw}"))?;
    let right = parse_semver_strict(right_raw)
        .ok_or_else(|| format!("无效的版本号格式: {left_raw} vs {right_raw}"))?;
    if left.major != right.major {
        return Ok(if left.major > right.major { 1 } else { -1 });
    }
    if left.minor != right.minor {
        return Ok(if left.minor > right.minor { 1 } else { -1 });
    }
    if left.patch != right.patch {
        return Ok(if left.patch > right.patch { 1 } else { -1 });
    }
    if left.prerelease.is_empty() && right.prerelease.is_empty() {
        return Ok(0);
    }
    if left.prerelease.is_empty() {
        return Ok(1);
    }
    if right.prerelease.is_empty() {
        return Ok(-1);
    }
    let limit = left.prerelease.len().max(right.prerelease.len());
    for i in 0..limit {
        let Some(l_part) = left.prerelease.get(i) else {
            return Ok(-1);
        };
        let Some(r_part) = right.prerelease.get(i) else {
            return Ok(1);
        };
        if l_part == r_part {
            continue;
        }
        let l_num = if l_part.bytes().all(|b| b.is_ascii_digit()) {
            l_part.parse::<u64>().ok()
        } else {
            None
        };
        let r_num = if r_part.bytes().all(|b| b.is_ascii_digit()) {
            r_part.parse::<u64>().ok()
        } else {
            None
        };
        match (l_num, r_num) {
            (Some(ln), Some(rn)) => return Ok(if ln > rn { 1 } else { -1 }),
            (Some(_), None) => return Ok(-1),
            (None, Some(_)) => return Ok(1),
            (None, None) => return Ok(if l_part > r_part { 1 } else { -1 }),
        }
    }
    Ok(0)
}

pub fn is_valid_sha256_hex(value: &str) -> bool {
    let trimmed = value.trim();
    trimmed.len() == 64 && trimmed.bytes().all(|b| b.is_ascii_hexdigit())
}

pub fn is_safe_desktop_filename(value: &str) -> bool {
    let trimmed = value.trim();
    if trimmed.is_empty()
        || trimmed.contains("..")
        || trimmed.contains('/')
        || trimmed.contains('\\')
    {
        return false;
    }
    let Some(rest) = trimmed.strip_prefix("AgentHub-") else {
        return false;
    };
    let stem = rest
        .strip_suffix(".exe")
        .or_else(|| rest.strip_suffix(".dmg"))
        .or_else(|| rest.strip_suffix(".zip"));
    let Some(stem) = stem else {
        return false;
    };
    !stem.is_empty()
        && stem
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'.' || b == b'_' || b == b'-')
}

pub fn validate_package_size_value(val: &serde_json::Value) -> Option<u64> {
    if !val.is_u64() {
        return None;
    }
    let size = val.as_u64()?;
    if size == 0 || size > MAX_DESKTOP_PACKAGE_BYTES || size > MAX_SAFE_JS_INTEGER {
        return None;
    }
    Some(size)
}

pub fn current_desktop_platform_key() -> Option<&'static str> {
    #[cfg(all(target_os = "windows", target_arch = "x86_64"))]
    {
        return Some("win-x64");
    }
    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
    {
        return Some("macos-arm64");
    }
    #[cfg(all(target_os = "macos", target_arch = "x86_64"))]
    {
        return Some("macos-x64");
    }
    #[allow(unreachable_code)]
    None
}

pub fn validate_desktop_updates_manifest(
    payload: &serde_json::Value,
) -> Result<DesktopUpdatesManifest, String> {
    let obj = payload
        .as_object()
        .ok_or_else(|| "更新清单格式无效".to_string())?;
    let raw_version = obj
        .get("version")
        .and_then(|v| v.as_str())
        .map(|s| s.trim())
        .unwrap_or("");
    if raw_version.is_empty()
        || raw_version.starts_with('v')
        || parse_semver_strict(raw_version).is_none()
    {
        return Err("更新清单中的版本号无效".to_string());
    }
    let raw_tag = obj
        .get("tag")
        .and_then(|v| v.as_str())
        .map(|s| s.trim())
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
        .unwrap_or_else(|| format!("v{raw_version}"));
    let raw_packages = obj
        .get("packages")
        .and_then(|v| v.as_object())
        .ok_or_else(|| "更新清单缺少平台安装包信息".to_string())?;

    let mut validated = BTreeMap::new();
    for &key in KNOWN_PLATFORM_KEYS {
        let Some(entry) = raw_packages.get(key) else {
            continue;
        };
        if entry.is_null() {
            continue;
        }
        let pkg = entry
            .as_object()
            .ok_or_else(|| format!("更新清单中的 {key} 安装包条目无效"))?;
        let filename = pkg
            .get("filename")
            .and_then(|v| v.as_str())
            .filter(|s| is_safe_desktop_filename(s))
            .ok_or_else(|| format!("更新清单中的 {key} 文件名不安全或无效"))?;
        let sha256 = pkg
            .get("sha256")
            .and_then(|v| v.as_str())
            .filter(|s| is_valid_sha256_hex(s))
            .ok_or_else(|| format!("更新清单中的 {key} SHA-256 校验值格式无效"))?;
        let size_val = pkg
            .get("size")
            .ok_or_else(|| format!("更新清单中的 {key} 文件大小无效或超出 600 MiB 上限"))?;
        let size = validate_package_size_value(size_val)
            .ok_or_else(|| format!("更新清单中的 {key} 文件大小无效或超出 600 MiB 上限"))?;
        validated.insert(
            key.to_string(),
            DesktopUpdatePackage {
                filename: filename.trim().to_string(),
                sha256: sha256.trim().to_ascii_lowercase(),
                size,
            },
        );
    }

    if validated.is_empty() {
        return Err("更新清单未包含任何受支持的桌面平台安装包".to_string());
    }

    Ok(DesktopUpdatesManifest {
        version: raw_version.to_string(),
        tag: raw_tag,
        packages: validated,
    })
}

fn build_no_redirect_client(timeout: Duration) -> Result<reqwest::Client, String> {
    reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(timeout)
        .build()
        .map_err(|e| format!("Failed to construct HTTP client: {e}"))
}

pub async fn probe_agenthub_server(server_url: &str, timeout_ms: u64) -> Result<(), String> {
    let base = Url::parse(server_url).map_err(|_| "无效的服务器地址".to_string())?;
    let health_url = base
        .join("/healthz")
        .map_err(|_| "无效的健康检查地址".to_string())?;
    let client = build_no_redirect_client(Duration::from_millis(timeout_ms))?;
    let response = client
        .get(health_url)
        .header("Accept", "application/json")
        .send()
        .await
        .map_err(|_| "无法连接服务器，请检查地址、网络和 HTTPS 证书".to_string())?;
    let status = response.status();
    if status.is_redirection() {
        return Err("服务器健康检查拒绝重定向响应".to_string());
    }
    if !status.is_success() {
        return Err(format!("服务器健康检查失败（HTTP {}）", status.as_u16()));
    }
    Ok(())
}

pub async fn check_for_desktop_update(
    server_origin: Option<&str>,
    current_version: &str,
    platform_key_override: Option<&str>,
    timeout_ms: u64,
) -> DesktopUpdateCheckResult {
    let Some(origin) = is_allowed_update_origin(server_origin) else {
        return DesktopUpdateCheckResult::Error {
            error: "桌面更新检查仅支持 HTTPS 服务器地址（本地开发仅限 localhost）".to_string(),
        };
    };
    if parse_semver_strict(current_version).is_none() {
        return DesktopUpdateCheckResult::Error {
            error: format!("当前客户端版本号格式无效（{current_version}）"),
        };
    }

    let manifest_url = format!("{origin}/downloads/desktop/desktop-updates-manifest.json");
    let updates_page_url = format!("{origin}/updates/");
    let client = match build_no_redirect_client(Duration::from_millis(timeout_ms)) {
        Ok(c) => c,
        Err(error) => return DesktopUpdateCheckResult::Error { error },
    };

    let response = match client
        .get(&manifest_url)
        .header("Accept", "application/json")
        .header("Cache-Control", "no-cache")
        .send()
        .await
    {
        Ok(r) => r,
        Err(e) => {
            return DesktopUpdateCheckResult::Error {
                error: format!("无法连接服务器检查更新: {e}"),
            }
        }
    };

    if response.status().is_redirection() {
        return DesktopUpdateCheckResult::Error {
            error: "获取桌面更新清单失败（拒绝重定向响应）".to_string(),
        };
    }
    if !response.status().is_success() {
        return DesktopUpdateCheckResult::Error {
            error: format!("获取桌面更新清单失败（HTTP {}）", response.status().as_u16()),
        };
    }

    let raw_json: serde_json::Value = match response.json().await {
        Ok(v) => v,
        Err(e) => {
            return DesktopUpdateCheckResult::Error {
                error: format!("解析更新清单失败: {e}"),
            }
        }
    };

    let manifest = match validate_desktop_updates_manifest(&raw_json) {
        Ok(m) => m,
        Err(error) => return DesktopUpdateCheckResult::Error { error },
    };

    let cmp = match compare_semver(&manifest.version, current_version) {
        Ok(c) => c,
        Err(error) => return DesktopUpdateCheckResult::Error { error },
    };
    let clean_current = current_version
        .trim()
        .strip_prefix('v')
        .unwrap_or(current_version.trim())
        .to_string();

    if cmp <= 0 {
        return DesktopUpdateCheckResult::UpToDate {
            current_version: clean_current,
            latest_version: manifest.version,
            updates_page_url,
        };
    }

    let platform_key = platform_key_override
        .map(|s| s.to_string())
        .or_else(|| current_desktop_platform_key().map(|s| s.to_string()));
    let package_info = platform_key
        .as_ref()
        .and_then(|k| manifest.packages.get(k).cloned());
    let package_download_url = package_info
        .as_ref()
        .map(|pkg| format!("{origin}/downloads/desktop/{}", pkg.filename));

    DesktopUpdateCheckResult::UpdateAvailable {
        current_version: clean_current,
        latest_version: manifest.version,
        tag: manifest.tag,
        platform_key,
        package_info,
        updates_page_url,
        package_download_url,
    }
}

pub async fn download_verified_desktop_package(
    download_url: &str,
    package_info: &DesktopUpdatePackage,
    destination_dir: &Path,
    timeout_ms: u64,
) -> Result<PathBuf, String> {
    if is_allowed_update_origin(Some(download_url)).is_none() {
        return Err("安装包下载必须使用 HTTPS 地址（本地开发仅限 localhost）".to_string());
    }
    if !is_safe_desktop_filename(&package_info.filename) {
        return Err("安装包文件名无效".to_string());
    }
    if !is_valid_sha256_hex(&package_info.sha256) {
        return Err("安装包 SHA-256 校验值格式无效".to_string());
    }
    if package_info.size == 0 || package_info.size > MAX_DESKTOP_PACKAGE_BYTES {
        return Err("安装包文件大小无效或超出 600 MiB 上限".to_string());
    }

    let now_nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    let temp_path = destination_dir.join(format!(
        ".{}.{}.{}.part",
        package_info.filename,
        std::process::id(),
        now_nanos
    ));
    let final_path = destination_dir.join(&package_info.filename);

    let client = build_no_redirect_client(Duration::from_millis(timeout_ms))?;
    let mut response = client
        .get(download_url)
        .send()
        .await
        .map_err(|e| format!("下载桌面安装包失败: {e}"))?;

    if response.status().is_redirection() {
        return Err("下载桌面安装包失败（拒绝重定向响应）".to_string());
    }
    if !response.status().is_success() {
        return Err(format!(
            "下载桌面安装包失败（HTTP {}）",
            response.status().as_u16()
        ));
    }

    fs::create_dir_all(destination_dir)
        .map_err(|e| format!("创建下载目录失败: {e}"))?;

    let result: Result<PathBuf, String> = async {
        let mut file = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&temp_path)
            .map_err(|e| format!("无法创建临时安装包文件: {e}"))?;
        let mut hasher = Sha256::new();
        let mut received_bytes: u64 = 0;

        while let Some(chunk) = response
            .chunk()
            .await
            .map_err(|e| format!("读取安装包数据流失败: {e}"))?
        {
            if chunk.is_empty() {
                continue;
            }
            received_bytes = received_bytes.saturating_add(chunk.len() as u64);
            if received_bytes > package_info.size || received_bytes > MAX_DESKTOP_PACKAGE_BYTES {
                drop(file);
                return Err(format!(
                    "安装包大小校验不匹配（预期 {} 字节，已接收 {} 字节，超出上限）",
                    package_info.size, received_bytes
                ));
            }
            hasher.update(&chunk);
            file.write_all(&chunk)
                .map_err(|e| format!("写入临时安装包失败: {e}"))?;
        }

        file.sync_all()
            .map_err(|e| format!("刷新临时安装包失败: {e}"))?;
        drop(file);

        if received_bytes != package_info.size {
            return Err(format!(
                "安装包大小校验不匹配（预期 {} 字节，实际 {} 字节）",
                package_info.size, received_bytes
            ));
        }
        let digest_hex = hex::encode(hasher.finalize());
        if digest_hex != package_info.sha256.to_ascii_lowercase() {
            return Err("安装包 SHA-256 完整性校验未通过，已中止保存".to_string());
        }

        fs::rename(&temp_path, &final_path)
            .map_err(|e| format!("重命名已校验安装包失败: {e}"))?;
        Ok(final_path.clone())
    }
    .await;

    if result.is_err() {
        let _ = fs::remove_file(&temp_path);
    }

    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn enforces_stricter_update_origins_and_integer_sizes() {
        assert_eq!(
            is_allowed_update_origin(Some("https://hub.example.com/app")),
            Some("https://hub.example.com".to_string())
        );
        assert_eq!(
            is_allowed_update_origin(Some("http://localhost:43080")),
            Some("http://localhost:43080".to_string())
        );
        assert_eq!(
            is_allowed_update_origin(Some("http://127.0.0.1:8019")),
            Some("http://127.0.0.1:8019".to_string())
        );
        assert_eq!(is_allowed_update_origin(Some("http://10.0.0.12:8019")), None);
        assert_eq!(is_allowed_update_origin(Some("http://[::1]:8019")), None);
        assert_eq!(
            is_allowed_update_origin(Some("https://user:pass@hub.example.com")),
            None
        );

        assert_eq!(validate_package_size_value(&serde_json::json!(1)), Some(1));
        assert_eq!(
            validate_package_size_value(&serde_json::json!(MAX_DESKTOP_PACKAGE_BYTES)),
            Some(MAX_DESKTOP_PACKAGE_BYTES)
        );
        assert_eq!(validate_package_size_value(&serde_json::json!(0)), None);
        assert_eq!(validate_package_size_value(&serde_json::json!(-5)), None);
        assert_eq!(validate_package_size_value(&serde_json::json!(12.5)), None);
        assert_eq!(
            validate_package_size_value(&serde_json::json!(MAX_DESKTOP_PACKAGE_BYTES + 1)),
            None
        );

        assert!(is_safe_desktop_filename("AgentHub-1.4.2-x64.exe"));
        assert!(is_safe_desktop_filename("AgentHub-1.4.2-macos-arm64.dmg"));
        assert!(is_safe_desktop_filename("AgentHub-1.4.2-macos-arm64.zip"));
        assert!(!is_safe_desktop_filename("../AgentHub-1.4.2-x64.exe"));
        assert!(!is_safe_desktop_filename("AgentHub-1.4.2..exe"));
        assert!(!is_safe_desktop_filename("AgentHub-1.4.2.AppImage"));
    }
}
