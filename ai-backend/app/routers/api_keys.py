"""إدارة مفاتيح API الشخصية + نقطة chat بسيطة للمطورين."""
from datetime import datetime, timedelta, timezone
import hashlib
import math
import hmac
import secrets

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.cache import check_daily_rate_limit
from app.config import settings
from app.database import commit_and_release_connection, get_db
from app.dependencies import (
    enforce_daily_ai_limit,
    enforce_workspace_daily_ai_limit,
    get_current_user,
)
from app.models.api_key import APIKey
from app.models.conversation import Message
from app.models.usage_log import UsageLog
from app.models.user import User
from app.routers.chat import _augment_message, _build_history, _get_or_create_conversation
from app.schemas.api_keys import (
    APIChatRequest,
    APIChatResponse,
    APIKeyCreate,
    APIKeyCreatedOut,
    APIKeyOut,
    APIKeyUsageOut,
)
from app.services.ai_service import get_ai_reply
from app.services.webhook_service import enqueue_webhook_deliveries, queue_webhook_event
from app.services.api_versioning import (
    DEVELOPER_API_PREFIX,
    DEVELOPER_API_VERSION,
    DEVELOPER_API_VERSION_HEADER,
    developer_api_version_metadata,
)

router = APIRouter(tags=["Developer API"])


def _hash_api_key(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _new_api_key() -> tuple[str, str, str]:
    secret = f"ak_live_{secrets.token_urlsafe(32)}"
    prefix = secret[:16]
    return secret, prefix, _hash_api_key(secret)


def _get_owned_api_key(key_id: int, current_user: User, db: Session) -> APIKey:
    key = (
        db.query(APIKey)
        .filter(APIKey.id == key_id, APIKey.user_id == current_user.id)
        .first()
    )
    if key is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="مفتاح API غير موجود",
        )
    return key


@router.get("/api-keys", response_model=list[APIKeyOut])
def list_api_keys(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return (
        db.query(APIKey)
        .filter(APIKey.user_id == current_user.id)
        .order_by(APIKey.created_at.desc(), APIKey.id.desc())
        .all()
    )


@router.post("/api-keys", response_model=APIKeyCreatedOut, status_code=status.HTTP_201_CREATED)
def create_api_key(
    payload: APIKeyCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    secret, prefix, key_hash = _new_api_key()
    api_key = APIKey(
        user_id=current_user.id,
        name=payload.name,
        key_prefix=prefix,
        key_hash=key_hash,
        daily_request_limit=payload.daily_request_limit,
        expires_at=payload.expires_at,
    )
    db.add(api_key)
    db.commit()
    db.refresh(api_key)

    try:
        delivery_ids = queue_webhook_event(
            db,
            current_user.id,
            "api_key.created",
            {
                "api_key_id": api_key.id,
                "name": api_key.name,
                "key_prefix": api_key.key_prefix,
                "expires_at": api_key.expires_at.isoformat() if api_key.expires_at else None,
            },
        )
        db.commit()
        enqueue_webhook_deliveries(delivery_ids)
    except Exception:
        db.rollback()

    return APIKeyCreatedOut(
        id=api_key.id,
        name=api_key.name,
        key_prefix=api_key.key_prefix,
        created_at=api_key.created_at,
        last_used_at=api_key.last_used_at,
        revoked_at=api_key.revoked_at,
        daily_request_limit=api_key.daily_request_limit,
        expires_at=api_key.expires_at,
        secret=secret,
    )


@router.delete("/api-keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_api_key(
    key_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    api_key = _get_owned_api_key(key_id, current_user, db)
    if api_key.revoked_at is None:
        api_key.revoked_at = datetime.now(timezone.utc)
        db.commit()
        try:
            delivery_ids = queue_webhook_event(
                db,
                current_user.id,
                "api_key.revoked",
                {
                    "api_key_id": api_key.id,
                    "name": api_key.name,
                    "key_prefix": api_key.key_prefix,
                },
            )
            db.commit()
            enqueue_webhook_deliveries(delivery_ids)
        except Exception:
            db.rollback()


def _get_api_key_auth(
    x_api_key: str | None,
    db: Session,
) -> tuple[User, APIKey]:
    if not x_api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="X-API-Key مطلوب",
        )

    key_hash = _hash_api_key(x_api_key)
    api_key = (
        db.query(APIKey)
        .filter(APIKey.key_hash == key_hash, APIKey.revoked_at.is_(None))
        .first()
    )
    if api_key is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="مفتاح API غير صالح أو مُلغى",
        )

    if api_key.expires_at is not None and api_key.expires_at < datetime.now(timezone.utc).date():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="انتهت صلاحية مفتاح API",
        )

    user = db.get(User, api_key.user_id)
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="الحساب غير صالح",
        )

    now = datetime.now(timezone.utc)
    if api_key.last_used_at is None or now - api_key.last_used_at >= timedelta(minutes=5):
        api_key.last_used_at = now
        db.commit()

    return user, api_key


