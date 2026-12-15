"""اختبارات عزل ذاكرة المشاريع بين المستخدمين."""
def _register_and_login(client, email, password="StrongPass123"):
    client.post("/auth/register", json={"email": email, "password": password})
    response = client.post("/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200
    return client.cookies.get("access_token")


def _create_workspace(client, headers, name):
    response = client.post("/workspaces", json={"name": name}, headers=headers)
    assert response.status_code == 201
    return response.json()


def _create_project(client, headers, workspace_id, name="Private"):
    response = client.post(
        "/projects",
        json={"workspace_id": workspace_id, "name": name},
        headers=headers,
    )
    assert response.status_code == 201
    return response.json()


def test_other_user_cannot_read_or_manage_project_memory(client):
    token_a = _register_and_login(client, "project-memory-owner@example.com")
    headers_a = {"Authorization": f"Bearer {token_a}"}
    workspace = _create_workspace(client, headers_a, "Private")
    project = _create_project(client, headers_a, workspace["id"])

    created = client.post(
        f"/projects/{project['id']}/memories",
        json={"content": "Secret project memory"},
        headers=headers_a,
    )
    assert created.status_code == 201
    memory_id = created.json()["id"]

    token_b = _register_and_login(client, "project-memory-other@example.com")
    headers_b = {"Authorization": f"Bearer {token_b}"}

    assert client.get(
        f"/projects/{project['id']}/memories",
        headers=headers_b,
    ).status_code == 404

    assert client.post(
        f"/projects/{project['id']}/memories",
        json={"content": "Hijack"},
        headers=headers_b,
    ).status_code == 404

    assert client.patch(
        f"/projects/{project['id']}/memories/{memory_id}",
        json={"content": "Hijack"},
        headers=headers_b,
    ).status_code == 404

    assert client.delete(
        f"/projects/{project['id']}/memories/{memory_id}",
        headers=headers_b,
    ).status_code == 404


def test_project_memory_is_shared_with_project_member_but_not_external_user(client, monkeypatch):
    owner_token = _register_and_login(client, "project-memory-shared-owner@example.com")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    workspace = _create_workspace(client, owner_headers, "Shared")
    project = _create_project(client, owner_headers, workspace["id"])

    created = client.post(
        f"/projects/{project['id']}/memories",
        json={"content": "Shared workspace fact"},
        headers=owner_headers,
    )
    assert created.status_code == 201

    member_token = _register_and_login(client, "project-memory-member@example.com")
    member_headers = {"Authorization": f"Bearer {member_token}"}
    captured = {}

    monkeypatch.setattr(
        "app.routers.workspace_members.send_workspace_invitation_email",
        lambda **kwargs: captured.update(kwargs),
    )

    invite = client.post(
        f"/workspaces/{workspace['id']}/invitations",
        json={"email": "project-memory-member@example.com", "role": "member"},
        headers=owner_headers,
    )
    assert invite.status_code == 201

    token = captured["token"]

    accepted = client.post(
        "/workspace-invitations/accept",
        json={"token": token},
        headers=member_headers,
    )
    assert accepted.status_code == 200

    workspace_members = client.get(
        f"/workspaces/{workspace['id']}/members",
        headers=owner_headers,
    )
    assert workspace_members.status_code == 200
    member_row = next(
        item for item in workspace_members.json()
        if item["email"] == "project-memory-member@example.com"
    )
    shared = client.post(
        f"/projects/{project['id']}/members",
        json={"user_id": member_row["user_id"], "role": "viewer"},
        headers=owner_headers,
    )
    assert shared.status_code == 201

    listed = client.get(
        f"/projects/{project['id']}/memories",
        headers=member_headers,
    )
    assert listed.status_code == 200
    assert [item["content"] for item in listed.json()] == ["Shared workspace fact"]

    external_token = _register_and_login(client, "project-memory-external@example.com")
    external_headers = {"Authorization": f"Bearer {external_token}"}
    assert client.get(
        f"/projects/{project['id']}/memories",
        headers=external_headers,
    ).status_code == 404


def test_project_viewer_can_read_but_cannot_write_project_memory(client, monkeypatch):
    owner_token = _register_and_login(client, "project-memory-viewer-owner@example.com")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    workspace = _create_workspace(client, owner_headers, "Viewer write denial")
    project = _create_project(client, owner_headers, workspace["id"])

    original = client.post(
        f"/projects/{project['id']}/memories",
        json={"content": "Owner-managed memory"},
        headers=owner_headers,
    )
    assert original.status_code == 201
    memory_id = original.json()["id"]

    captured = {}

    def add_project_member(email, role):
        member_token = _register_and_login(client, email)
        member_headers = {"Authorization": f"Bearer {member_token}"}
        monkeypatch.setattr(
            "app.routers.workspace_members.send_workspace_invitation_email",
            lambda **kwargs: captured.update(kwargs),
        )
        invitation = client.post(
            f"/workspaces/{workspace['id']}/invitations",
            json={"email": email, "role": "member"},
            headers=owner_headers,
        )
        assert invitation.status_code == 201
        accepted = client.post(
            "/workspace-invitations/accept",
            json={"token": captured["token"]},
            headers=member_headers,
        )
        assert accepted.status_code == 200

        members = client.get(
            f"/workspaces/{workspace['id']}/members",
            headers=owner_headers,
        )
        assert members.status_code == 200
        member = next(item for item in members.json() if item["email"] == email)
        assigned = client.post(
            f"/projects/{project['id']}/members",
            json={"user_id": member["user_id"], "role": role},
            headers=owner_headers,
        )
        assert assigned.status_code == 201
        return member_headers

    viewer_headers = add_project_member("project-memory-viewer@example.com", "viewer")
    editor_headers = add_project_member("project-memory-editor@example.com", "editor")

    # A Viewer may read the shared memory.
    viewer_read = client.get(
        f"/projects/{project['id']}/memories",
        headers=viewer_headers,
    )
    assert viewer_read.status_code == 200
    assert viewer_read.json()[0]["content"] == "Owner-managed memory"

    # A Viewer must be denied every write operation against an existing memory
    # and must not be able to create an additional memory.
    assert client.post(
        f"/projects/{project['id']}/memories",
        json={"content": "Viewer injection"},
        headers=viewer_headers,
    ).status_code == 403
    assert client.patch(
        f"/projects/{project['id']}/memories/{memory_id}",
        json={"content": "Viewer overwrite"},
        headers=viewer_headers,
    ).status_code == 403
    assert client.delete(
        f"/projects/{project['id']}/memories/{memory_id}",
        headers=viewer_headers,
    ).status_code == 403

    unchanged = client.get(
        f"/projects/{project['id']}/memories",
        headers=owner_headers,
    )
    assert unchanged.status_code == 200
    assert len(unchanged.json()) == 1
    assert unchanged.json()[0]["id"] == memory_id
    assert unchanged.json()[0]["content"] == "Owner-managed memory"

    # Positive control: an Editor can update, create, and delete memories.
    editor_update = client.patch(
        f"/projects/{project['id']}/memories/{memory_id}",
        json={"content": "Editor-updated memory"},
        headers=editor_headers,
    )
    assert editor_update.status_code == 200
    assert editor_update.json()["content"] == "Editor-updated memory"

    editor_create = client.post(
        f"/projects/{project['id']}/memories",
        json={"content": "Editor-created memory"},
        headers=editor_headers,
    )
    assert editor_create.status_code == 201
    editor_memory_id = editor_create.json()["id"]

    assert client.delete(
        f"/projects/{project['id']}/memories/{editor_memory_id}",
        headers=editor_headers,
    ).status_code == 204

    # Positive control: the project owner retains update/delete authority.
    owner_update = client.patch(
        f"/projects/{project['id']}/memories/{memory_id}",
        json={"content": "Owner-final memory"},
        headers=owner_headers,
    )
    assert owner_update.status_code == 200
    assert client.delete(
        f"/projects/{project['id']}/memories/{memory_id}",
        headers=owner_headers,
    ).status_code == 204
