from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from app.validators import validate_bcrypt_password_length


class ConversationShareCreate(BaseModel):
    # None = no expiry; otherwise 1–30 days.
    expires_in_days: int | None = Field(default=7, ge=1, le=30)
    password: str | None = Field(default=None, min_length=8, max_length=128)

    @field_validator("password")
    @classmethod
    def password_byte_length(cls, v: str | None) -> str | None:
        return validate_bcrypt_password_length(v) if v is not None else None


class SharedConversationAccessRequest(BaseModel):
    password: str = Field(min_length=8, max_length=128)

    @field_validator("password")
    @classmethod
    def password_byte_length(cls, v: str) -> str:
        return validate_bcrypt_password_length(v)


class ConversationShareOut(BaseModel):
    id: int
    url: str
    created_at: datetime
    expires_at: datetime | None
    access_count: int = 0
    last_accessed_at: datetime | None = None


class ConversationShareManageOut(BaseModel):
    id: int
    created_at: datetime
    expires_at: datetime | None
    is_expired: bool
    password_protected: bool
    access_count: int
    last_accessed_at: datetime | None


class SharedMessageOut(BaseModel):
    role: str
    content: str
    created_at: datetime
    sources: list[dict] | None = None


class SharedConversationOut(BaseModel):
    title: str
    created_at: datetime
    expires_at: datetime | None
    messages: list[SharedMessageOut]
    truncated: bool = False