@router.get("/api-keys/{key_id}/usage", response_model=APIKeyUsageOut)
def get_api_key_usage(
    key_id: int,
    window_hours: int = 24,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if window_hours < 1 or window_hours > 720:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="window_hours يجب أن يكون بين 1 و720",
        )

    api_key = _get_owned_api_key(key_id, current_user, db)
    since = datetime.now(timezone.utc) - timedelta(hours=window_hours)
    used_requests, input_tokens, output_tokens = (
        db.query(
            func.count(UsageLog.id),
            func.coalesce(func.sum(UsageLog.input_tokens), 0),
            func.coalesce(func.sum(UsageLog.output_tokens), 0),
        )
        .filter(
            UsageLog.api_key_id == api_key.id,
            UsageLog.created_at >= since,
        )
        .one()
    )

    input_tokens = int(input_tokens or 0)
    output_tokens = int(output_tokens or 0)
    return APIKeyUsageOut(
        key_id=api_key.id,
        window_hours=window_hours,
        used_requests=int(used_requests or 0),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
    )


def _api_key_rate_limit_state(api_key: APIKey, db: Session) -> tuple[int, int, int] | None:
    """Return limit, remaining before this request, and rolling-window reset timestamp."""
    if api_key.daily_request_limit is None:
        return None

    now = datetime.now(timezone.utc)
    since = now - timedelta(days=1)
    used, oldest_at = (
        db.query(
            func.count(UsageLog.id),
            func.min(UsageLog.created_at),
        )
        .filter(
            UsageLog.api_key_id == api_key.id,
            UsageLog.created_at >= since,
        )
        .one()
    )
    used = int(used or 0)
    remaining = max(api_key.daily_request_limit - used, 0)

    if oldest_at is None:
        reset_at = int((now + timedelta(days=1)).timestamp())
    else:
        if oldest_at.tzinfo is None:
            oldest_at = oldest_at.replace(tzinfo=timezone.utc)
        reset_at = int((oldest_at + timedelta(days=1)).timestamp())

    return api_key.daily_request_limit, remaining, reset_at


