from __future__ import annotations

import hashlib

from fastapi import APIRouter, Depends, Request
from sqlalchemy import and_, or_

from app.core.audit import write_event
from app.core.deps import Actor, DbSession, require_min_role, require_space_user
from app.core.json import loads_json
from app.core.settings_store import (
    SETTING_QUICK_REPLIES,
    SETTING_UI_LOCALE,
    SETTING_UI_THEME_MODE,
    SETTING_VOICE_LANGUAGE,
    SETTING_VOICE_MODE,
    SETTING_WORKER_HEARTBEAT_INTERVAL,
    SETTING_WORKER_JOB_POLL_INTERVAL,
    SETTING_WORKER_MAX_CONCURRENT_JOBS,
    SPACE_SETTING_KEYS,
    USER_SETTING_KEYS,
    default_preferences,
    default_worker_runtime_defaults,
    set_preferences,
    set_worker_runtime_defaults,
)
from app.core.phase2_ddl import (
    SYNC_DB_INCARNATION_SETTING,
    SYNC_RESTORE_ID_SETTING,
    SYNC_SIGNING_KEY_SETTING,
    has_phase2_changelog_schema,
)
from app.core.space_changelog import load_sync_snapshot_meta
from app.models import SettingEntry
from app.schemas import SettingsOut, UserPreferencesIn, WorkerRuntimeSettingsIn

router = APIRouter()


_CONT_TOKEN_MEMO: dict[tuple[str | None, str | None, str | None, str], str] = {}


def _compute_cache_continuity_token(
    db: DbSession,
    app_settings,
    system_kv: dict[str, str] | None = None,
) -> str:
    if not has_phase2_changelog_schema(db):
        return ""
    if system_kv is not None:
        cache_key = (
            system_kv.get(SYNC_DB_INCARNATION_SETTING),
            system_kv.get(SYNC_RESTORE_ID_SETTING),
            system_kv.get(SYNC_SIGNING_KEY_SETTING),
            str(getattr(app_settings, "sync_signing_key", "") or ""),
        )
        cached = _CONT_TOKEN_MEMO.get(cache_key)
        if cached is not None:
            return cached
    else:
        cache_key = None

    meta = load_sync_snapshot_meta(db, app_settings)
    if not meta.has_phase2_schema or not meta.db_incarnation or not meta.restore_id:
        token = ""
    else:
        raw = f"agenthub-cache-cont-v1|{meta.db_incarnation}|{meta.restore_id}".encode(
            "utf-8", "surrogatepass"
        )
        token = hashlib.sha256(raw).hexdigest()

    if cache_key is not None:
        if len(_CONT_TOKEN_MEMO) >= 64:
            _CONT_TOKEN_MEMO.clear()
        _CONT_TOKEN_MEMO[cache_key] = token
    return token


def _load_effective_settings_batched(
    db: DbSession, *, user_id: str, space_id: str
) -> tuple[dict, dict, dict[str, str]]:
    user_scope_id = f"{space_id}:{user_id}"
    rows = (
        db.query(SettingEntry.scope_type, SettingEntry.key, SettingEntry.value_json)
        .filter(
            or_(
                and_(
                    SettingEntry.scope_type == "user",
                    SettingEntry.scope_id == user_scope_id,
                    SettingEntry.key.in_(USER_SETTING_KEYS),
                ),
                and_(
                    SettingEntry.scope_type == "space",
                    SettingEntry.scope_id == space_id,
                    SettingEntry.key.in_(SPACE_SETTING_KEYS),
                ),
                and_(
                    SettingEntry.scope_type == "system",
                    SettingEntry.scope_id == "global",
                    SettingEntry.key.in_(
                        (
                            SYNC_DB_INCARNATION_SETTING,
                            SYNC_RESTORE_ID_SETTING,
                            SYNC_SIGNING_KEY_SETTING,
                        )
                    ),
                ),
            )
        )
        .all()
    )
    user_kv: dict[str, str] = {}
    space_kv: dict[str, str] = {}
    system_kv: dict[str, str] = {}
    for scope_type, key, value_json in rows:
        if scope_type == "user":
            user_kv[key] = value_json
        elif scope_type == "space":
            space_kv[key] = value_json
        elif scope_type == "system":
            system_kv[key] = value_json

    pref_defaults = default_preferences()
    rt_defaults = default_worker_runtime_defaults()

    def _u(k: str, fallback):
        raw = user_kv.get(k)
        return fallback if raw is None else loads_json(raw, fallback)

    def _s(k: str, fallback):
        raw = space_kv.get(k)
        return fallback if raw is None else loads_json(raw, fallback)

    preferences = {
        "locale": str(_u(SETTING_UI_LOCALE, pref_defaults["locale"])),
        "theme_mode": str(_u(SETTING_UI_THEME_MODE, pref_defaults["theme_mode"])),
        "voice_mode": str(_u(SETTING_VOICE_MODE, pref_defaults["voice_mode"])),
        "voice_language": str(_u(SETTING_VOICE_LANGUAGE, pref_defaults["voice_language"])),
        "quick_replies": list(_u(SETTING_QUICK_REPLIES, pref_defaults["quick_replies"])),
    }
    worker_runtime_defaults = {
        "max_concurrent_jobs": int(_s(SETTING_WORKER_MAX_CONCURRENT_JOBS, rt_defaults["max_concurrent_jobs"])),
        "job_poll_interval_seconds": float(_s(SETTING_WORKER_JOB_POLL_INTERVAL, rt_defaults["job_poll_interval_seconds"])),
        "heartbeat_interval_seconds": float(_s(SETTING_WORKER_HEARTBEAT_INTERVAL, rt_defaults["heartbeat_interval_seconds"])),
    }
    return preferences, worker_runtime_defaults, system_kv


