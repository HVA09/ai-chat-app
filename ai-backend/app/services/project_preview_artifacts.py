"""Secure publication and serving helpers for built project previews.

Built artifacts are never executed by the backend. This module extracts only
regular files from the builder ZIP, stores them under a project-scoped key, and
issues short-lived bearer tokens for the sandboxed preview route.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import mimetypes
import re
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from urllib.parse import quote

from app.config import settings
from app.schemas.project_preview import PreviewBuildResponse
from app.services.storage import StorageError, get_bytes, put_bytes

_MAX_PATH_LENGTH = 512
_TOKEN_VERSION = "v1"
_ABSOLUTE_URL_RE = re.compile(
    r'(?P<prefix>\b(?:src|href|poster)\s*=\s*["\']|url\(\s*[\'"]?)(?P<path>/[^\s"\'\)]+)'
)
_EXTERNAL_URL_RE = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//)", re.IGNORECASE)


class PreviewArtifactError(RuntimeError):
    """Raised when a built artifact cannot be published or served safely."""

    def __init__(
        self,
        message: str,
        *,
        storage_profile_id: str | None = None,
        cleanup_object_keys: tuple[str, ...] = (),
        storage_binding: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.storage_profile_id = storage_profile_id
        self.cleanup_object_keys = cleanup_object_keys
        # Process-local credentials are carried only for immediate compensation;
        # never persist or expose this mapping in logs or representations.
        self.storage_binding = storage_binding


@dataclass(frozen=True)
class PublishedPreview:
    artifact_id: str
    token: str
    expires_at: int
    entrypoint: str
    file_paths: tuple[str, ...]
    size_bytes: int
    storage_profile_id: str
    storage_binding: dict | None = field(default=None, repr=False, compare=False)


def _safe_zip_path(name: str) -> str:
    if not name or len(name) > _MAX_PATH_LENGTH:
        raise PreviewArtifactError("مسار artifact غير صالح.")
    normalized = name.replace("\\", "/")
    path = PurePosixPath(normalized)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise PreviewArtifactError("artifact يحتوي مسارًا غير آمن.")
    return str(path)


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    return (info.external_attr >> 16) & 0o170000 == 0o120000


def _sign(payload: str) -> str:
    digest = hmac.new(
        settings.JWT_SECRET_KEY.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def issue_preview_token(
    project_id: int,
    artifact_id: str,
    artifact_root: str,
) -> tuple[str, int]:
    expires_at = int(time.time()) + settings.PREVIEW_TOKEN_TTL_SECONDS
    root_token = base64.urlsafe_b64encode(artifact_root.encode("utf-8")).decode("ascii").rstrip("=")
    payload = f"{_TOKEN_VERSION}.{project_id}.{artifact_id}.{expires_at}.{root_token}"
    return f"{payload}.{_sign(payload)}", expires_at


def verify_preview_token(project_id: int, artifact_id: str, token: str) -> str:
    parts = token.split(".")
    if len(parts) != 6 or parts[0] != _TOKEN_VERSION:
        raise PreviewArtifactError("رمز المعاينة غير صالح.")
    _, token_project, token_artifact, token_expiry, root_token, signature = parts
    if token_project != str(project_id) or token_artifact != artifact_id:
        raise PreviewArtifactError("رمز المعاينة لا يطابق المشروع.")
    try:
        expires_at = int(token_expiry)
    except ValueError as exc:
        raise PreviewArtifactError("رمز المعاينة غير صالح.") from exc
    if expires_at < int(time.time()):
        raise PreviewArtifactError("انتهت صلاحية المعاينة.")
    payload = ".".join(parts[:-1])
    if not hmac.compare_digest(signature, _sign(payload)):
        raise PreviewArtifactError("توقيع المعاينة غير صالح.")
    try:
        return base64.urlsafe_b64decode(root_token + "=" * (-len(root_token) % 4)).decode("utf-8")
    except Exception as exc:
        raise PreviewArtifactError("رمز المعاينة يحتوي مجلدًا غير صالح.") from exc


def _object_key(project_id: int, artifact_id: str, path: str) -> str:
    return f"previews/{project_id}/{artifact_id}/{path}"


def publish_preview_artifact(
    project_id: int,
    build: PreviewBuildResponse,
    *,
    storage_profile_id: str,
) -> PublishedPreview:
    if not storage_profile_id:
        raise PreviewArtifactError("هوية التخزين غير محددة قبل النشر.")
    from app.services.storage_profiles import capture_active_storage_binding

    def capture_verified_binding() -> dict:
        try:
            active_id, binding = capture_active_storage_binding()
        except Exception as exc:
            raise PreviewArtifactError(
                "تعذر التقاط إعداد التخزين للنشر بأمان."
            ) from exc
        if active_id != storage_profile_id:
            raise PreviewArtifactError(
                "تغير إعداد التخزين بعد التقاط الهوية؛ أوقفنا النشر لمنع خلط الملفات."
            )
        return binding
    try:
        artifact = base64.b64decode(build.artifact_base64, validate=True)
    except Exception as exc:
        raise PreviewArtifactError("artifact المشفر غير صالح.") from exc

    if len(artifact) != build.artifact_size_bytes:
        raise PreviewArtifactError("حجم artifact لا يطابق بيانات البناء.")
    if len(artifact) > settings.PREVIEW_MAX_ARTIFACT_BYTES:
        raise PreviewArtifactError("artifact يتجاوز الحجم المسموح.")

    artifact_id = hashlib.sha256(artifact).hexdigest()[:32]
    total_bytes = 0
    files: dict[str, tuple[bytes, str]] = {}

    try:
        with zipfile.ZipFile(io.BytesIO(artifact)) as archive:
            infos = archive.infolist()
            if len(infos) > settings.PREVIEW_MAX_FILES:
                raise PreviewArtifactError("artifact يحتوي ملفات أكثر من الحد المسموح.")
            for info in infos:
                if info.is_dir():
                    continue
                if _is_symlink(info):
                    raise PreviewArtifactError("artifact يحتوي رابطًا رمزيًا غير مسموح.")
                path = _safe_zip_path(info.filename)
                if path in files:
                    raise PreviewArtifactError("artifact يحتوي مسار ملف مكررًا.")
                total_bytes += info.file_size
                if total_bytes > settings.PREVIEW_MAX_ARTIFACT_BYTES:
                    raise PreviewArtifactError("الحجم الإجمالي للملفات يتجاوز الحد المسموح.")
                content = archive.read(info)
                if len(content) != info.file_size:
                    raise PreviewArtifactError("تعذر التحقق من حجم ملف artifact.")
                files[path] = (content, mimetypes.guess_type(path)[0] or "application/octet-stream")
    except zipfile.BadZipFile as exc:
        raise PreviewArtifactError("artifact ليس ZIP صالحًا.") from exc

    entrypoint = _safe_zip_path(build.entrypoint)
    if entrypoint not in files:
        raise PreviewArtifactError("نقطة الدخول غير موجودة داخل artifact.")
    if not (
        entrypoint == "index.html"
        or entrypoint.startswith("dist/")
        or entrypoint.startswith("build/")
    ):
        raise PreviewArtifactError("نقطة الدخول ليست ضمن المسارات المسموح بها.")

    attempted_object_keys: list[str] = []
    binding: dict | None = None
    try:
        # Capture once and reuse this exact target for every object in this artifact.
        binding = capture_verified_binding()
        for path, (content, content_type) in files.items():
            object_key = _object_key(project_id, artifact_id, path)
            # Include the current key too: a provider error may be returned after
            # the remote side has accepted some or all of the object.
            attempted_object_keys.append(object_key)
            put_bytes(content, object_key, content_type, binding=binding)
    except PreviewArtifactError:
        raise
    except Exception as exc:
        raise PreviewArtifactError(
            "تعذر نشر artifact المعاينة.",
            storage_profile_id=storage_profile_id,
            cleanup_object_keys=tuple(attempted_object_keys),
            storage_binding=binding,
        ) from exc

    artifact_root = entrypoint.rsplit("/", 1)[0] if "/" in entrypoint else ""
    token, expires_at = issue_preview_token(project_id, artifact_id, artifact_root)
    return PublishedPreview(
        artifact_id=artifact_id,
        token=token,
        expires_at=expires_at,
        entrypoint=entrypoint,
        file_paths=tuple(sorted(files)),
        size_bytes=len(artifact),
        storage_profile_id=storage_profile_id,
        storage_binding=binding,
    )


def read_preview_file(
    project_id: int,
    artifact_id: str,
    path: str,
    *,
    storage_profile_id: str | None,
) -> tuple[bytes, str]:
    safe_path = _safe_zip_path(path)
    if not storage_profile_id:
        raise PreviewArtifactError("Preview artifact storage provenance is unresolved")
    from app.services.storage_profiles import capture_active_storage_binding

    try:
        active_profile_id, binding = capture_active_storage_binding()
    except Exception as exc:
        raise PreviewArtifactError("Preview storage binding is unavailable") from exc
    if active_profile_id != storage_profile_id:
        raise PreviewArtifactError("Preview storage binding is not active on this worker")
    try:
        content = get_bytes(
            _object_key(project_id, artifact_id, safe_path),
            max_bytes=settings.PREVIEW_MAX_ARTIFACT_BYTES,
            binding=binding,
        )
    except StorageError as exc:
        raise PreviewArtifactError("تعذر قراءة artifact المعاينة.") from exc
    content_type = mimetypes.guess_type(safe_path)[0] or "application/octet-stream"
    return content, content_type


def preview_url_path(project_id: int, artifact_id: str, token: str, entrypoint: str) -> str:
    safe_entrypoint = _safe_zip_path(entrypoint)
    return (
        f"/projects/{project_id}/preview-artifacts/"
        f"{artifact_id}/{quote(token, safe='')}/{quote(safe_entrypoint, safe='/')}"
    )


def rewrite_absolute_preview_urls(
    html: str,
    project_id: int,
    artifact_id: str,
    token: str,
    artifact_root: str = "",
) -> str:
    prefix = f"/projects/{project_id}/preview-artifacts/{artifact_id}/{quote(token, safe='')}"
    if artifact_root:
        prefix += f"/{quote(artifact_root, safe='')}"

    def replace(match: re.Match[str]) -> str:
        path = match.group("path")
        if _EXTERNAL_URL_RE.match(path):
            return match.group(0)
        encoded_path = quote(
            path.lstrip("/"),
            safe="/%:@-._~!$&'()*+,;=",
        )
        return f"{match.group('prefix')}{prefix}/{encoded_path}"

    return _ABSOLUTE_URL_RE.sub(replace, html)


def preview_csp(frontend_origins: list[str]) -> str:
    frame_ancestors = " ".join(origin.rstrip("/") for origin in frontend_origins if origin)
    return (
        "default-src 'none'; "
        "script-src 'self' 'unsafe-inline' blob:; "
        "style-src 'self' 'unsafe-inline' blob:; "
        "img-src 'self' data: blob:; "
        "font-src 'self' data: blob:; "
        "media-src 'self' data: blob:; "
        "connect-src 'none'; "
        "frame-src 'none'; "
        "worker-src 'self' blob:; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'none'; "
        "sandbox allow-scripts; "
        + (f"frame-ancestors {frame_ancestors};" if frame_ancestors else "frame-ancestors 'none';")
    )
