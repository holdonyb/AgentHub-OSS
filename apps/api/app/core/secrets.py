from __future__ import annotations

import base64
from collections.abc import Mapping
import hashlib
import hmac
import secrets
from typing import TYPE_CHECKING, Any

from cryptography.fernet import Fernet, MultiFernet
from fastapi import HTTPException

from app.core.config import Settings

if TYPE_CHECKING:
    from app.core.deps import Actor


_PROCESS_EPHEMERAL_SECRET = secrets.token_urlsafe(32)


def _key_material(settings: Settings) -> str:
    explicit = settings.secret_encryption_key.strip()
    if settings.environment.strip().lower() == "production":
        if len(explicit) < 32:
            raise RuntimeError(
                "AGENTHUB_SECRET_ENCRYPTION_KEY must be at least 32 characters in production"
            )
        return explicit
    if explicit:
        return explicit
    bootstrap = (settings.bootstrap_token or "").strip()
    if bootstrap:
        return f"agenthub-dev-bootstrap:{bootstrap}"
    return f"{settings.app_name}:ephemeral:{_PROCESS_EPHEMERAL_SECRET}"


def _derive_subkey(purpose: str, settings: Settings) -> bytes:
    cleaned_purpose = purpose.strip()
    if not cleaned_purpose:
        raise ValueError("HMAC purpose is required")
    master = _key_material(settings).encode("utf-8")
    return hmac.new(
        master,
        f"agenthub-kdf:{cleaned_purpose}".encode("utf-8"),
        hashlib.sha256,
    ).digest()


def purpose_hmac(purpose: str, value: str, settings: Settings) -> str:
    subkey = _derive_subkey(purpose, settings)
    return hmac.new(subkey, value.encode("utf-8"), hashlib.sha256).hexdigest()


def _fernet(settings: Settings) -> Fernet:
    digest = _derive_subkey("secret-encryption:v1", settings)
    return Fernet(base64.urlsafe_b64encode(digest))


def _legacy_fernet(settings: Settings) -> Fernet:
    legacy_digest = hashlib.sha256(_key_material(settings).encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(legacy_digest))


def encrypt_secret_value(value: str, settings: Settings) -> str:
    return _fernet(settings).encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_secret_value(value_ciphertext: str, settings: Settings) -> str:
    cipher = MultiFernet([_fernet(settings), _legacy_fernet(settings)])
    return cipher.decrypt(value_ciphertext.encode("ascii")).decode("utf-8")


def secret_value_hash(value: str, settings: Settings) -> str:
    return purpose_hmac("secret-value-hash:v1", value, settings)


def _normalize_secret_name(value: str) -> str:
    return value.strip().upper()


def _normalize_secret_scope(value: str) -> str:
    return value.strip() or "default"


def secret_controls_signature(
    controls: Mapping[str, Any] | None,
    *,
    payload: Mapping[str, Any] | None = None,
) -> tuple[tuple[str, ...], str, str]:
    ctrl = controls if isinstance(controls, Mapping) else {}
    body = payload if isinstance(payload, Mapping) else {}
    raw_refs = ctrl.get("secret_refs")
    if raw_refs is None and "secret_refs" in body:
        raw_refs = body.get("secret_refs")
    if isinstance(raw_refs, (list, tuple, set)):
        refs = tuple(sorted({_normalize_secret_name(str(item)) for item in raw_refs if str(item).strip()}))
    elif raw_refs is not None and str(raw_refs).strip():
        refs = (_normalize_secret_name(str(raw_refs)),)
    else:
        refs = ()
    raw_env = ctrl.get("secret_environment")
    if raw_env is None:
        raw_env = body.get("secret_environment")
    raw_ns = ctrl.get("secret_namespace")
    if raw_ns is None:
        raw_ns = body.get("secret_namespace")
    env = _normalize_secret_scope(str(raw_env or "default"))
    ns = _normalize_secret_scope(str(raw_ns or "default"))
    return refs, env, ns


def has_secret_controls(
    controls: Mapping[str, Any] | None,
    *,
    payload: Mapping[str, Any] | None = None,
) -> bool:
    refs, env, ns = secret_controls_signature(controls, payload=payload)
    return bool(refs) or env != "default" or ns != "default"


def assert_secret_controls_authorized(
    actor: Actor,
    controls: Mapping[str, Any] | None,
    *,
    job_kind: str | None = None,
    payload: Mapping[str, Any] | None = None,
) -> None:
    if not has_secret_controls(controls, payload=payload):
        return
    if job_kind and job_kind.startswith("file_"):
        raise HTTPException(
            status_code=403,
            detail={
                "message": "File jobs cannot request secret references",
                "code": "SECRET_JOB_KIND_FORBIDDEN",
            },
        )
    if actor.space_role not in {"admin", "owner"}:
        raise HTTPException(
            status_code=403,
            detail={
                "message": "Admin role required to attach secret references",
                "code": "SECRET_ADMIN_REQUIRED",
            },
        )