@router.get("/api/settings")
def get_settings_view(
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_space_user),
):
    assert actor.user is not None
    assert actor.space_id is not None
    preferences, worker_runtime_defaults, system_kv = _load_effective_settings_batched(
        db, user_id=actor.user.id, space_id=actor.space_id
    )
    app_settings = request.app.state.settings
    continuity_token = _compute_cache_continuity_token(db, app_settings, system_kv)
    return SettingsOut(
        preferences=preferences,
        worker_runtime_defaults=worker_runtime_defaults,
        features={
            "organization_enabled": app_settings.organization_enabled,
            "work_graph_v2_api_enabled": app_settings.work_graph_v2_api_enabled,
            "work_graph_v2_canonical_writes_enabled": app_settings.work_graph_v2_canonical_writes_enabled,
            "orchestration_v1_api_enabled": app_settings.orchestration_v1_api_enabled,
            "orchestration_v1_writes_enabled": app_settings.orchestration_v1_writes_enabled,
            "readonly_local_cache_disabled": bool(app_settings.readonly_local_cache_disabled),
        },
        options={
            "cache_continuity_token": continuity_token,
            "locales": [
                {"value": "zh-CN", "label": "简体中文"},
                {"value": "zh-TW", "label": "繁體中文"},
                {"value": "en-US", "label": "English"},
            ],
            "theme_modes": [
                {"value": "dark", "label": "深色"},
                {"value": "light", "label": "浅色"},
            ],
            "voice_modes": [
                {"value": "streaming", "label": "流式"},
                {"value": "standard", "label": "标准"},
            ],
            "voice_languages": [
                {"value": "zh-CN", "label": "中文"},
                {"value": "zh-TW", "label": "繁體中文"},
                {"value": "en-US", "label": "English"},
            ],
        },
        limits={
            "max_session_attachments": app_settings.max_session_attachments,
            "max_session_attachment_bytes": app_settings.max_session_attachment_bytes,
            "max_voice_audio_bytes": app_settings.max_voice_audio_bytes,
        },
    )


@router.patch("/api/settings/preferences")
def patch_preferences(payload: UserPreferencesIn, db: DbSession, actor: Actor = Depends(require_space_user)):
    assert actor.user is not None
    assert actor.space_id is not None
    values = payload.model_dump(exclude_none=True)
    preferences = set_preferences(db, user_id=actor.user.id, space_id=actor.space_id, values=values)
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.user.id,
        source_type="settings",
        source_id=f"user:{actor.user.id}",
        event_type="settings.preferences_update",
        payload={"fields": sorted(values.keys())},
    )
    db.commit()
    return {"preferences": preferences}


@router.patch("/api/settings/worker-runtime")
def patch_worker_runtime(
    payload: WorkerRuntimeSettingsIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("admin")),
):
    assert actor.space_id is not None
    values = payload.model_dump(exclude_none=True)
    runtime_defaults = set_worker_runtime_defaults(db, space_id=actor.space_id, values=values)
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="settings",
        source_id=f"space:{actor.space_id}",
        event_type="settings.worker_runtime_update",
        payload=runtime_defaults,
    )
    db.commit()
    return {"worker_runtime_defaults": runtime_defaults}
