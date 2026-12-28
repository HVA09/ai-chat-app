import base64
import io
import zipfile
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app.models.project_preview_artifact import ProjectPreviewArtifact
from app.routers import projects as projects_router
from app.schemas.project_preview import PreviewBuildResponse
from app.services.project_preview_artifacts import PublishedPreview
from app.services.project_preview_artifact_registry import register_preview_artifact


def _register_and_login(client, email: str):
    client.post(
        "/auth/register",
        json={"email": email, "password": "StrongPass123"},
    )
    response = client.post(
        "/auth/login",
        json={"email": email, "password": "StrongPass123"},
    )
    assert response.status_code == 200
    return client.cookies.get("access_token")


def _build_response(content: bytes) -> PreviewBuildResponse:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("dist/index.html", content)
    payload = buffer.getvalue()
    return PreviewBuildResponse(
        entrypoint="dist/index.html",
        artifact_base64=base64.b64encode(payload).decode("ascii"),
        artifact_size_bytes=len(payload),
    )


def test_preview_artifact_registry_supersedes_previous(db_session, client, monkeypatch):
    token = _register_and_login(client, "artifact-registry@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    workspace = client.post(
        "/workspaces",
        json={"name": "Artifacts"},
        headers=headers,
    ).json()
    project = client.post(
        "/projects",
        json={"workspace_id": workspace["id"], "name": "Registry"},
        headers=headers,
    ).json()

    from app.services import storage_cleanup_outbox

    monkeypatch.setattr(storage_cleanup_outbox, "dispatch_storage_cleanup", lambda: None)

    from app.services.storage_profiles import get_or_create_active_storage_profile
    storage_profile = get_or_create_active_storage_profile(db_session)
    db_session.flush()

    first = PublishedPreview(
        artifact_id="artifact-one",
        storage_profile_id=storage_profile.id,
        token="v1.one",
        expires_at=int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()),
        entrypoint="dist/index.html",
        file_paths=("dist/index.html",),
        size_bytes=10,
    )
    second = PublishedPreview(
        artifact_id="artifact-two",
        storage_profile_id=storage_profile.id,
        token="v1.two",
        expires_at=int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()),
        entrypoint="dist/index.html",
        file_paths=("dist/index.html", "dist/app.js"),
        size_bytes=20,
    )

    register_preview_artifact(
        db_session,
        project["id"],
        first,
        first.size_bytes,
        list(first.file_paths),
    )
    register_preview_artifact(
        db_session,
        project["id"],
        second,
        second.size_bytes,
        list(second.file_paths),
    )

    rows = (
        db_session.query(ProjectPreviewArtifact)
        .filter(ProjectPreviewArtifact.project_id == project["id"])
        .order_by(ProjectPreviewArtifact.artifact_id.asc())
        .all()
    )
    assert [row.artifact_id for row in rows] == ["artifact-one", "artifact-two"]
    assert [row.status for row in rows] == ["superseded", "active"]

    from app.models.storage_cleanup_outbox import StorageCleanupOutbox
    cleanup_rows = (
        db_session.query(StorageCleanupOutbox)
        .filter(StorageCleanupOutbox.object_key.like(f"previews/{project['id']}/artifact-one/%"))
        .all()
    )
    assert [row.object_key for row in cleanup_rows] == [
        f"previews/{project['id']}/artifact-one/dist/index.html"
    ]
    assert all(row.status == "pending" for row in cleanup_rows)


