import base64
import io
import zipfile
from datetime import datetime, timedelta, timezone

import pytest

from app.models.project_preview_artifact import ProjectPreviewArtifact

from app.schemas.project_preview import PreviewBuildResponse
from app.services import project_preview_artifacts as artifacts


def _build_response(files: dict[str, bytes], entrypoint: str = "dist/index.html") -> PreviewBuildResponse:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, data in files.items():
            archive.writestr(path, data)
    payload = buffer.getvalue()
    return PreviewBuildResponse(
        entrypoint=entrypoint,
        artifact_base64=base64.b64encode(payload).decode("ascii"),
        artifact_size_bytes=len(payload),
    )


def test_preview_token_is_project_and_artifact_scoped(monkeypatch):
    monkeypatch.setattr(artifacts.settings, "JWT_SECRET_KEY", "test-secret")
    token, _ = artifacts.issue_preview_token(10, "artifact", "dist")
    assert artifacts.verify_preview_token(10, "artifact", token) == "dist"

    with pytest.raises(artifacts.PreviewArtifactError):
        artifacts.verify_preview_token(11, "artifact", token)


def test_publish_preview_rejects_zip_path_traversal(monkeypatch):
    monkeypatch.setattr(artifacts, "put_bytes", lambda *args, **kwargs: None)
    build = _build_response({"../index.html": b"<html></html>"})

    from app.services.storage_profiles import active_storage_profile_identity
    profile_id, _identity = active_storage_profile_identity()
    with pytest.raises(artifacts.PreviewArtifactError):
        artifacts.publish_preview_artifact(
            1, build, storage_profile_id=profile_id
        )


def test_publish_preview_stores_only_regular_files(monkeypatch):
    stored = {}

    def fake_put(content, key, content_type, *, binding=None):
        stored[key] = (content, content_type, binding)

    monkeypatch.setattr(artifacts, "put_bytes", fake_put)
    monkeypatch.setattr(artifacts.settings, "JWT_SECRET_KEY", "test-secret")
    build = _build_response(
        {
            "dist/index.html": b"<html><script src=\"/assets/app.js\"></script></html>",
            "dist/assets/app.js": b"console.log(1);",
        }
    )

    from app.services.storage_profiles import active_storage_profile_identity
    profile_id, _identity = active_storage_profile_identity()
    published = artifacts.publish_preview_artifact(
        1, build, storage_profile_id=profile_id
    )

    assert published.artifact_id
    assert published.entrypoint == "dist/index.html"
    assert any(key.endswith("/dist/index.html") for key in stored)
    assert any(key.endswith("/dist/assets/app.js") for key in stored)


def test_preview_absolute_urls_are_rewritten_inside_artifact_route():
    html = '<script src="/assets/app.js"></script><link href="https://cdn.example/app.css">'
    rewritten = artifacts.rewrite_absolute_preview_urls(html, 1, "abc", "token", "dist")
    assert "/projects/1/preview-artifacts/abc/token/dist/assets/app.js" in rewritten
    assert "https://cdn.example/app.css" in rewritten


def test_preview_csp_blocks_network_api_access():
    csp = artifacts.preview_csp(["https://frontend.example"])
    assert "sandbox allow-scripts" in csp
    assert "connect-src 'none'" in csp
    assert "frame-ancestors https://frontend.example;" in csp



