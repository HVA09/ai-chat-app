"""اختبارات إنشاء وإدارة روابط مشاركة المحادثات."""
from unittest.mock import AsyncMock

from app.models.conversation_share import ConversationShare
from app.routers import chat as chat_router_module
from app.services.ai_providers.base import AIReply


def _register_and_login(client, email, password="StrongPass123"):
    client.post("/auth/register", json={"email": email, "password": password})
    login_response = client.post("/auth/login", json={"email": email, "password": password})
    assert login_response.status_code == 200
    return client.cookies.get("access_token")


def test_list_and_revoke_conversation_shares(client, monkeypatch):
    monkeypatch.setattr(
        chat_router_module,
        "get_ai_reply",
        AsyncMock(return_value=AIReply(text="رد مشاركة")),
    )
    token = _register_and_login(client, "share-manage@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    conversation_id = client.post(
        "/chat",
        json={"message": "رسالة للمشاركة"},
        headers=headers,
    ).json()["conversation_id"]

    created = client.post(
        f"/conversations/{conversation_id}/share",
        json={"expires_in_days": 7},
        headers=headers,
    )
    assert created.status_code == 200
    share_id = created.json()["id"]

    listed = client.get(
        f"/conversations/{conversation_id}/shares",
        headers=headers,
    )
    assert listed.status_code == 200
    assert len(listed.json()) == 1
    assert listed.json()[0]["id"] == share_id
    assert listed.json()[0]["is_expired"] is False

    revoked = client.delete(
        f"/conversations/{conversation_id}/share/{share_id}",
        headers=headers,
    )
    assert revoked.status_code == 204

    assert client.get(
        f"/conversations/{conversation_id}/shares",
        headers=headers,
    ).json() == []


def test_other_user_cannot_list_or_revoke_shares(client, monkeypatch):
    monkeypatch.setattr(
        chat_router_module,
        "get_ai_reply",
        AsyncMock(return_value=AIReply(text="رد")),
    )
    owner_token = _register_and_login(client, "share-owner@example.com")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}

    conversation_id = client.post(
        "/chat",
        json={"message": "خاصة"},
        headers=owner_headers,
    ).json()["conversation_id"]
    share_id = client.post(
        f"/conversations/{conversation_id}/share",
        json={"expires_in_days": 7},
        headers=owner_headers,
    ).json()["id"]

    other_token = _register_and_login(client, "share-other@example.com")
    other_headers = {"Authorization": f"Bearer {other_token}"}

    assert client.get(
        f"/conversations/{conversation_id}/shares",
        headers=other_headers,
    ).status_code == 404
    assert client.delete(
        f"/conversations/{conversation_id}/share/{share_id}",
        headers=other_headers,
    ).status_code == 404


def test_expired_share_is_marked_expired_in_management_list(client, monkeypatch, db_session):
    monkeypatch.setattr(
        chat_router_module,
        "get_ai_reply",
        AsyncMock(return_value=AIReply(text="رد")),
    )
    token = _register_and_login(client, "share-expired@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    conversation_id = client.post(
        "/chat",
        json={"message": "تنتهي لاحقًا"},
        headers=headers,
    ).json()["conversation_id"]
    share_id = client.post(
        f"/conversations/{conversation_id}/share",
        json={"expires_in_days": 1},
        headers=headers,
    ).json()["id"]

    share = db_session.query(ConversationShare).filter(ConversationShare.id == share_id).first()
    assert share is not None
    from datetime import datetime, timedelta, timezone
    share.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db_session.flush()

    listed = client.get(
        f"/conversations/{conversation_id}/shares",
        headers=headers,
    )
    assert listed.status_code == 200
    assert listed.json()[0]["is_expired"] is True


def test_trashed_conversation_share_is_not_accessible(client, monkeypatch, db_session):
    from datetime import datetime, timezone

    from app.models.conversation import Conversation

    monkeypatch.setattr(
        chat_router_module,
        "get_ai_reply",
        AsyncMock(return_value=AIReply(text="رد")),
    )
    token = _register_and_login(client, "share-trash@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    conversation_id = client.post(
        "/chat",
        json={"message": "محادثة ستُنقل إلى سلة المحذوفات"},
        headers=headers,
    ).json()["conversation_id"]
    created = client.post(
        f"/conversations/{conversation_id}/share",
        json={"expires_in_days": 7},
        headers=headers,
    )
    assert created.status_code == 200
    share_url = created.json()["url"]
    share_token = share_url.rsplit("/", 1)[-1]

    conversation = db_session.query(Conversation).filter(
        Conversation.id == conversation_id
    ).one()
    conversation.deleted_at = datetime.now(timezone.utc)
    db_session.commit()

    assert client.get(f"/shared-conversations/{share_token}").status_code == 404


