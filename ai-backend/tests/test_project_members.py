"""ProjectMember mutation authorization and PostgreSQL serialization tests."""

import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.database import get_db
from app.main import app
from app.models.audit_log import AuditLog
from app.models.project_member import ProjectMember, ProjectMemberRole
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from tests.conftest import TestingSessionLocal


_created_emails = None
_created_workspace_ids = None


@pytest.fixture(autouse=True)
def cleanup_g2a_test_records():
    global _created_emails, _created_workspace_ids
    _created_emails = []
    _created_workspace_ids = []
    yield
    with TestingSessionLocal() as session:
        if _created_workspace_ids:
            session.query(Workspace).filter(
                Workspace.id.in_(_created_workspace_ids)
            ).delete(synchronize_session=False)
        if _created_emails:
            session.query(User).filter(User.email.in_(_created_emails)).delete(
                synchronize_session=False
            )
        session.commit()
    _created_emails = None
    _created_workspace_ids = None


@pytest.fixture
def isolated_client():
    """Use independent request sessions so lock tests exercise real PostgreSQL sessions."""
    previous_overrides = app.dependency_overrides.copy()

    def override_get_db():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous_overrides)


def _register_and_login(client, email):
    if _created_emails is not None:
        _created_emails.append(email)
    response = client.post(
        "/auth/register",
        json={"email": email, "password": "StrongPass123"},
    )
    assert response.status_code in {200, 201, 409}
    login = client.post(
        "/auth/login",
        json={"email": email, "password": "StrongPass123"},
    )
    assert login.status_code == 200
    return {"Authorization": f"Bearer {client.cookies.get('access_token')}"}


def _invite_workspace_member(
    client, owner_headers, member_email, monkeypatch, workspace_id
):
    member_headers = _register_and_login(client, member_email)
    captured = {}
    monkeypatch.setattr(
        "app.routers.workspace_members.send_workspace_invitation_email",
        lambda **kwargs: captured.update(kwargs),
    )
    invitation = client.post(
        f"/workspaces/{workspace_id}/invitations",
        json={"email": member_email, "role": "member"},
        headers=owner_headers,
    )
    assert invitation.status_code == 201
    accepted = client.post(
        "/workspace-invitations/accept",
        json={"token": captured["token"]},
        headers=member_headers,
    )
    assert accepted.status_code == 200
    rows = client.get(
        f"/workspaces/{workspace_id}/members",
        headers=owner_headers,
    )
    assert rows.status_code == 200
    member = next(row for row in rows.json() if row["email"] == member_email)
    return {"row": member, "headers": member_headers}


def _setup_project(client, monkeypatch, prefix, member_count=1):
    suffix = uuid4().hex[:10]
    owner_email = f"{prefix}-owner-{suffix}@example.com"
    owner_headers = _register_and_login(client, owner_email)
    workspace_response = client.post(
        "/workspaces",
        json={"name": f"{prefix}-{suffix}"},
        headers=owner_headers,
    )
    assert workspace_response.status_code == 201
    workspace = workspace_response.json()
    if _created_workspace_ids is not None:
        _created_workspace_ids.append(workspace["id"])
    project_response = client.post(
        "/projects",
        json={"workspace_id": workspace["id"], "name": f"{prefix}-project-{suffix}"},
        headers=owner_headers,
    )
    assert project_response.status_code == 201
    project = project_response.json()

    members = []
    for index in range(member_count):
        email = f"{prefix}-member-{index}-{suffix}@example.com"
        members.append(
            _invite_workspace_member(
                client, owner_headers, email, monkeypatch, workspace["id"]
            )
        )
    return owner_headers, owner_email, workspace, project, members


def _add_project_member(client, owner_headers, project_id, user_id, role="viewer"):
    return client.post(
        f"/projects/{project_id}/members",
        json={"user_id": user_id, "role": role},
        headers=owner_headers,
    )


def test_add_project_member_allows_authorized_manager(isolated_client, monkeypatch):
    owner, _, _, project, members = _setup_project(
        isolated_client, monkeypatch, "add-authorized"
    )
    response = _add_project_member(
        isolated_client, owner, project["id"], members[0]["row"]["user_id"], "editor"
    )
    assert response.status_code == 201
    assert response.json()["role"] == "editor"


def test_add_project_member_rejects_unauthorized_actor(isolated_client, monkeypatch):
    client = isolated_client
    owner, _, _, project, members = _setup_project(
        client, monkeypatch, "add-unauthorized", member_count=2
    )
    viewer = _add_project_member(
        client, owner, project["id"], members[0]["row"]["user_id"], "viewer"
    )
    assert viewer.status_code == 201
    denied = _add_project_member(
        client, members[0]["headers"], project["id"], members[1]["row"]["user_id"]
    )
    assert denied.status_code == 403


