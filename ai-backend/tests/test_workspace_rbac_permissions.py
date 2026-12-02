"""Regression tests for workspace settings and billing RBAC."""

from app.models.user import User


def _register_and_login(client, email, password="StrongPass123"):
    client.post("/auth/register", json={"email": email, "password": password})
    response = client.post("/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200
    return client.cookies.get("access_token")


def test_workspace_settings_permission_is_required_for_custom_roles(client, db_session):
    owner_token = _register_and_login(client, "settings-rbac-owner@example.com")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    workspace = client.post("/workspaces", json={"name": "Settings RBAC"}, headers=owner_headers).json()
    member_token = _register_and_login(client, "settings-rbac-member@example.com")
    member_headers = {"Authorization": f"Bearer {member_token}"}
    member = db_session.query(User).filter_by(email="settings-rbac-member@example.com").one()
    from app.models.workspace import WorkspaceMember, WorkspaceRole
    db_session.add(WorkspaceMember(workspace_id=workspace["id"], user_id=member.id, role=WorkspaceRole.member))
    db_session.commit()

    denied = client.patch(f"/workspaces/{workspace['id']}/model", json={"model": None}, headers=member_headers)
    assert denied.status_code == 403

    role = client.post(f"/workspaces/{workspace['id']}/rbac/roles", json={"name": "Settings Manager", "permissions": ["workspace.settings"]}, headers=owner_headers)
    assert role.status_code == 201
    member_row = client.get(f"/workspaces/{workspace['id']}/members", headers=owner_headers).json()
    target = next(item for item in member_row if item["email"] == "settings-rbac-member@example.com")
    assigned = client.patch(f"/workspaces/{workspace['id']}/members/{target['id']}/rbac-role", json={"rbac_role_id": role.json()["id"]}, headers=owner_headers)
    assert assigned.status_code == 200

    allowed = client.patch(f"/workspaces/{workspace['id']}/model", json={"model": None}, headers=member_headers)
    assert allowed.status_code == 200


def test_custom_billing_permission_controls_workspace_usage(client, db_session):
    owner_token = _register_and_login(client, "billing-rbac-owner@example.com")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    workspace = client.post("/workspaces", json={"name": "Billing RBAC"}, headers=owner_headers).json()
    member_token = _register_and_login(client, "billing-rbac-member@example.com")
    member_headers = {"Authorization": f"Bearer {member_token}"}
    member = db_session.query(User).filter_by(email="billing-rbac-member@example.com").one()
    from app.models.workspace import WorkspaceMember, WorkspaceRole
    db_session.add(WorkspaceMember(workspace_id=workspace["id"], user_id=member.id, role=WorkspaceRole.member))
    db_session.commit()

    denied = client.get(f"/workspaces/{workspace['id']}/usage", headers=member_headers)
    assert denied.status_code == 403

    role = client.post(f"/workspaces/{workspace['id']}/rbac/roles", json={"name": "Billing Manager", "permissions": ["billing.manage"]}, headers=owner_headers)
    assert role.status_code == 201
    members = client.get(f"/workspaces/{workspace['id']}/members", headers=owner_headers).json()
    target = next(item for item in members if item["email"] == "billing-rbac-member@example.com")
    assigned = client.patch(f"/workspaces/{workspace['id']}/members/{target['id']}/rbac-role", json={"rbac_role_id": role.json()["id"]}, headers=owner_headers)
    assert assigned.status_code == 200

    allowed = client.get(f"/workspaces/{workspace['id']}/usage", headers=member_headers)
    assert allowed.status_code == 200


def test_custom_workspace_settings_permission_controls_rename(client, db_session):
    owner_token = _register_and_login(client, "rename-rbac-owner@example.com")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    workspace = client.post(
        "/workspaces", json={"name": "Rename RBAC"}, headers=owner_headers
    ).json()

    member_token = _register_and_login(client, "rename-rbac-member@example.com")
    member_headers = {"Authorization": f"Bearer {member_token}"}
    member = db_session.query(User).filter_by(
        email="rename-rbac-member@example.com"
    ).one()
    from app.models.workspace import WorkspaceMember, WorkspaceRole

    db_session.add(
        WorkspaceMember(
            workspace_id=workspace["id"],
            user_id=member.id,
            role=WorkspaceRole.member,
        )
    )
    db_session.commit()

    payload = {"name": "Renamed by custom role"}
    denied = client.patch(
        f"/workspaces/{workspace['id']}", json=payload, headers=member_headers
    )
    assert denied.status_code == 403

    role = client.post(
        f"/workspaces/{workspace['id']}/rbac/roles",
        json={"name": "Rename Manager", "permissions": ["workspace.settings"]},
        headers=owner_headers,
    )
    assert role.status_code == 201
    members = client.get(
        f"/workspaces/{workspace['id']}/members", headers=owner_headers
    ).json()
    target = next(
        item for item in members if item["email"] == "rename-rbac-member@example.com"
    )
    assigned = client.patch(
        f"/workspaces/{workspace['id']}/members/{target['id']}/rbac-role",
        json={"rbac_role_id": role.json()["id"]},
        headers=owner_headers,
    )
    assert assigned.status_code == 200

    allowed = client.patch(
        f"/workspaces/{workspace['id']}", json=payload, headers=member_headers
    )
    assert allowed.status_code == 200
    assert allowed.json()["name"] == payload["name"]


def test_custom_billing_permission_controls_usage_csv_export(client, db_session):
    owner_token = _register_and_login(client, "csv-rbac-owner@example.com")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    workspace = client.post(
        "/workspaces", json={"name": "CSV RBAC"}, headers=owner_headers
    ).json()

    member_token = _register_and_login(client, "csv-rbac-member@example.com")
    member_headers = {"Authorization": f"Bearer {member_token}"}
    member = db_session.query(User).filter_by(
        email="csv-rbac-member@example.com"
    ).one()
    from app.models.workspace import WorkspaceMember, WorkspaceRole

    db_session.add(
        WorkspaceMember(
            workspace_id=workspace["id"],
            user_id=member.id,
            role=WorkspaceRole.member,
        )
    )
    db_session.commit()

    denied = client.get(
        f"/workspaces/{workspace['id']}/usage.csv", headers=member_headers
    )
    assert denied.status_code == 403

    role = client.post(
        f"/workspaces/{workspace['id']}/rbac/roles",
        json={"name": "CSV Billing Manager", "permissions": ["billing.manage"]},
        headers=owner_headers,
    )
    assert role.status_code == 201
    members = client.get(
        f"/workspaces/{workspace['id']}/members", headers=owner_headers
    ).json()
    target = next(
        item for item in members if item["email"] == "csv-rbac-member@example.com"
    )
    assigned = client.patch(
        f"/workspaces/{workspace['id']}/members/{target['id']}/rbac-role",
        json={"rbac_role_id": role.json()["id"]},
        headers=owner_headers,
    )
    assert assigned.status_code == 200

    allowed = client.get(
        f"/workspaces/{workspace['id']}/usage.csv", headers=member_headers
    )
    assert allowed.status_code == 200
    assert "text/csv" in allowed.headers.get("content-type", "")



def test_custom_workspace_settings_permission_controls_limits_and_budget(client, db_session):
    owner_token = _register_and_login(client, "limits-rbac-owner@example.com")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    workspace = client.post(
        "/workspaces", json={"name": "Limits and Budget RBAC"}, headers=owner_headers
    ).json()

    member_token = _register_and_login(client, "limits-rbac-member@example.com")
    member_headers = {"Authorization": f"Bearer {member_token}"}
    member = db_session.query(User).filter_by(
        email="limits-rbac-member@example.com"
    ).one()
    from app.models.workspace import WorkspaceMember, WorkspaceRole

    db_session.add(
        WorkspaceMember(
            workspace_id=workspace["id"],
            user_id=member.id,
            role=WorkspaceRole.member,
        )
    )
    db_session.commit()

    updates = [
        ("/limit", {"daily_ai_request_limit": 25}, "daily_ai_request_limit", 25),
        ("/budget", {"monthly_ai_budget_usd": 125.5}, "monthly_ai_budget_usd", 125.5),
    ]
    for endpoint, payload, field, expected in updates:
        denied = client.patch(
            f"/workspaces/{workspace['id']}{endpoint}",
            json=payload,
            headers=member_headers,
        )
        assert denied.status_code == 403

    role = client.post(
        f"/workspaces/{workspace['id']}/rbac/roles",
        json={"name": "Workspace Settings Manager", "permissions": ["workspace.settings"]},
        headers=owner_headers,
    )
    assert role.status_code == 201
    members = client.get(
        f"/workspaces/{workspace['id']}/members", headers=owner_headers
    ).json()
    target = next(
        item for item in members if item["email"] == "limits-rbac-member@example.com"
    )
    assigned = client.patch(
        f"/workspaces/{workspace['id']}/members/{target['id']}/rbac-role",
        json={"rbac_role_id": role.json()["id"]},
        headers=owner_headers,
    )
    assert assigned.status_code == 200

    for endpoint, payload, field, expected in updates:
        allowed = client.patch(
            f"/workspaces/{workspace['id']}{endpoint}",
            json=payload,
            headers=member_headers,
        )
        assert allowed.status_code == 200
        assert allowed.json()[field] == expected


def test_legacy_admin_without_custom_role_keeps_settings_and_billing_access(client, db_session):
    owner_token = _register_and_login(client, "legacy-admin-owner@example.com")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    workspace = client.post(
        "/workspaces", json={"name": "Legacy Admin RBAC"}, headers=owner_headers
    ).json()

    admin_token = _register_and_login(client, "legacy-admin-member@example.com")
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    admin = db_session.query(User).filter_by(
        email="legacy-admin-member@example.com"
    ).one()
    from app.models.workspace import WorkspaceMember, WorkspaceRole

    db_session.add(
        WorkspaceMember(
            workspace_id=workspace["id"],
            user_id=admin.id,
            role=WorkspaceRole.admin,
        )
    )
    db_session.commit()

    settings_allowed = client.patch(
        f"/workspaces/{workspace['id']}/model",
        json={"model": None},
        headers=admin_headers,
    )
    billing_allowed = client.get(
        f"/workspaces/{workspace['id']}/usage",
        headers=admin_headers,
    )

    assert settings_allowed.status_code == 200
    assert billing_allowed.status_code == 200


def test_custom_role_restricts_legacy_admin_settings_and_billing_permissions(client, db_session):
    owner_token = _register_and_login(client, "restricted-admin-owner@example.com")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    workspace = client.post(
        "/workspaces", json={"name": "Restricted Admin RBAC"}, headers=owner_headers
    ).json()

    admin_token = _register_and_login(client, "restricted-admin-member@example.com")
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    admin = db_session.query(User).filter_by(
        email="restricted-admin-member@example.com"
    ).one()
    from app.models.workspace import WorkspaceMember, WorkspaceRole

    db_session.add(
        WorkspaceMember(
            workspace_id=workspace["id"],
            user_id=admin.id,
            role=WorkspaceRole.admin,
        )
    )
    db_session.commit()

    role = client.post(
        f"/workspaces/{workspace['id']}/rbac/roles",
        json={"name": "Restricted Admin", "permissions": ["members.read"]},
        headers=owner_headers,
    )
    assert role.status_code == 201

    members = client.get(
        f"/workspaces/{workspace['id']}/members", headers=owner_headers
    ).json()
    target = next(
        item for item in members if item["email"] == "restricted-admin-member@example.com"
    )
    assigned = client.patch(
        f"/workspaces/{workspace['id']}/members/{target['id']}/rbac-role",
        json={"rbac_role_id": role.json()["id"]},
        headers=owner_headers,
    )
    assert assigned.status_code == 200

    settings_denied = client.patch(
        f"/workspaces/{workspace['id']}/model",
        json={"model": None},
        headers=admin_headers,
    )
    billing_denied = client.get(
        f"/workspaces/{workspace['id']}/usage",
        headers=admin_headers,
    )

    assert settings_denied.status_code == 403
    assert billing_denied.status_code == 403