def test_preview_route_sets_csp_sandbox_without_x_frame_deny(client, db_session, monkeypatch):
    from app.routers import projects as projects_router

    registered = client.post(
        "/auth/register",
        json={"email": "preview-route@example.com", "password": "StrongPass123"},
    )
    assert registered.status_code == 201
    client.post(
        "/auth/login",
        json={"email": "preview-route@example.com", "password": "StrongPass123"},
    )
    access_token = client.cookies.get("access_token")
    headers = {"Authorization": f"Bearer {access_token}"}
    workspace = client.post(
        "/workspaces",
        json={"name": "Preview Route"},
        headers=headers,
    ).json()
    project = client.post(
        "/projects",
        json={"workspace_id": workspace["id"], "name": "Preview"},
        headers=headers,
    ).json()
    db_session.add(
        ProjectPreviewArtifact(
            project_id=project["id"],
            artifact_id="artifact",
            entrypoint="dist/index.html",
            artifact_root="dist",
            size_bytes=1,
            file_count=1,
            files_manifest=["dist/index.html"],
            status="active",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
    )
    db_session.commit()


    monkeypatch.setattr(projects_router, "verify_preview_token", lambda *args, **kwargs: "dist")
    monkeypatch.setattr(
        projects_router,
        "read_preview_file",
        lambda *args, **kwargs: (b"<html><script src=\"/assets/app.js\"></script></html>", "text/html"),
    )

    response = client.get(
        f"/projects/{project['id']}/preview-artifacts/artifact/v1.token/dist/index.html"
    )

    assert response.status_code == 200
    assert "sandbox allow-scripts" in response.headers["content-security-policy"]
    assert "connect-src 'none'" in response.headers["content-security-policy"]
    assert "X-Frame-Options" not in response.headers
    assert f"/projects/{project['id']}/preview-artifacts/artifact/v1.token/dist/assets/app.js" in response.text


def test_publish_preview_rejects_duplicate_normalized_paths(monkeypatch):
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("dist/index.html", b"<html></html>")
        archive.writestr("dist/./index.html", b"<html>second</html>")
    payload = buffer.getvalue()

    build = PreviewBuildResponse(
        entrypoint="dist/index.html",
        artifact_base64=base64.b64encode(payload).decode("ascii"),
        artifact_size_bytes=len(payload),
    )
    monkeypatch.setattr(artifacts, "put_bytes", lambda *args, **kwargs: None)

    from app.services.storage_profiles import active_storage_profile_identity
    profile_id, _identity = active_storage_profile_identity()
    with pytest.raises(artifacts.PreviewArtifactError):
        artifacts.publish_preview_artifact(
            1, build, storage_profile_id=profile_id
        )


def test_publish_preview_fails_closed_if_storage_binding_changes(monkeypatch):
    stored = []
    monkeypatch.setattr(
        artifacts,
        "put_bytes",
        lambda *args, **kwargs: stored.append(args),
    )
    monkeypatch.setattr(artifacts.settings, "JWT_SECRET_KEY", "test-secret")
    monkeypatch.setattr(
        "app.services.storage_profiles.active_storage_profile_identity",
        lambda: ("different-profile", {}),
    )
    build = _build_response({"dist/index.html": b"<html>bound</html>"})

    with pytest.raises(artifacts.PreviewArtifactError, match="تغير إعداد التخزين"):
        artifacts.publish_preview_artifact(
            1, build, storage_profile_id="captured-profile"
        )

    assert stored == []


def test_read_preview_fails_closed_when_recorded_binding_is_not_active(monkeypatch):
    reads = []
    monkeypatch.setattr(
        artifacts,
        "get_bytes",
        lambda *args, **kwargs: reads.append(args) or b"content",
    )
    monkeypatch.setattr(
        "app.services.storage_profiles.active_storage_profile_identity",
        lambda: ("different-profile", {}),
    )

    with pytest.raises(artifacts.PreviewArtifactError, match="not active"):
        artifacts.read_preview_file(
            1,
            "artifact",
            "dist/index.html",
            storage_profile_id="captured-profile",
        )

    assert reads == []


def test_publish_preview_reuses_one_captured_storage_binding(monkeypatch):
    captured = {
        "provider": "s3",
        "bucket": "bucket-a",
        "endpoint_url": "https://s3-a.example",
    }
    calls = []

    monkeypatch.setattr(
        "app.services.storage_profiles.capture_active_storage_binding",
        lambda: ("profile-a", captured),
    )
    monkeypatch.setattr(
        artifacts,
        "put_bytes",
        lambda content, key, content_type, *, binding=None: calls.append(
            binding
        ),
    )
    monkeypatch.setattr(artifacts.settings, "JWT_SECRET_KEY", "test-secret")

    published = artifacts.publish_preview_artifact(
        1,
        _build_response({
            "dist/index.html": b"<html></html>",
            "dist/assets/app.js": b"console.log('ok')",
        }),
        storage_profile_id="profile-a",
    )

    assert published.storage_profile_id == "profile-a"
    assert published.storage_binding is captured
    assert len(calls) == 2
    assert all(binding is captured for binding in calls)


def test_read_preview_passes_captured_storage_binding_to_storage(monkeypatch):
    captured = {
        "provider": "s3",
        "bucket": "bucket-a",
        "endpoint_url": "https://s3-a.example",
    }
    calls = []

    monkeypatch.setattr(
        "app.services.storage_profiles.capture_active_storage_binding",
        lambda: ("profile-a", captured),
    )
    monkeypatch.setattr(
        artifacts,
        "get_bytes",
        lambda key, max_bytes=None, *, binding=None: calls.append(
            (key, binding)
        ) or b"content",
    )

    content, content_type = artifacts.read_preview_file(
        1,
        "artifact",
        "dist/index.html",
        storage_profile_id="profile-a",
    )

    assert content == b"content"
    assert content_type == "text/html"
    assert len(calls) == 1
    assert calls[0][1] is captured
