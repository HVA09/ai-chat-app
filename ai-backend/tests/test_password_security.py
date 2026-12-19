import pytest

from app.auth.security import hash_password, verify_password
from app.schemas.auth import LoginRequest, PasswordResetConfirm
from app.schemas.shares import ConversationShareCreate, SharedConversationAccessRequest
from app.schemas.user import ChangePasswordRequest, UserCreate
from app.validators import validate_bcrypt_password_length


def test_bcrypt_password_at_72_utf8_bytes_is_accepted():
    password = "Aa1" + "é" * 34 + "a"  # 72 UTF-8 bytes
    assert len(password.encode("utf-8")) == 72
    validate_bcrypt_password_length(password)
    hashed = hash_password(password)
    assert verify_password(password, hashed) is True


def test_bcrypt_password_over_72_utf8_bytes_is_rejected_for_hashing():
    password = "Aa1" + "é" * 35  # 73 UTF-8 bytes
    assert len(password.encode("utf-8")) == 73
    with pytest.raises(ValueError, match="72"):
        hash_password(password)


def test_bcrypt_password_over_72_utf8_bytes_fails_verification_without_exception():
    valid_password = "StrongPass123"
    hashed = hash_password(valid_password)
    assert verify_password("Aa1" + "é" * 35, hashed) is False


def test_share_password_schemas_enforce_bcrypt_utf8_byte_limit():
    password = "Aa1" + "é" * 35
    with pytest.raises(ValueError, match="72"):
        ConversationShareCreate(password=password)
    with pytest.raises(ValueError, match="72"):
        SharedConversationAccessRequest(password=password)


def test_all_password_write_schemas_enforce_72_utf8_byte_limit():
    password = "Aa1" + "é" * 35
    with pytest.raises(ValueError, match="72"):
        UserCreate(email="schema@example.com", password=password)
    with pytest.raises(ValueError, match="72"):
        ChangePasswordRequest(current_password="StrongPass123", new_password=password)
    with pytest.raises(ValueError, match="72"):
        PasswordResetConfirm(token="reset-token", new_password=password)
    with pytest.raises(ValueError, match="72"):
        LoginRequest(email="schema@example.com", password=password)