def test_preview_artifact_routes_are_managed_and_isolated(client, db_session, monkeypatch):
    owner_token = _register_and_login(client, "artifact-owner@example.com")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    workspace = client.post(
        "/workspaces",
        json={"name": "Artifact Owner"},
        headers=owner_headers,
    ).json()
    project = client.post(
        "/projects",
        json={"workspace_id": workspace["id"], "name": "Preview History"},
        headers=owner_headers,
    ).json()

    for path, content in (
        ("package.json", '{"name":"demo","scripts":{"build":"vite build"}}'),
        ("src/main.jsx", "export default 1;"),
    ):
        response = client.post(
            f"/projects/{project['id']}/files",
            json={"path": path, "content": content},
            headers=owner_headers,
        )
        assert response.status_code == 201

    first = _build_response(b"<html>one</html>")
    second = _build_response(b"<html>two</html>")
    builder = AsyncMock(side_effect=[first, second])
    monkeypatch.setattr(projects_router, "build_javascript_preview", builder)

    first_response = client.post(
        f"/projects/{project['id']}/preview-build",
        headers=owner_headers,
    )
    assert first_response.status_code == 200
    first_artifact_id = first_response.json()["preview_url"].split("/preview-artifacts/")[1].split("/")[0]

    second_response = client.post(
        f"/projects/{project['id']}/preview-build",
        headers=owner_headers,
    )
    assert second_response.status_code == 200
    second_data = second_response.json()
    second_artifact_id = second_data["preview_url"].split("/preview-artifacts/")[1].split("/")[0]
    assert second_artifact_id != first_artifact_id

    history = client.get(
        f"/projects/{project['id']}/preview-artifacts",
        headers=owner_headers,
    )
    assert history.status_code == 200
    assert len(history.json()) == 2
    assert history.json()[0]["status"] == "active"
    assert history.json()[1]["status"] == "superseded"

    preview_path = second_data["preview_url"].split(f"/projects/{project['id']}/preview-artifacts/", 1)[1]
    preview = client.get(f"/projects/{project['id']}/preview-artifacts/{preview_path}")
    assert preview.status_code == 200

    outsider_token = _register_and_login(client, "artifact-outsider@example.com")
    outsider_headers = {"Authorization": f"Bearer {outsider_token}"}
    assert client.get(
        f"/projects/{project['id']}/preview-artifacts",
        headers=outsider_headers,
    ).status_code == 404
    assert client.delete(
        f"/projects/{project['id']}/preview-artifacts/{second_artifact_id}",
        headers=outsider_headers,
    ).status_code == 404

    deleted = client.delete(
        f"/projects/{project['id']}/preview-artifacts/{second_artifact_id}",
        headers=owner_headers,
    )
    assert deleted.status_code == 204

    from app.models.storage_cleanup_outbox import StorageCleanupOutbox
    manual_delete_intents = (
        db_session.query(StorageCleanupOutbox)
        .filter(StorageCleanupOutbox.object_key.like(
            f"previews/{project['id']}/{second_artifact_id}/%"
        ))
        .all()
    )
    assert len(manual_delete_intents) == 1
    assert manual_delete_intents[0].status == "pending"

    assert client.get(
        f"/projects/{project['id']}/preview-artifacts",
        headers=owner_headers,
    ).json()[0]["artifact_id"] == first_artifact_id

    revoked = client.get(f"/projects/{project['id']}/preview-artifacts/{preview_path}")
    assert revoked.status_code == 404