def _enforce_api_key_daily_limit(api_key: APIKey, db: Session) -> tuple[int, int, int] | None:
    state = _api_key_rate_limit_state(api_key, db)
    if state is None:
        return None

    limit, _db_remaining, _db_reset_at = state
    since = datetime.now(timezone.utc) - timedelta(days=1)
    used = int(
        db.query(func.count(UsageLog.id))
        .filter(
            UsageLog.api_key_id == api_key.id,
            UsageLog.created_at >= since,
        )
        .scalar()
        or 0
    )

    redis_result = check_daily_rate_limit(
        f"api_key:{api_key.id}",
        limit,
        used,
    )
    if redis_result is None:
        if settings.ENVIRONMENT == "production":
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="خدمة تحديد المعدل غير متاحة مؤقتًا",
                headers={"Retry-After": "30"},
            )

        # Development/test fallback keeps the existing database-based behavior.
        if used >= limit:
            now = datetime.now(timezone.utc)
            oldest = (
                db.query(func.min(UsageLog.created_at))
                .filter(
                    UsageLog.api_key_id == api_key.id,
                    UsageLog.created_at >= since,
                )
                .scalar()
            )
            reset_at = int((oldest + timedelta(days=1)).timestamp()) if oldest else int((now + timedelta(days=1)).timestamp())
            retry_after = max(1, math.ceil(reset_at - now.timestamp()))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"وصل مفتاح API إلى حده اليومي ({limit} طلب).",
                headers={
                    "Retry-After": str(retry_after),
                    "X-RateLimit-Limit": str(limit),
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(reset_at),
                },
            )
        remaining_before = max(limit - used, 0)
        reset_at = int((datetime.now(timezone.utc) + timedelta(days=1)).timestamp())
        return limit, remaining_before, reset_at

    allowed, current_count, reset_at = redis_result
    remaining_before = max(limit - (current_count - 1), 0)
    if not allowed:
        retry_after = max(1, math.ceil(reset_at - datetime.now(timezone.utc).timestamp()))
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"وصل مفتاح API إلى حده اليومي ({limit} طلب).",
            headers={
                "Retry-After": str(retry_after),
                "X-RateLimit-Limit": str(limit),
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(reset_at),
            },
        )

    return limit, remaining_before, reset_at


@router.get(DEVELOPER_API_PREFIX)
def developer_api_metadata():
    return developer_api_version_metadata()


@router.post(f"{DEVELOPER_API_PREFIX}/chat", response_model=APIChatResponse)
async def developer_chat(
    payload: APIChatRequest,
    response: Response,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    db: Session = Depends(get_db),
):
    current_user, api_key = _get_api_key_auth(x_api_key, db)
    response.headers[DEVELOPER_API_VERSION_HEADER] = DEVELOPER_API_VERSION
    rate_limit_state = _enforce_api_key_daily_limit(api_key, db)
    enforce_daily_ai_limit(current_user=current_user, db=db)

    chat_payload = type(
        "APIChatPayload",
        (),
        {
            "workspace_id": payload.workspace_id,
            "project_id": getattr(payload, "project_id", None),
            "assistant_id": payload.assistant_id,
            "model": payload.model,
            "conversation_id": payload.conversation_id,
            "message": payload.message,
        },
    )()
    conversation = _get_or_create_conversation(chat_payload, current_user, db)
    enforce_workspace_daily_ai_limit(conversation.workspace_id, current_user, db)

    history = _build_history(conversation, db)
    ai_message, _sources = await _augment_message(payload.message, conversation, db)
    commit_and_release_connection(db)
    reply = await get_ai_reply(ai_message, history, conversation.ai_model, distinct_id=str(current_user.id), session_id=str(conversation.id))

    db.add(
        Message(
            conversation_id=conversation.id,
            role="user",
            content=payload.message,
        )
    )
    db.add(
        Message(
            conversation_id=conversation.id,
            role="assistant",
            content=reply.text,
        )
    )
    db.add(
        UsageLog(
            user_id=current_user.id,
            workspace_id=conversation.workspace_id,
            endpoint="/v1/chat",
            model=conversation.ai_model,
            api_key_id=api_key.id,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            provider=reply.provider,
            latency_ms=reply.latency_ms,
        )
    )
    db.commit()

    if rate_limit_state is not None:
        limit, remaining_before, reset_at = rate_limit_state
        response.headers["X-RateLimit-Limit"] = str(limit)
        response.headers["X-RateLimit-Remaining"] = str(max(remaining_before - 1, 0))
        response.headers["X-RateLimit-Reset"] = str(reset_at)

    return APIChatResponse(
        conversation_id=conversation.id,
        reply=reply.text,
        model=conversation.ai_model,
    )