def test_add_project_member_rejects_user_without_workspace_membership(
    isolated_client, monkeypatch
):
    client = isolated_client
    owner, _, _, project, _ = _setup_project(
        client, monkeypatch, "add-no-workspace-member"
    )
    outsider_email = f"outsider-{uuid4().hex[:10]}@example.com"
    _register_and_login(client, outsider_email)
    with TestingSessionLocal() as session:
        outsider_id = (
            session.query(User.id).filter(User.email == outsider_email).scalar()
        )
    response = _add_project_member(client, owner, project["id"], outsider_id)
    assert response.status_code == 404


def test_add_project_member_handles_existing_membership(isolated_client, monkeypatch):
    client = isolated_client
    owner, _, _, project, members = _setup_project(client, monkeypatch, "add-existing")
    user_id = members[0]["row"]["user_id"]
    assert _add_project_member(client, owner, project["id"], user_id).status_code == 201
    assert _add_project_member(client, owner, project["id"], user_id).status_code == 409


def test_update_project_member_allows_authorized_manager(isolated_client, monkeypatch):
    client = isolated_client
    owner, _, _, project, members = _setup_project(
        client, monkeypatch, "update-authorized"
    )
    created = _add_project_member(
        client, owner, project["id"], members[0]["row"]["user_id"]
    )
    response = client.patch(
        f"/projects/{project['id']}/members/{created.json()['id']}",
        json={"role": "editor"},
        headers=owner,
    )
    assert response.status_code == 200
    assert response.json()["role"] == "editor"


def test_update_project_member_rejects_unauthorized_actor(isolated_client, monkeypatch):
    client = isolated_client
    owner, _, _, project, members = _setup_project(
        client, monkeypatch, "update-unauthorized", member_count=2
    )
    target = _add_project_member(
        client, owner, project["id"], members[1]["row"]["user_id"]
    )
    viewer = _add_project_member(
        client, owner, project["id"], members[0]["row"]["user_id"]
    )
    assert viewer.status_code == 201
    response = client.patch(
        f"/projects/{project['id']}/members/{target.json()['id']}",
        json={"role": "editor"},
        headers=members[0]["headers"],
    )
    assert response.status_code == 403


def test_update_project_member_rejects_missing_member(isolated_client, monkeypatch):
    client = isolated_client
    owner, _, _, project, _ = _setup_project(client, monkeypatch, "update-missing")
    response = client.patch(
        f"/projects/{project['id']}/members/2147483647",
        json={"role": "editor"},
        headers=owner,
    )
    assert response.status_code == 404


def test_update_project_member_rejects_member_from_another_project(
    isolated_client, monkeypatch
):
    client = isolated_client
    owner, _, _, project, members = _setup_project(
        client, monkeypatch, "update-other-project"
    )
    other = client.post(
        "/projects",
        json={
            "workspace_id": project["workspace_id"],
            "name": f"other-{uuid4().hex[:8]}",
        },
        headers=owner,
    )
    assert other.status_code == 201
    member = _add_project_member(
        client, owner, other.json()["id"], members[0]["row"]["user_id"]
    )
    response = client.patch(
        f"/projects/{project['id']}/members/{member.json()['id']}",
        json={"role": "editor"},
        headers=owner,
    )
    assert response.status_code == 404


def test_update_project_member_applies_only_supported_role_changes(
    isolated_client, monkeypatch
):
    client = isolated_client
    owner, _, _, project, members = _setup_project(
        client, monkeypatch, "update-roles"
    )
    member = _add_project_member(
        client, owner, project["id"], members[0]["row"]["user_id"]
    )
    member_id = member.json()["id"]
    for role in ("editor", "manager", "viewer"):
        response = client.patch(
            f"/projects/{project['id']}/members/{member_id}",
            json={"role": role},
            headers=owner,
        )
        assert response.status_code == 200
        assert response.json()["role"] == role
    invalid = client.patch(
        f"/projects/{project['id']}/members/{member_id}",
        json={"role": "owner"},
        headers=owner,
    )
    assert invalid.status_code == 422


def test_remove_project_member_allows_authorized_manager(isolated_client, monkeypatch):
    client = isolated_client
    owner, _, _, project, members = _setup_project(
        client, monkeypatch, "remove-authorized"
    )
    member = _add_project_member(
        client, owner, project["id"], members[0]["row"]["user_id"]
    )
    response = client.delete(
        f"/projects/{project['id']}/members/{member.json()['id']}",
        headers=owner,
    )
    assert response.status_code == 204