def test_preview_artifact_expires_and_is_cleaned(client, db_session, monkeypatch):
    token = _register_and_login(client, "artifact-expiry@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    workspace = client.post(
        "/workspaces",
        json={"name": "Expiry Workspace"},
        headers=headers,
    ).json()
    project = client.post(
        "/projects",
        json={"workspace_id": workspace["id"], "name": "Expiry"},
        headers=headers,
    ).json()

    from app.services.storage_profiles import get_or_create_active_storage_profile
    storage_profile = get_or_create_active_storage_profile(db_session)
    expired = ProjectPreviewArtifact(
        project_id=project["id"],
        artifact_id="expired-artifact",
        storage_profile_id=storage_profile.id,
        entrypoint="dist/index.html",
        artifact_root="dist",
        size_bytes=10,
        file_count=1,
        files_manifest=["dist/index.html"],
        status="active",
        expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
    )
    db_session.add(expired)
    db_session.commit()

    dispatches = []
    from app.services import storage_cleanup_outbox
    monkeypatch.setattr(
        storage_cleanup_outbox,
        "dispatch_storage_cleanup",
        lambda: dispatches.append("wake"),
    )
    response = client.get(
        f"/projects/{project['id']}/preview-artifacts",
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()[0]["status"] == "expired"
    assert dispatches == ["wake"]

    from app.models.storage_cleanup_outbox import StorageCleanupOutbox
    cleanup_rows = (
        db_session.query(StorageCleanupOutbox)
        .filter(StorageCleanupOutbox.object_key == (
            f"previews/{project['id']}/expired-artifact/dist/index.html"
        ))
        .all()
    )
    assert len(cleanup_rows) == 1
    assert cleanup_rows[0].status == "pending"
    assert cleanup_rows[0].storage_profile_id == storage_profile.id

    row = db_session.get(ProjectPreviewArtifact, expired.id)
    assert row.status == "expired"


def test_delete_project_commits_preview_cleanup_intents_before_dispatch(
    client, db_session, monkeypatch
):
    from app.models.storage_cleanup_outbox import StorageCleanupOutbox

    token = _register_and_login(client, "artifact-delete-outbox@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    workspace = client.post(
        "/workspaces",
        json={"name": "Artifact Delete Outbox"},
        headers=headers,
    ).json()
    project = client.post(
        "/projects",
        json={"workspace_id": workspace["id"], "name": "Delete Preview"},
        headers=headers,
    ).json()

    from app.services.storage_profiles import get_or_create_active_storage_profile
    storage_profile = get_or_create_active_storage_profile(db_session)
    db_session.flush()
    published = PublishedPreview(
        artifact_id="preview-delete-001",
        storage_profile_id=storage_profile.id,
        token="v1.test",
        expires_at=int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()),
        entrypoint="dist/index.html",
        file_paths=("dist/index.html", "dist/assets/app.js"),
        size_bytes=32,
    )
    register_preview_artifact(
        db_session,
        project["id"],
        published,
        published.size_bytes,
        list(published.file_paths),
    )
    db_session.commit()

    dispatches = []
    from app.services import storage_cleanup_outbox

    monkeypatch.setattr(
        storage_cleanup_outbox, "dispatch_storage_cleanup", lambda: dispatches.append("wake")
    )

    response = client.delete(f"/projects/{project['id']}", headers=headers)
    assert response.status_code == 204
    assert dispatches == ["wake"]

    rows = (
        db_session.query(StorageCleanupOutbox)
        .filter(StorageCleanupOutbox.operation == "delete_file")
        .order_by(StorageCleanupOutbox.object_key.asc())
        .all()
    )
    expected_prefix = f"previews/{project['id']}/{published.artifact_id}/"
    preview_rows = [row for row in rows if (row.object_key or "").startswith(expected_prefix)]
    assert [row.object_key for row in preview_rows] == [
        f"{expected_prefix}dist/assets/app.js",
        f"{expected_prefix}dist/index.html",
    ]
    assert all(row.status == "pending" for row in preview_rows)
    assert all(row.storage_profile_id for row in preview_rows)
    assert all(row.fallback_path.startswith("previews/") for row in preview_rows)
    assert db_session.query(ProjectPreviewArtifact).filter(
        ProjectPreviewArtifact.project_id == project["id"]
    ).count() == 0


def test_delete_project_fails_closed_for_legacy_preview_without_storage_provenance(
    client, db_session, monkeypatch
):
    token = _register_and_login(client, "artifact-legacy-provenance@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    workspace = client.post(
        "/workspaces",
        json={"name": "Legacy Preview Workspace"},
        headers=headers,
    ).json()
    project = client.post(
        "/projects",
        json={"workspace_id": workspace["id"], "name": "Legacy Preview"},
        headers=headers,
    ).json()
    artifact = ProjectPreviewArtifact(
        project_id=project["id"],
        artifact_id="legacy-preview-without-profile",
        entrypoint="dist/index.html",
        artifact_root="dist",
        size_bytes=10,
        file_count=1,
        files_manifest=["dist/index.html"],
        status="active",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        storage_profile_id=None,
    )
    db_session.add(artifact)
    db_session.commit()

    dispatches = []
    monkeypatch.setattr(
        projects_router, "dispatch_storage_cleanup", lambda: dispatches.append("wake")
    )
    response = client.delete(f"/projects/{project['id']}", headers=headers)

    assert response.status_code == 503
    assert dispatches == []
    assert db_session.query(ProjectPreviewArtifact).filter(
        ProjectPreviewArtifact.project_id == project["id"]
    ).count() == 1


