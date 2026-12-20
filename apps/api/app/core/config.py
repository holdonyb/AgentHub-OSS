from __future__ import annotations

import json
from email.utils import parseaddr
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="AGENTHUB_", extra="ignore")

    app_name: str = "AgentHub"
    environment: str = "development"
    database_url: str = "sqlite+pysqlite:///./agenthub.db"
    bootstrap_token: str | None = None
    worker_registration_token: str | None = None
    inference_only_worker_ids: Annotated[frozenset[str], NoDecode] = frozenset()
    cookie_secure: bool = True
    cors_origins: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["http://localhost:43073"])
    trusted_proxy_ips: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["127.0.0.1", "::1"]
    )
    rate_limit_enabled: bool = True
    login_rate_limit_count: Annotated[int, Field(ge=1)] = 5
    login_rate_limit_window_seconds: Annotated[int, Field(ge=1)] = 300
    mutation_rate_limit_count: Annotated[int, Field(ge=1)] = 60
    mutation_rate_limit_window_seconds: Annotated[int, Field(ge=1)] = 60
    heartbeat_offline_seconds: Annotated[int, Field(ge=1)] = 180
    claimed_job_stale_seconds: Annotated[int, Field(ge=1)] = 900
    runtime_fabric_enabled: bool = False
    runtime_fabric_shadow_enabled: bool = False
    work_graph_enabled: bool = False
    work_graph_shadow_enabled: bool = False
    work_graph_v2_shadow_enabled: bool = False
    work_graph_v2_api_enabled: bool = False
    organization_enabled: bool = False
    webcodex_connections_file: str = ""
    work_graph_v2_canonical_writes_enabled: bool = False
    orchestration_v1_api_enabled: bool = False
    orchestration_v1_writes_enabled: bool = False
    orchestration_v1_scheduler_enabled: bool = False
    external_mcp_enabled: bool = False
    external_public_base_url: str | None = None
    orchestration_v1_scheduler_interval_seconds: Annotated[float, Field(ge=1, le=300)] = 5.0
    work_graph_v2_max_tasks_per_project: Annotated[int, Field(ge=1, le=100_000)] = 1000
    work_graph_v2_max_relations_per_project: Annotated[int, Field(ge=1, le=200_000)] = 2000
    work_graph_v2_max_steps_per_run: Annotated[int, Field(ge=1, le=2048)] = 128
    work_graph_v2_max_dependencies_per_run: Annotated[int, Field(ge=1, le=8192)] = 512
    work_graph_v2_max_checkpoint_bytes: Annotated[int, Field(ge=1024, le=1024 * 1024)] = 64 * 1024
    work_graph_v2_max_handoff_bytes: Annotated[int, Field(ge=1024, le=2 * 1024 * 1024)] = 128 * 1024
    work_graph_v2_max_artifacts_per_proposal: Annotated[int, Field(ge=1, le=1024)] = 256
    work_graph_v2_max_review_note_bytes: Annotated[int, Field(ge=256, le=128 * 1024)] = 20 * 1024
    work_graph_v2_max_receipt_response_bytes: Annotated[int, Field(ge=1024, le=1024 * 1024)] = 64 * 1024
    runtime_fabric_max_events_per_batch: Annotated[int, Field(ge=1, le=1000)] = 100
    runtime_fabric_max_event_bytes: Annotated[int, Field(ge=256, le=1024 * 1024)] = 64 * 1024
    runtime_fabric_max_batch_bytes: Annotated[int, Field(ge=1024, le=16 * 1024 * 1024)] = 256 * 1024
    runtime_fabric_max_pending_events: Annotated[int, Field(ge=1, le=256)] = 256
    runtime_fabric_max_pending_bytes: Annotated[int, Field(ge=1024, le=1024 * 1024)] = 1024 * 1024
    runtime_fabric_state_ttl_seconds: Annotated[int, Field(ge=30, le=300)] = 90
    runtime_fabric_capability_ttl_seconds: Annotated[int, Field(ge=60, le=3600)] = 300
    runtime_fabric_provenance_skew_seconds: Annotated[int, Field(ge=60, le=604800)] = 86400
    runtime_fabric_lease_renew_seconds: Annotated[int, Field(ge=30, le=3600)] = 180
    runtime_fabric_lease_ttl_seconds: Annotated[int, Field(ge=60, le=7200)] = 300
    runtime_fabric_rate_limit_count: Annotated[int, Field(ge=1, le=100_000)] = 600
    runtime_fabric_rate_limit_window_seconds: Annotated[int, Field(ge=1, le=3600)] = 60
    orphaned_claimed_job_grace_seconds: Annotated[int, Field(ge=1)] = 120
    default_session_job_timeout_seconds: Annotated[int, Field(ge=60)] = 3600
    legacy_file_job_body_ttl_seconds: Annotated[int, Field(ge=60)] = 86400
    file_transfer_dir: str = ".runtime/file-transfers"
    file_transfer_ttl_seconds: Annotated[int, Field(ge=60, le=86400)] = 900
    file_transfer_download_ticket_seconds: Annotated[int, Field(ge=15, le=300)] = 60
    file_transfer_cleanup_interval_seconds: Annotated[float, Field(ge=5, le=3600)] = 60.0
    max_file_transfer_bytes: Annotated[int, Field(ge=1024)] = 64 * 1024 * 1024
    max_active_file_transfers_per_space: Annotated[int, Field(ge=1, le=4096)] = 64
    notification_webhook_url: str = ""
    notification_max_attempts: Annotated[int, Field(ge=1, le=10)] = 3
    notification_timeout_seconds: Annotated[float, Field(ge=0.1, le=30)] = 2.0
    notification_backoff_seconds: Annotated[float, Field(ge=0, le=60)] = 0.5
    expo_push_enabled: bool = False
    expo_push_access_token: str = ""
    expo_push_send_url: str = "https://exp.host/--/api/v2/push/send"
    expo_push_receipt_url: str = "https://exp.host/--/api/v2/push/getReceipts"
    expo_push_batch_size: Annotated[int, Field(ge=1, le=100)] = 100
    expo_push_max_attempts: Annotated[int, Field(ge=1, le=10)] = 3
    expo_push_timeout_seconds: Annotated[float, Field(ge=0.1, le=30)] = 5.0
    expo_push_backoff_seconds: Annotated[float, Field(ge=0, le=3600)] = 5.0
    expo_push_receipt_delay_seconds: Annotated[int, Field(ge=0, le=3600)] = 900
    expo_push_claim_lease_seconds: Annotated[int, Field(ge=5, le=3600)] = 60
    expo_push_device_ttl_days: Annotated[int, Field(ge=1, le=365)] = 30
    expo_push_dispatch_interval_seconds: Annotated[float, Field(ge=1, le=300)] = 10.0
    max_session_attachments: Annotated[int, Field(ge=1, le=20)] = 5
    max_session_attachment_bytes: Annotated[int, Field(ge=1024)] = 8 * 1024 * 1024
    max_voice_audio_bytes: Annotated[int, Field(ge=1024)] = 12 * 1024 * 1024
    secret_encryption_key: str = ""
    sync_signing_key: str | None = None
    sync_stream_enabled: bool = True
    inbox_acl_omission_enabled: bool = True
    job_blobs_split_enabled: bool = False
    voice_asr_provider: Literal["doubao", "openai"] = "doubao"
    doubao_asr_api_key: str = ""
    doubao_asr_app_key: str = ""
    doubao_asr_access_key: str = ""
    doubao_asr_endpoint: str = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/recognize/flash"
    doubao_asr_resource_id: str = "volc.seedasr.auc"
    doubao_asr_sts_endpoint: str = "https://openspeech.bytedance.com/api/v1/sts/token"
    doubao_stream_asr_url: str = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel"
    doubao_stream_asr_resource_id: str = "volc.bigasr.sauc.duration"
    doubao_stream_token_duration_seconds: Annotated[int, Field(ge=60, le=3600)] = 300
    openai_api_key: str = Field(
        default="",
        validation_alias=AliasChoices("AGENTHUB_OPENAI_API_KEY", "OPENAI_API_KEY"),
    )
    openai_asr_api_key: str = ""
    openai_asr_base_url: str = "https://api.openai.com/v1"
    openai_asr_model: str = "whisper-1"
    voice_agent_provider: Literal["agenthub", "disabled"] = "agenthub"
    voice_agent_api_key: str = ""
    voice_agent_base_url: str = "https://api.openai.com/v1"
    voice_agent_model: str = "gpt-4.1-mini"
    voice_agent_timeout_seconds: Annotated[float, Field(ge=1, le=120)] = 30.0
    # Managed elastic execution machines. The control plane stays resident and
    # these settings only become active when the operator explicitly enables
    # cloud runtime provisioning.
    cloud_runtime_enabled: bool = False
    cloud_runtime_provider: Literal["gcp"] = "gcp"
    cloud_runtime_project_id: str = ""
    cloud_runtime_zone: str = "us-central1-a"
    cloud_runtime_machine_type: str = "e2-small"
    cloud_runtime_source_image: str = "projects/ubuntu-os-cloud/global/images/family/ubuntu-2404-lts-amd64"
    cloud_runtime_network: str = "global/networks/default"
    cloud_runtime_subnetwork: str = ""
    cloud_runtime_boot_disk_gb: Annotated[int, Field(ge=10, le=500)] = 30
    cloud_runtime_worker_package_sha256: Annotated[str, Field(pattern=r"^(?:[a-fA-F0-9]{64})?$")] = ""
    cloud_runtime_public_base_url: str = ""
    cloud_runtime_backend: str = "codex"
    cloud_runtime_cli_version: str = "0.167.0"
    # Provider-side backstop if the control plane is offline. Set above the
    # longest supported continuous session, independently of normal idle expiry.
    cloud_runtime_max_run_seconds: Annotated[int, Field(ge=3600, le=604800)] = 86400
    cloud_runtime_idle_seconds: Annotated[int, Field(ge=60, le=86400)] = 900
    cloud_runtime_provision_timeout_seconds: Annotated[int, Field(ge=60, le=86400)] = 1800
    cloud_runtime_retention_seconds: Annotated[int, Field(ge=3600, le=30 * 86400)] = 86400
    cloud_runtime_reaper_interval_seconds: Annotated[int, Field(ge=10, le=3600)] = 60
    cloud_runtime_request_timeout_seconds: Annotated[float, Field(ge=5, le=120)] = 30.0
    # Hosted (managed, multi-tenant) mode. Off by default: a self-hosted install
    # keeps owner bootstrap and invitations as its only sign-up paths.
    hosted_enabled: bool = False
    hosted_gateway_provider: Literal["configured", "vertex", "local"] = "configured"
    hosted_local_key: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    hosted_local_model: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")] = "Qwen3-8B"
    hosted_vertex_model: Annotated[str, Field(pattern=r"^google/gemini-[a-z0-9.-]{1,80}$")] = "google/gemini-3.5-flash-lite"
    hosted_registration_enabled: bool = False
    hosted_registration_method: Literal["email_code", "username"] = "email_code"
    hosted_max_accounts: Annotated[int, Field(ge=0, le=10_000_000)] = 500
    hosted_allowed_email_domains: Annotated[list[str], NoDecode] = Field(default_factory=list)
    hosted_verification_code_ttl_seconds: Annotated[int, Field(ge=60, le=3600)] = 600
    hosted_verification_max_attempts: Annotated[int, Field(ge=1, le=10)] = 5
    hosted_verification_resend_seconds: Annotated[int, Field(ge=10, le=3600)] = 60
    hosted_verification_email_hourly_limit: Annotated[int, Field(ge=1, le=100)] = 5
    hosted_verification_ip_hourly_limit: Annotated[int, Field(ge=1, le=10_000)] = 10
    hosted_verification_daily_limit: Annotated[int, Field(ge=0, le=10_000_000)] = 1000
    smtp_host: str = ""
    smtp_port: Annotated[int, Field(ge=1, le=65535)] = 587
    smtp_security: Literal["starttls", "ssl", "none"] = "starttls"
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_timeout_seconds: Annotated[float, Field(ge=1, le=60)] = 10.0
    # Hosted cloud quotas. The lowest applicable limit wins; 0 on a global
    # limit pauses hosted cloud execution for everyone.
    hosted_cloud_backends: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["codex"])
    hosted_cloud_profiles: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["default"])
    hosted_usage_period: Literal["day", "month"] = "month"
    hosted_member_machine_limit: Annotated[int, Field(ge=0, le=16)] = 1
    hosted_account_machine_limit: Annotated[int, Field(ge=0, le=64)] = 2
    hosted_space_machine_limit: Annotated[int, Field(ge=0, le=1024)] = 5
    hosted_global_machine_limit: Annotated[int, Field(ge=0, le=100_000)] = 20
    hosted_member_turn_limit: Annotated[int, Field(ge=0, le=10_000_000)] = 100
    hosted_account_turn_limit: Annotated[int, Field(ge=0, le=10_000_000)] = 200
    hosted_space_turn_limit: Annotated[int, Field(ge=0, le=10_000_000)] = 500
    hosted_global_turn_limit: Annotated[int, Field(ge=0, le=100_000_000)] = 5000
    hosted_member_concurrent_turns: Annotated[int, Field(ge=1, le=64)] = 2
    hosted_space_concurrent_turns: Annotated[int, Field(ge=1, le=1024)] = 8

    @model_validator(mode="after")
    def validate_runtime_fabric_bounds(self) -> "Settings":
        if self.runtime_fabric_lease_renew_seconds >= self.runtime_fabric_lease_ttl_seconds:
            raise ValueError("Runtime Fabric lease renew deadline must precede lease expiry")
        if self.runtime_fabric_max_event_bytes > self.runtime_fabric_max_batch_bytes:
            raise ValueError("Runtime Fabric event bound cannot exceed the batch bound")
        if self.runtime_fabric_max_event_bytes > self.runtime_fabric_max_pending_bytes:
            raise ValueError("Runtime Fabric event bound cannot exceed the pending-byte bound")
        if self.work_graph_v2_canonical_writes_enabled and not self.work_graph_v2_api_enabled:
            raise ValueError("Work Graph V2 API must be enabled before canonical writes")
        if self.orchestration_v1_writes_enabled and not self.orchestration_v1_api_enabled:
            raise ValueError("Orchestration V1 API must be enabled before writes")
        if self.orchestration_v1_scheduler_enabled and not self.orchestration_v1_writes_enabled:
            raise ValueError("Orchestration V1 writes must be enabled before continuous dispatch")
        if self.external_mcp_enabled and not (
            self.external_public_base_url and self.work_graph_v2_canonical_writes_enabled
            and self.orchestration_v1_writes_enabled
        ):
            raise ValueError("External MCP requires a public origin and enabled canonical Work/orchestration writes")
        if self.work_graph_v2_max_checkpoint_bytes > self.work_graph_v2_max_handoff_bytes:
            raise ValueError("Work Graph V2 checkpoint bound cannot exceed the handoff bound")
        if self.work_graph_v2_max_review_note_bytes > self.work_graph_v2_max_handoff_bytes:
            raise ValueError("Work Graph V2 review-note bound cannot exceed the handoff bound")
        if self.environment.strip().lower() == "production" and len(self.secret_encryption_key.strip()) < 32:
            raise ValueError(
                "AGENTHUB_SECRET_ENCRYPTION_KEY must be at least 32 characters in production"
            )
        if self.cloud_runtime_enabled:
            if not self.cloud_runtime_project_id.strip():
                raise ValueError("AGENTHUB_CLOUD_RUNTIME_PROJECT_ID is required when cloud runtime is enabled")
            if not self.cloud_runtime_public_base_url.strip():
                raise ValueError("AGENTHUB_CLOUD_RUNTIME_PUBLIC_BASE_URL is required when cloud runtime is enabled")
            if self.cloud_runtime_backend not in {"codex", "claude"}:
                raise ValueError("AGENTHUB_CLOUD_RUNTIME_BACKEND must be codex or claude")
        is_production = self.environment.strip().lower() == "production"
        if self.hosted_registration_enabled:
            if not self.hosted_enabled:
                raise ValueError("AGENTHUB_HOSTED_ENABLED is required when hosted registration is enabled")
            if self.hosted_registration_method == "username" and self.hosted_allowed_email_domains:
                raise ValueError("Username registration cannot enforce AGENTHUB_HOSTED_ALLOWED_EMAIL_DOMAINS")
        if self.hosted_registration_enabled and self.hosted_registration_method == "email_code":
            if not self.smtp_host.strip() or "@" not in parseaddr(self.smtp_from)[1]:
                raise ValueError(
                    "AGENTHUB_SMTP_HOST and a valid AGENTHUB_SMTP_FROM address are required when hosted registration is enabled"
                )
            if bool(self.smtp_username.strip()) != bool(self.smtp_password):
                raise ValueError("AGENTHUB_SMTP_USERNAME and AGENTHUB_SMTP_PASSWORD must be configured together")
            if is_production and self.smtp_security == "none":
                raise ValueError("AGENTHUB_SMTP_SECURITY must be starttls or ssl in production")
        if self.hosted_enabled:
            if self.cloud_runtime_enabled and self.hosted_gateway_provider == "local":
                import re
                from urllib.parse import urlsplit
                origin = self.cloud_runtime_public_base_url
                if not re.fullmatch(r"https://[a-z0-9.-]+(?::[0-9]{1,5})?", origin) or not urlsplit(origin).hostname:
                    raise ValueError("Local inference requires the trusted HTTPS control-plane origin")
                key = self.hosted_local_key.get_secret_value()
                if not re.fullmatch(r"[a-f0-9]{64}", key) or key in {
                    self.secret_encryption_key, self.bootstrap_token, self.openai_api_key, self.voice_agent_api_key
                }:
                    raise ValueError("Local inference requires a distinct 32-byte hex key")
            if self.cloud_runtime_enabled and self.hosted_gateway_provider == "vertex":
                import re
                if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", self.cloud_runtime_project_id):
                    raise ValueError("A valid GCP project ID is required for the hosted Vertex gateway")
            if is_production and not self.cookie_secure:
                raise ValueError("AGENTHUB_COOKIE_SECURE must stay enabled for hosted mode in production")
            if self.cloud_runtime_enabled and self.cloud_runtime_backend not in self.hosted_cloud_backends:
                raise ValueError("AGENTHUB_HOSTED_CLOUD_BACKENDS must include AGENTHUB_CLOUD_RUNTIME_BACKEND")
        return self

    @property
    def hosted_gateway_model(self) -> str:
        """The model is chosen by the control plane, independently of worker enrollment."""
        if self.hosted_gateway_provider == "vertex":
            return self.hosted_vertex_model
        if self.hosted_gateway_provider == "local":
            return self.hosted_local_model
        return self.voice_agent_model.strip()

    @property
    def work_graph_canonical_projection_enabled(self) -> bool:
        return self.work_graph_enabled or self.work_graph_v2_canonical_writes_enabled

    @property
    def work_graph_shadow_projection_enabled(self) -> bool:
        return self.work_graph_shadow_enabled or self.work_graph_v2_shadow_enabled

    @field_validator("cors_origins", mode="before")
    @classmethod
    def normalize_cors_origins(cls, value: object) -> list[str] | object:
        return cls._normalize_string_list(value)

    @field_validator("trusted_proxy_ips", mode="before")
    @classmethod
    def normalize_trusted_proxy_ips(cls, value: object) -> list[str] | object:
        return cls._normalize_string_list(value)

    @field_validator("inference_only_worker_ids", mode="before")
    @classmethod
    def normalize_inference_only_worker_ids(cls, value: object) -> frozenset[str] | object:
        if isinstance(value, (set, frozenset, tuple)):
            return frozenset(str(item).strip() for item in value if str(item).strip())
        normalized = cls._normalize_string_list(value)
        if isinstance(normalized, list):
            items: list[str] = []
            for entry in normalized:
                for part in str(entry).split(","):
                    cleaned = part.strip().strip("'\"")
                    if cleaned:
                        items.append(cleaned)
            return frozenset(items)
        return normalized

    @field_validator("hosted_allowed_email_domains", "hosted_cloud_backends", "hosted_cloud_profiles", mode="before")
    @classmethod
    def normalize_hosted_lists(cls, value: object) -> list[str] | object:
        normalized = cls._normalize_string_list(value)
        if not isinstance(normalized, list):
            return normalized
        parts = (part.strip().strip("'\"") for entry in normalized for part in str(entry).split(","))
        return [part for part in parts if part]

    @field_validator("hosted_allowed_email_domains")
    @classmethod
    def lowercase_hosted_email_domains(cls, value: list[str]) -> list[str]:
        return [domain.lower().lstrip("@") for domain in value]

    @staticmethod
    def _normalize_string_list(value: object) -> list[str] | object:
        if isinstance(value, list):
            return value
        if not isinstance(value, str):
            return value

        raw = value.strip()
        if not raw:
            return []

        if raw.startswith(("'", '"')) and raw.endswith(("'", '"')) and len(raw) >= 2:
            raw = raw[1:-1].strip()

        if raw.startswith("[") and raw.endswith("]"):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                inner = raw[1:-1].strip()
                if not inner:
                    return []
                return [item.strip().strip("'\"") for item in inner.split(",") if item.strip()]
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]

        return [raw]


@lru_cache
def get_settings() -> Settings:
    return Settings()