def test_remove_project_member_rejects_unauthorized_actor(isolated_client, monkeypatch):
    client = isolated_client
    owner, _, _, project, members = _setup_project(
        client, monkeypatch, "remove-unauthorized", member_count=2
    )
    target = _add_project_member(
        client, owner, project["id"], members[1]["row"]["user_id"]
    )
    viewer = _add_project_member(
        client, owner, project["id"], members[0]["row"]["user_id"]
    )
    assert viewer.status_code == 201
    response = client.delete(
        f"/projects/{project['id']}/members/{target.json()['id']}",
        headers=members[0]["headers"],
    )
    assert response.status_code == 403


def test_remove_project_member_rejects_missing_member(isolated_client, monkeypatch):
    client = isolated_client
    owner, _, _, project, _ = _setup_project(client, monkeypatch, "remove-missing")
    response = client.delete(
        f"/projects/{project['id']}/members/2147483647",
        headers=owner,
    )
    assert response.status_code == 404


def test_remove_project_member_rejects_member_from_another_project(
    isolated_client, monkeypatch
):
    client = isolated_client
    owner, _, _, project, members = _setup_project(
        client, monkeypatch, "remove-other-project"
    )
    other = client.post(
        "/projects",
        json={
            "workspace_id": project["workspace_id"],
            "name": f"other-{uuid4().hex[:8]}",
        },
        headers=owner,
    )
    assert other.status_code == 201
    member = _add_project_member(
        client, owner, other.json()["id"], members[0]["row"]["user_id"]
    )
    response = client.delete(
        f"/projects/{project['id']}/members/{member.json()['id']}",
        headers=owner,
    )
    assert response.status_code == 404


@pytest.mark.parametrize("operation", ["add", "update", "remove"])
def test_project_member_mutation_rechecks_actor_authorization_after_workspace_lock_wait(
    isolated_client, monkeypatch, operation
):
    client = isolated_client
    owner, owner_email, workspace, project, members = _setup_project(
        client,
        monkeypatch,
        f"lock-recheck-{operation}",
        member_count=2 if operation == "add" else 1,
    )
    existing_user_id = members[0]["row"]["user_id"]
    existing = _add_project_member(
        client, owner, project["id"], existing_user_id, "viewer"
    )
    assert existing.status_code == 201
    target_user_id = (
        members[1]["row"]["user_id"] if operation == "add" else existing_user_id
    )

    blocker = TestingSessionLocal()
    blocker.query(Workspace.id).filter(
        Workspace.id == workspace["id"]
    ).with_for_update().one()
    blocker_pid = blocker.execute(text("SELECT pg_backend_pid()")).scalar_one()
    audit_types = ("project_member_added", "project_member_removed")
    audit_count_before = (
        blocker.query(AuditLog)
        .filter(
            AuditLog.workspace_id == workspace["id"],
            AuditLog.event_type.in_(audit_types),
        )
        .count()
    )

    if operation == "add":
        request = lambda: _add_project_member(
            client, owner, project["id"], target_user_id, "editor"
        )
    elif operation == "update":
        request = lambda: client.patch(
            f"/projects/{project['id']}/members/{existing.json()['id']}",
            json={"role": "editor"},
            headers=owner,
        )
    else:
        request = lambda: client.delete(
            f"/projects/{project['id']}/members/{existing.json()['id']}",
            headers=owner,
        )

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(request)
            deadline = time.monotonic() + 8
            blocked_pids = []
            while time.monotonic() < deadline:
                blocked_pids = (
                    blocker.execute(
                        text(
                            "SELECT pid FROM pg_stat_activity "
                            "WHERE :blocker_pid = ANY(pg_blocking_pids(pid))"
                        ),
                        {"blocker_pid": blocker_pid},
                    )
                    .scalars()
                    .all()
                )
                if blocked_pids:
                    break
                time.sleep(0.05)
            assert blocked_pids, "request did not block on the held Workspace row lock"

            actor_id = blocker.query(User.id).filter(User.email == owner_email).scalar()
            actor_membership = (
                blocker.query(WorkspaceMember)
                .filter(
                    WorkspaceMember.workspace_id == workspace["id"],
                    WorkspaceMember.user_id == actor_id,
                )
                .one()
            )
            blocker.delete(actor_membership)
            blocker.commit()
            response = future.result(timeout=10)

        assert response.status_code == 404
        with TestingSessionLocal() as verify:
            rows = (
                verify.query(ProjectMember)
                .filter(
                    ProjectMember.project_id == project["id"],
                    ProjectMember.user_id == target_user_id,
                )
                .all()
            )
            if operation == "add":
                assert rows == []
            else:
                assert len(rows) == 1
                assert rows[0].role == ProjectMemberRole.viewer
            audit_count_after = (
                verify.query(AuditLog)
                .filter(
                    AuditLog.workspace_id == workspace["id"],
                    AuditLog.event_type.in_(audit_types),
                )
                .count()
            )
            assert audit_count_after == audit_count_before
    finally:
        blocker.rollback()
        blocker.close()