def test_partial_preview_publication_queues_cleanup_on_captured_profile(
    client, db_session, monkeypatch
):
    token = _register_and_login(client, "preview-partial-write@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    workspace = client.post(
        "/workspaces",
        json={"name": "Partial Preview Cleanup"},
        headers=headers,
    ).json()
    project = client.post(
        "/projects",
        json={"workspace_id": workspace["id"], "name": "Partial Publish"},
        headers=headers,
    ).json()
    for path, content in (
        ("package.json", '{"name":"demo","scripts":{"build":"vite build"}}'),
        ("src/main.jsx", "export default 1;"),
    ):
        assert client.post(
            f"/projects/{project['id']}/files",
            json={"path": path, "content": content},
            headers=headers,
        ).status_code == 201

    build = _build_response(b"<html>partial</html>")
    monkeypatch.setattr(projects_router, "build_javascript_preview", AsyncMock(return_value=build))
    attempted = {}

    def fail_after_first_write(project_id, _build, *, storage_profile_id):
        object_key = f"previews/{project_id}/partial-artifact/dist/index.html"
        attempted["key"] = object_key
        attempted["profile"] = storage_profile_id
        from app.services.storage_profiles import capture_active_storage_binding

        captured_profile_id, captured_binding = capture_active_storage_binding()
        assert captured_profile_id == storage_profile_id
        raise projects_router.PreviewArtifactError(
            "simulated provider failure after first write",
            storage_profile_id=storage_profile_id,
            storage_binding=captured_binding,
            cleanup_object_keys=(object_key,),
        )

    monkeypatch.setattr(projects_router, "publish_preview_artifact", fail_after_first_write)
    dispatches = []
    monkeypatch.setattr(
        projects_router,
        "dispatch_storage_cleanup",
        lambda: dispatches.append("wake"),
    )

    response = client.post(
        f"/projects/{project['id']}/preview-build",
        headers=headers,
    )

    assert response.status_code == 503
    assert dispatches == ["wake"]
    from app.models.storage_cleanup_outbox import StorageCleanupOutbox

    row = db_session.query(StorageCleanupOutbox).filter_by(
        object_key=attempted["key"]
    ).one()
    assert row.storage_profile_id == attempted["profile"]
    assert row.status == "pending"
    assert row.fallback_path.startswith(".generated-objects/")


def test_preview_registry_refuses_to_relabel_same_artifact_across_profiles(
    client, db_session, tmp_path, monkeypatch
):
    from app.config import settings
    from app.services.storage_profiles import get_or_create_active_storage_profile
    from app.services.project_preview_artifact_registry import register_preview_artifact

    token = _register_and_login(client, "preview-binding-conflict@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    workspace = client.post(
        "/workspaces",
        json={"name": "Preview Binding Conflict"},
        headers=headers,
    ).json()
    project = client.post(
        "/projects",
        json={"workspace_id": workspace["id"], "name": "Binding Conflict"},
        headers=headers,
    ).json()

    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path / "profile-one"))
    profile_one = get_or_create_active_storage_profile(db_session)
    db_session.commit()
    first = PublishedPreview(
        artifact_id="same-artifact-id",
        token="v1.one",
        expires_at=int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()),
        entrypoint="dist/index.html",
        file_paths=("dist/index.html",),
        size_bytes=10,
        storage_profile_id=profile_one.id,
    )
    register_preview_artifact(
        db_session, project["id"], first, first.size_bytes, list(first.file_paths)
    )

    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path / "profile-two"))
    profile_two = get_or_create_active_storage_profile(db_session)
    db_session.commit()
    second = PublishedPreview(
        artifact_id="same-artifact-id",
        token="v1.two",
        expires_at=int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()),
        entrypoint="dist/index.html",
        file_paths=("dist/index.html",),
        size_bytes=10,
        storage_profile_id=profile_two.id,
    )

    with pytest.raises(projects_router.PreviewArtifactError, match="different storage profile"):
        register_preview_artifact(
            db_session, project["id"], second, second.size_bytes, list(second.file_paths)
        )

    db_session.expire_all()
    saved = db_session.query(ProjectPreviewArtifact).filter_by(
        project_id=project["id"],
        artifact_id="same-artifact-id",
    ).one()
    assert saved.storage_profile_id == profile_one.id
