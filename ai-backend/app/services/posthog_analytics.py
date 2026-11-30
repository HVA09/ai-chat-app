"""Privacy-conscious PostHog capture helpers.

Only operational metadata is sent. Prompts, model outputs, file contents,
emails, and authentication credentials are deliberately excluded.
"""
import asyncio
import logging
import uuid
from typing import Any

import httpx

from app.config import settings
from app.database import SessionLocal
from app.models.user import User

logger = logging.getLogger(__name__)
_pending_tasks: set[asyncio.Task] = set()
_MAX_PENDING_EVENTS = 64


def _has_current_analytics_consent(distinct_id: str) -> bool:
    """Fail closed unless the account currently has explicit analytics consent."""
    try:
        user_id = int(distinct_id)
    except (TypeError, ValueError):
        return False
    db = SessionLocal()
    try:
        consent = db.query(User.analytics_consent).filter(User.id == user_id).scalar()
        return bool(consent)
    except Exception as exc:
        logger.warning("PostHog capture skipped: consent check failed error_type=%s", type(exc).__name__)
        return False
    finally:
        db.close()


async def _send_event(event: str, properties: dict[str, Any]) -> None:
    token = settings.POSTHOG_PROJECT_TOKEN.strip()
    if not token:
        return
    host = settings.POSTHOG_HOST.strip().rstrip("/")
    if not host:
        if settings.ENVIRONMENT != "production":
            logger.warning("POSTHOG_HOST variable required by PostHog is missing or un-configured; events are being skipped")
        return
    distinct_id = properties.get("distinct_id")
    if not distinct_id or not await asyncio.to_thread(_has_current_analytics_consent, str(distinct_id)):
        return
    payload = {"api_key": token, "event": event, "properties": properties}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(2.0, connect=1.0)) as client:
            response = await client.post(f"{host}/i/v0/e/", json=payload)
            response.raise_for_status()
    except Exception as exc:
        if settings.ENVIRONMENT != "production":
            logger.warning("PostHog capture failed event=%s error_type=%s", event, type(exc).__name__)


def _schedule_event(event: str, properties: dict[str, Any]) -> None:
    if not settings.POSTHOG_PROJECT_TOKEN.strip():
        return
    if not settings.POSTHOG_HOST.strip():
        if settings.ENVIRONMENT != "production":
            logger.warning("POSTHOG_HOST variable required by PostHog is missing or un-configured; events are being skipped")
        return
    if len(_pending_tasks) >= _MAX_PENDING_EVENTS:
        if settings.ENVIRONMENT != "production":
            logger.warning("PostHog capture dropped: pending event limit reached")
        return
    try:
        task = asyncio.create_task(_send_event(event, properties))
    except RuntimeError:
        if settings.ENVIRONMENT != "production":
            logger.warning("PostHog capture skipped: no active event loop")
        return
    _pending_tasks.add(task)
    task.add_done_callback(_pending_tasks.discard)


def capture_ai_generation(
    distinct_id: str | None,
    session_id: str | None,
    model: str,
    provider: str | None,
    latency_ms: int | None,
    input_tokens: int | None,
    output_tokens: int | None,
    *,
    is_stream: bool = False,
    output_chars: int | None = None,
) -> None:
    """Queue one AI generation and one product event without blocking the response."""
    if not distinct_id or not settings.POSTHOG_PROJECT_TOKEN.strip():
        return

    trace_id = str(uuid.uuid4())
    properties: dict[str, Any] = {
        "distinct_id": str(distinct_id),
        "$ai_trace_id": trace_id,
        "$ai_model": model,
        "$ai_provider": provider or settings.AI_PROVIDER.strip().lower(),
        "$ai_stream": is_stream,
    }
    if session_id:
        properties["$ai_session_id"] = str(session_id)
    if latency_ms is not None:
        properties["$ai_latency"] = max(0, latency_ms) / 1000
    if input_tokens is not None:
        properties["$ai_input_tokens"] = max(0, input_tokens)
    if output_tokens is not None:
        properties["$ai_output_tokens"] = max(0, output_tokens)
    _schedule_event("$ai_generation", properties)

    product_properties: dict[str, Any] = {
        "distinct_id": str(distinct_id),
        "model": model,
        "provider": properties["$ai_provider"],
        "stream": is_stream,
        "latency_ms": max(0, latency_ms or 0),
        "input_tokens_available": input_tokens is not None,
        "output_tokens_available": output_tokens is not None,
    }
    if output_chars is not None:
        product_properties["response_length_chars"] = max(0, output_chars)
    _schedule_event("ai_generation_completed", product_properties)


async def flush_pending_events(timeout_seconds: float = 2.0) -> None:
    """Give queued capture requests a short graceful-shutdown window."""
    pending = tuple(_pending_tasks)
    if not pending:
        return
    done, waiting = await asyncio.wait(pending, timeout=max(0.1, timeout_seconds))
    for task in waiting:
        task.cancel()
    if waiting and settings.ENVIRONMENT != "production":
        logger.warning("PostHog shutdown flush timed out pending_events=%s", len(waiting))


def capture_ai_generation_error(
    distinct_id: str | None,
    session_id: str | None,
    model: str,
    provider: str | None,
    latency_ms: int | None,
    error_type: str,
    *,
    is_stream: bool = False,
) -> None:
    """Queue a failure generation without sending exception messages or user content."""
    if not distinct_id or not settings.POSTHOG_PROJECT_TOKEN.strip():
        return
    trace_id = str(uuid.uuid4())
    properties: dict[str, Any] = {
        "distinct_id": str(distinct_id),
        "$ai_trace_id": trace_id,
        "$ai_model": model,
        "$ai_provider": provider or settings.AI_PROVIDER.strip().lower(),
        "$ai_stream": is_stream,
        "$ai_is_error": True,
        "$ai_error": error_type,
    }
    if session_id:
        properties["$ai_session_id"] = str(session_id)
    if latency_ms is not None:
        properties["$ai_latency"] = max(0, latency_ms) / 1000
    _schedule_event("$ai_generation", properties)
    _schedule_event(
        "ai_generation_failed",
        {
            "distinct_id": str(distinct_id),
            "model": model,
            "provider": properties["$ai_provider"],
            "stream": is_stream,
            "latency_ms": max(0, latency_ms or 0),
            "error_type": error_type,
        },
    )