def test_soft_deleted_conversation_blocks_shares_until_restored(
    client, monkeypatch, db_session
):
    from datetime import datetime, timezone

    from app.models.conversation import Conversation

    monkeypatch.setattr(
        chat_router_module,
        "get_ai_reply",
        AsyncMock(return_value=AIReply(text="رسالة مشتركة")),
    )
    token = _register_and_login(client, "share-lifecycle@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    conversation_id = client.post(
        "/chat", json={"message": "رسالة للمشاركة"}, headers=headers
    ).json()["conversation_id"]

    plain = client.post(
        f"/conversations/{conversation_id}/share",
        json={},
        headers=headers,
    )
    assert plain.status_code == 200
    plain_token = plain.json()["url"].rsplit("/", 1)[-1]

    protected = client.post(
        f"/conversations/{conversation_id}/share",
        json={"password": "StrongPass123"},
        headers=headers,
    )
    assert protected.status_code == 200
    protected_token = protected.json()["url"].rsplit("/", 1)[-1]
    protected_id = protected.json()["id"]

    conversation = db_session.query(Conversation).filter(
        Conversation.id == conversation_id
    ).one()
    conversation.deleted_at = datetime.now(timezone.utc)
    db_session.commit()

    assert client.get(f"/shared-conversations/{plain_token}").status_code == 404
    assert client.get(f"/shared-conversations/{protected_token}").status_code == 404
    assert client.post(
        f"/shared-conversations/{plain_token}/access",
        json={"password": "StrongPass123"},
    ).status_code == 404
    assert client.post(
        f"/shared-conversations/{protected_token}/access",
        json={"password": "StrongPass123"},
    ).status_code == 404
    assert client.get(
        f"/conversations/{conversation_id}/shares", headers=headers
    ).status_code == 404
    assert client.post(
        f"/conversations/{conversation_id}/share", json={}, headers=headers
    ).status_code == 404
    assert client.delete(
        f"/conversations/{conversation_id}/share/{protected_id}",
        headers=headers,
    ).status_code == 404

    # Restore keeps the previously issued links valid; explicit revocation is
    # the terminal state for a share.
    conversation.deleted_at = None
    db_session.commit()
    assert client.get(f"/shared-conversations/{plain_token}").status_code == 200
    assert client.post(
        f"/shared-conversations/{protected_token}/access",
        json={"password": "StrongPass123"},
    ).status_code == 200

    assert client.delete(
        f"/conversations/{conversation_id}/share/{protected_id}",
        headers=headers,
    ).status_code == 204
    assert client.get(f"/shared-conversations/{protected_token}").status_code == 404
    assert client.post(
        f"/shared-conversations/{protected_token}/access",
        json={"password": "StrongPass123"},
    ).status_code == 404


def test_public_share_exposes_only_the_declared_source_contract(
    client, monkeypatch, db_session
):
    from app.models.conversation import Conversation
    from app.models.conversation import Message, MessageRole

    monkeypatch.setattr(
        chat_router_module,
        "get_ai_reply",
        AsyncMock(return_value=AIReply(text="رسالة")),
    )
    token = _register_and_login(client, "share-source-contract@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    conversation_id = client.post(
        "/chat", json={"message": "رسالة"}, headers=headers
    ).json()["conversation_id"]

    conversation = db_session.query(Conversation).filter(
        Conversation.id == conversation_id
    ).one()
    db_session.add(
        Message(
            conversation_id=conversation_id,
            role=MessageRole.assistant,
            content="إجابة بمصادر",
            sources=[
                {
                    "id": "source-1",
                    "filename": "notes.txt",
                    "title": "Title",
                    "snippet": "excerpt from a private file",
                    "url": "https://example.test/doc",
                    "chunk": 3,
                    "file_id": 4242,
                    "internal": "must-not-leak",
                }
            ],
        )
    )
    db_session.commit()

    for password in (None, "StrongPass123"):
        created = client.post(
            f"/conversations/{conversation_id}/share",
            json={"password": password} if password else {},
            headers=headers,
        )
        assert created.status_code == 200
        share_token = created.json()["url"].rsplit("/", 1)[-1]
        if password:
            response = client.post(
                f"/shared-conversations/{share_token}/access",
                json={"password": password},
            )
        else:
            response = client.get(f"/shared-conversations/{share_token}")
        assert response.status_code == 200
        messages = [m for m in response.json()["messages"] if m["content"] == "إجابة بمصادر"]
        assert len(messages) == 1
        assert messages[0]["sources"] == [
            {
                "id": "source-1",
                "filename": "notes.txt",
                "title": "Title",
                "snippet": "excerpt from a private file",
                "url": "https://example.test/doc",
                "chunk": 3,
            }
        ]
        assert "file_id" not in messages[0]["sources"][0]
        assert "internal" not in messages[0]["sources"][0]
