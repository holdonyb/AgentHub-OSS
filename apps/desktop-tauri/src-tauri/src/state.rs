use std::collections::{BTreeMap, BTreeSet};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WindowRole {
    Setup,
    ConsoleMain,
    ConsoleIsland,
}

impl WindowRole {
    pub fn is_console(&self) -> bool {
        matches!(self, Self::ConsoleMain | Self::ConsoleIsland)
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "role", rename_all = "snake_case")]
pub enum DesiredVisibleRole {
    Setup,
    Console { origin: String },
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct EpochWindowState {
    pub label: String,
    pub role: WindowRole,
    pub epoch: u64,
    pub designated_url: String,
    pub initial_designated_seen: bool,
    pub tainted: bool,
    pub taint_reason: Option<String>,
    pub retired: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum CloseTestMode {
    Normal,
    PreventCloseAllowDestroy,
    DelayedAsyncDestroy { delay_ms: u64 },
    PersistentDestroyFailure,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct IpcAuditRecord {
    pub req_id: String,
    pub build_mode: String,
    pub transport: String,
    pub sender_frame_identity: String,
    pub observed_receiver_delivered: bool,
    pub observed_receiver_url: Option<String>,
    pub authoritative_decision_input: String,
    pub decision_layer: String,
    pub window_label: String,
    pub command: String,
    pub configured_origin: Option<String>,
    pub outcome: String,
    pub error_string: Option<String>,
    pub side_effects_observed: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HostHandlerObservation {
    pub req_id: String,
    pub window_label: String,
    pub command: String,
    pub observed_receiver_url: Option<String>,
    pub authoritative_decision_input: String,
    pub decision_layer: String,
    pub configured_origin: Option<String>,
    pub outcome: String,
    pub error_string: Option<String>,
    pub target_config_commits: u32,
    pub side_effects_observed: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RetirementStageEvent {
    pub seq: u64,
    pub transition_kind: String,
    pub label: String,
    pub stage: String,
    pub resolution: String,
    pub elapsed_ms: u64,
}

pub struct DesktopState {
    pub user_data_dir: PathBuf,
    pub startup_argv: Vec<String>,
    pub env_desktop_url: Option<String>,
    pub env_public_url: Option<String>,
    pub loopback_setup_port: u16,
    pub designated_setup_url: String,
    pub console_url: Option<String>,
    pub config_source: String,
    pub config_locked: bool,

    pub committed_seq: u64,
    pub desired_visible_role: DesiredVisibleRole,
    pub active_setup_epoch: Option<u64>,
    pub active_setup_label: Option<String>,
    pub active_console_epoch: Option<u64>,

    pub in_flight_setup_req_id: Option<String>,
    pub windows: BTreeMap<String, EpochWindowState>,
    pub pending_retired_labels: BTreeSet<String>,
    pub registered_capabilities: BTreeSet<String>,

    pub is_quitting: bool,
    pub selftest_enabled: bool,
    pub second_instance_focus_count: u32,
    pub opened_external_urls: Vec<String>,

    // Deterministic fault-injection hooks used strictly by self-test scenarios
    pub inject_url_read_failure_labels: BTreeSet<String>,
    pub inject_clear_io_error: bool,
    pub inject_window_build_failures_remaining: u32,
    pub allow_deviation_navigation_labels: BTreeSet<String>,
    pub close_test_modes: BTreeMap<String, CloseTestMode>,
    pub delay_retirement_continuation_seqs: BTreeMap<u64, u64>,
}

impl DesktopState {
    pub fn new(
        user_data_dir: PathBuf,
        startup_argv: Vec<String>,
        env_desktop_url: Option<String>,
        env_public_url: Option<String>,
        loopback_setup_port: u16,
        designated_setup_url: String,
        console_url: Option<String>,
        config_source: String,
        config_locked: bool,
        selftest_enabled: bool,
    ) -> Self {
        let desired_visible_role = match &console_url {
            Some(origin) => DesiredVisibleRole::Console {
                origin: origin.clone(),
            },
            None => DesiredVisibleRole::Setup,
        };
        Self {
            user_data_dir,
            startup_argv,
            env_desktop_url,
            env_public_url,
            loopback_setup_port,
            designated_setup_url,
            console_url,
            config_source,
            config_locked,
            committed_seq: 1,
            desired_visible_role,
            active_setup_epoch: None,
            active_setup_label: None,
            active_console_epoch: None,
            in_flight_setup_req_id: None,
            windows: BTreeMap::new(),
            pending_retired_labels: BTreeSet::new(),
            registered_capabilities: BTreeSet::new(),
            is_quitting: false,
            selftest_enabled,
            second_instance_focus_count: 0,
            opened_external_urls: Vec::new(),
            inject_url_read_failure_labels: BTreeSet::new(),
            inject_clear_io_error: false,
            inject_window_build_failures_remaining: 0,
            allow_deviation_navigation_labels: BTreeSet::new(),
            close_test_modes: BTreeMap::new(),
            delay_retirement_continuation_seqs: BTreeMap::new(),
        }
    }

    pub fn retire_all_existing_windows_into_pending(&mut self) {
        let mut to_retire = Vec::new();
        for (label, win) in self.windows.iter_mut() {
            if !win.retired {
                win.retired = true;
            }
            to_retire.push(label.clone());
        }
        for label in to_retire {
            self.pending_retired_labels.insert(label);
        }
        self.active_setup_epoch = None;
        self.active_setup_label = None;
        self.active_console_epoch = None;
    }
}

#[derive(Default)]
pub struct DestroyedTracker {
    pub destroyed_events: Mutex<BTreeSet<String>>,
    pub suppressed_destroy_labels: Mutex<BTreeSet<String>>,
}

impl DestroyedTracker {
    pub fn record_destroyed(&self, label: &str) {
        if self
            .suppressed_destroy_labels
            .lock()
            .unwrap()
            .contains(label)
        {
            return;
        }
        self.destroyed_events
            .lock()
            .unwrap()
            .insert(label.to_string());
    }

    pub fn has_destroyed_event(&self, label: &str) -> bool {
        self.destroyed_events.lock().unwrap().contains(label)
    }
}

pub type PrepBarrierHook = Arc<tokio::sync::Notify>;

#[derive(Default)]
pub struct AuditLedger {
    pub host_observations: Mutex<BTreeMap<String, HostHandlerObservation>>,
    pub retirement_events: Mutex<Vec<RetirementStageEvent>>,
    pub close_prevented_probe_ready: Mutex<BTreeMap<String, Arc<tokio::sync::Notify>>>,
    pub close_prevented_probe_done: Mutex<BTreeMap<String, Arc<tokio::sync::Notify>>>,
    pub prep_pause_entered: Mutex<Option<Arc<tokio::sync::Notify>>>,
    pub prep_pause_release: Mutex<Option<Arc<tokio::sync::Notify>>>,
}

impl AuditLedger {
    pub fn record_host_observation(&self, obs: HostHandlerObservation) {
        self.host_observations
            .lock()
            .unwrap()
            .insert(obs.req_id.clone(), obs);
    }

    pub fn get_host_observation(&self, req_id: &str) -> Option<HostHandlerObservation> {
        self.host_observations.lock().unwrap().get(req_id).cloned()
    }

    pub fn record_retirement_event(&self, event: RetirementStageEvent) {
        self.retirement_events.lock().unwrap().push(event);
    }
}

pub fn current_build_mode() -> &'static str {
    if cfg!(debug_assertions) {
        "debug"
    } else {
        "release"
    }
}
