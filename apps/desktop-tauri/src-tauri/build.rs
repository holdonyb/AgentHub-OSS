const COMMANDS: &[&str] = &[
    "get_config",
    "save_server_url",
    "clear_server_url",
    "show_main",
    "show_island",
    "open_external_console",
    "ipc_transport_ping",
];

fn main() {
    tauri_build::try_build(
        tauri_build::Attributes::new().app_manifest(tauri_build::AppManifest::new().commands(COMMANDS)),
    )
    .expect("failed to run tauri-build");
}
