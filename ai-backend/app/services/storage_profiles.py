"""Resolve and persist immutable, non-secret storage backend identities."""
from __future__ import annotations

import hashlib
import json
import os
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config import settings
from app.models.storage_profile import StorageProfile
from app.services.storage import _s3_enabled


class StorageBindingUnavailableError(RuntimeError):
    """Raised when an operation cannot safely address its recorded backend."""


def _safe_endpoint(value: str) -> str:
    """Preserve endpoint base paths without persisting URL credentials."""
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("S3_ENDPOINT_URL contains an invalid port") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("S3_ENDPOINT_URL must be a credential-free HTTP(S) URL")
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if port is not None:
        host = f"{host}:{port}"
    return urlunsplit((parsed.scheme.lower(), host, parsed.path.rstrip("/"), "", ""))


def active_storage_profile_identity() -> tuple[str, dict]:
    """Return a deterministic identity; S3 writes require an explicit version label."""
    if _s3_enabled():
        credential_version_ref = os.getenv("S3_CREDENTIAL_VERSION_REF", "").strip()
        if not credential_version_ref:
            raise RuntimeError(
                "S3_CREDENTIAL_VERSION_REF is required to bind storage operations "
                "to a credential version; it must be a non-secret opaque label"
            )
        if len(credential_version_ref) > 128:
            raise ValueError("S3_CREDENTIAL_VERSION_REF must be at most 128 characters")
        identity = {
            "provider": "s3",
            "bucket": settings.S3_BUCKET,
            "endpoint_url": _safe_endpoint(settings.S3_ENDPOINT_URL),
            "region": settings.S3_REGION,
            "root_path": None,
            "credential_ref": "env:S3_ACCESS_KEY_ID+S3_SECRET_ACCESS_KEY",
            "credential_version_ref": credential_version_ref,
        }
    else:
        identity = {
            "provider": "local",
            "bucket": None,
            "endpoint_url": None,
            "region": None,
            "root_path": str(settings.UPLOAD_DIR),
            "credential_ref": None,
        }
    profile_id = hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return profile_id, identity


def capture_active_storage_binding() -> tuple[str, dict]:
    """Capture the exact backend target for one I/O operation.

    Secret credentials stay in this process-local mapping and are never stored.
    """
    profile_id, identity = active_storage_profile_identity()
    binding = {
        **identity,
        "access_key_id": settings.S3_ACCESS_KEY_ID,
        "secret_access_key": settings.S3_SECRET_ACCESS_KEY,
        "root_path": str(settings.UPLOAD_DIR) if identity["provider"] == "local" else None,
    }
    confirmed_id, _confirmed_identity = active_storage_profile_identity()
    if confirmed_id != profile_id:
        raise StorageBindingUnavailableError(
            "Storage configuration changed while capturing its binding"
        )
    return profile_id, binding


def get_or_create_active_storage_profile(db: Session) -> StorageProfile:
    """Capture the active backend identity; legacy rows remain unclassified."""
    profile_id, identity = active_storage_profile_identity()
    statement = (
        insert(StorageProfile)
        .values(id=profile_id, **identity)
        .on_conflict_do_nothing(index_elements=[StorageProfile.id])
    )
    db.execute(statement)
    profile = db.get(StorageProfile, profile_id)
    if profile is None:
        raise RuntimeError("Storage profile insert did not produce a readable row")
    return profile


def require_active_storage_profile(storage_profile_id: str | None) -> None:
    """Fail closed unless the exact recorded backend is active on this worker."""
    if not storage_profile_id:
        raise StorageBindingUnavailableError(
            "Storage resource has no verified backend provenance"
        )
    try:
        active_id, _identity = active_storage_profile_identity()
    except Exception as exc:
        raise StorageBindingUnavailableError(
            "The recorded storage backend cannot be resolved on this worker"
        ) from exc
    if active_id != storage_profile_id:
        raise StorageBindingUnavailableError(
            "The recorded storage backend is not active on this worker"
        )
