"""
مهام خلفية (Celery) — البريد الإلكتروني + تنفيذ مهام AI المجدولة.
"""
import asyncio
import os
import shutil
import ssl
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.database import SessionLocal, commit_and_release_connection
from app.logging_config import get_logger
from app.models.agent_job import AgentJob
from app.models.agent_workflow_step import AgentWorkflowStep
from app.models.conversation import Conversation, Message, MessageRole
from app.models.scheduled_task import (
    ScheduledTask,
    ScheduledTaskExecutionMode,
    ScheduledTaskType,
)
from app.models.scheduled_task_run import ScheduledTaskRun, ScheduledTaskRunStatus
from app.models.storage_cleanup_outbox import StorageCleanupOutbox
from app.models.file_attachment import FileAttachment
from app.models.usage_log import UsageLog
from app.models.webhook_delivery import WebhookDelivery
from app.models.user import User, UserRole
from app.models.workspace import Workspace, WorkspaceMember
from app.services.workspace_rbac import has_workspace_permission
from app.notifications import notify
from app.services.agent_runtime import AgentRuntime, get_agent_configuration_version, get_agent_tool_policy_snapshot
from app.services.ai_providers.factory import get_provider
from app.services.ai_service import get_ai_reply
from app.services.posthog_analytics import flush_pending_events
from app.services.email_service import send_email
from app.dependencies import enforce_ai_cost_budget, get_daily_ai_limit

logger = get_logger("tasks")


class AgentJobCancelled(Exception):
    """Raised when a persistent Agent job is cancelled cooperatively."""


class AgentJobPaused(Exception):
    """Raised when a persistent Agent job is paused cooperatively."""


class AgentJobAccessRevoked(Exception):
    """Raised when the job owner loses workspace access during execution."""


def _assert_agent_job_membership(db, job_id: int) -> None:
    job = db.get(AgentJob, job_id)
    if job is None:
        raise AgentJobAccessRevoked("مهمة الوكيل لم تعد متاحة.")
    user = db.get(User, job.user_id)
    membership = (
        db.query(WorkspaceMember)
        .filter(
            WorkspaceMember.workspace_id == job.workspace_id,
            WorkspaceMember.user_id == job.user_id,
        )
        .first()
    )
    if user is None or not user.is_active or membership is None:
        raise AgentJobAccessRevoked("فُقدت صلاحية الوصول إلى مساحة العمل أثناء التنفيذ.")


async def _agent_job_event_sink(db, job_id: int, event: dict) -> None:
    if event.get("type") not in {
        "runtime_round_start",
        "runtime_start",
        "provider_request_start",
        "provider_response_received",
        "tool_execution_start",
        "tool_execution_complete",
        "runtime_complete",
        "start",
        "result",
    }:
        return

    _assert_agent_job_membership(db, job_id)
    job = db.get(AgentJob, job_id)
    if job is None:
        raise AgentJobAccessRevoked("مهمة الوكيل لم تعد متاحة.")
    if job.pause_requested or job.status == "paused":
        raise AgentJobPaused("تم إيقاف مهمة الوكيل مؤقتًا.")
    if job.cancel_requested or job.status == "cancelled":
        raise AgentJobCancelled("تم إلغاء مهمة الوكيل.")


def _save_agent_job_checkpoint(
    db,
    job: AgentJob,
    *,
    phase: str,
    attempt: int,
    step_sequence: int | None = None,
    status: str | None = None,
    detail: str | None = None,
) -> None:
    now = datetime.now(timezone.utc)
    job.workflow_phase = phase
    job.checkpoint_at = now
    job.checkpoint = {
        "phase": phase,
        "attempt": attempt,
        "retry_count": job.retry_count,
        "step_sequence": step_sequence,
        "status": status,
        "detail": detail,
        "updated_at": now.isoformat(),
    }


def _verify_agent_result(result) -> bool:
    return result.status == "completed" and bool((result.text or "").strip())


def _is_retryable_agent_result(result) -> bool:
    return result.status == "failed" or (
        result.status == "completed" and not bool((result.text or "").strip())
    )


def _sync_scheduled_agent_run(
    db,
    job: AgentJob,
    *,
    succeeded: bool,
    conversation_id: int | None = None,
    error: str | None = None,
) -> None:
    run = (
        db.query(ScheduledTaskRun)
        .filter(ScheduledTaskRun.agent_job_id == job.id)
        .first()
    )
    if run is None:
        return
    run.status = (
        ScheduledTaskRunStatus.succeeded
        if succeeded
        else ScheduledTaskRunStatus.failed
    )
    run.finished_at = datetime.now(timezone.utc)
    if conversation_id is not None:
        run.conversation_id = conversation_id
    run.error = error


def _ensure_agent_workflow_steps(db, job: AgentJob) -> list[AgentWorkflowStep]:
    steps = (
        db.query(AgentWorkflowStep)
        .filter(AgentWorkflowStep.agent_job_id == job.id)
        .order_by(AgentWorkflowStep.sequence.asc())
        .all()
    )
    if steps:
        return steps
    step = AgentWorkflowStep(
        agent_job_id=job.id,
        sequence=1,
        title="تنفيذ المهمة",
        prompt=job.task,
        status="queued",
    )
    db.add(step)
    db.flush()
    db.commit()
    return [step]


def _execute_agent_workflow(db, job, user, workspace, conversation, provider, event_sink=None) -> dict:
    steps = _ensure_agent_workflow_steps(db, job)
    previous_results: list[dict[str, str]] = []
    total_input_tokens = 0
    total_output_tokens = 0
    sources: list[dict] = []
    final_text = ""
    last_run_id = None

    for step in steps:
        refreshed = db.get(AgentJob, job.id)
        if refreshed is None:
            raise RuntimeError("مهمة الوكيل غير موجودة.")
        if refreshed.pause_requested or refreshed.status == "paused":
            if step.status == "running":
                step.status = "paused"
            _save_agent_job_checkpoint(
                db,
                refreshed,
                phase="paused",
                attempt=step.attempt_count,
                step_sequence=step.sequence,
                status="paused",
                detail="تم إيقاف المهمة مؤقتًا قبل بدء/استكمال الخطوة.",
            )
            db.commit()
            raise AgentJobPaused("تم إيقاف مهمة الوكيل مؤقتًا.")
        if refreshed.cancel_requested:
            if step.status == "running":
                step.status = "cancelled"
            db.commit()
            raise AgentJobCancelled("تم إلغاء مهمة الوكيل.")
        if step.status == "succeeded":
            previous_results.append(
                {
                    "title": step.title,
                    "content": (step.result_text or "")[-8000:],
                }
            )
            if step.result_text:
                final_text = step.result_text
            if step.run_id:
                last_run_id = step.run_id
            sources.extend(step.result_sources or [])
            continue
        if step.attempt_count >= 3:
            step.status = "failed"
            step.error = "تم بلوغ الحد الأقصى لمحاولات الخطوة."
            step.finished_at = datetime.now(timezone.utc)
            db.commit()
            raise RuntimeError(f"الخطوة {step.sequence} تجاوزت الحد الأقصى للمحاولات.")

        while True:
            refreshed_job = db.get(AgentJob, job.id)
            if refreshed_job is None:
                raise RuntimeError("مهمة الوكيل غير موجودة.")
            if refreshed_job.pause_requested or refreshed_job.status == "paused":
                step.status = "paused"
                _save_agent_job_checkpoint(
                    db,
                    refreshed_job,
                    phase="paused",
                    attempt=step.attempt_count,
                    step_sequence=step.sequence,
                    status="paused",
                    detail="تم إيقاف المهمة مؤقتًا بين محاولات الخطوة.",
                )
                db.commit()
                raise AgentJobPaused("تم إيقاف مهمة الوكيل مؤقتًا.")
            if refreshed_job.cancel_requested:
                step.status = "cancelled"
                step.finished_at = datetime.now(timezone.utc)
                db.commit()
                raise AgentJobCancelled("تم إلغاء مهمة الوكيل.")

            if step.attempt_count >= 3:
                step.status = "failed"
                step.error = "تم بلوغ الحد الأقصى لمحاولات الخطوة."
                step.finished_at = datetime.now(timezone.utc)
                _save_agent_job_checkpoint(
                    db,
                    refreshed_job,
                    phase="failed",
                    attempt=step.attempt_count,
                    step_sequence=step.sequence,
                    detail=step.error,
                )
                db.commit()
                return {
                    "status": "failed",
                    "run_id": last_run_id,
                    "text": final_text,
                    "sources": sources,
                    "input_tokens": total_input_tokens or None,
                    "output_tokens": total_output_tokens or None,
                }

            step.status = "running"
            step.attempt_count += 1
            step.started_at = datetime.now(timezone.utc)
            step.error = None
            if step.attempt_count > 1:
                refreshed_job.retry_count += 1
            _save_agent_job_checkpoint(
                db,
                refreshed_job,
                phase="executing",
                attempt=step.attempt_count,
                step_sequence=step.sequence,
                detail="بدأ تنفيذ محاولة الخطوة.",
            )
            db.commit()

            history = []
            for previous in previous_results[-3:]:
                history.append(
                    {
                        "role": "assistant",
                        "content": f"Checkpoint من خطوة سابقة ({previous['title']}): {previous['content']}",
                    }
                )

            result = asyncio.run(
                AgentRuntime(
                    provider=provider,
                    event_sink=event_sink,
                ).run(
                    task=step.prompt,
                    history=history,
                    conversation=conversation,
                    current_user=user,
                    db=db,
                )
            )
            _assert_agent_job_membership(db, job.id)
            total_input_tokens += result.input_tokens or 0
            total_output_tokens += result.output_tokens or 0
            sources.extend(result.sources or [])
            last_run_id = result.run_id
            final_text = result.text

            step.run_id = result.run_id
            step.result_text = result.text
            step.result_sources = result.sources
            step.finished_at = datetime.now(timezone.utc)
            _save_agent_job_checkpoint(
                db,
                refreshed_job,
                phase="verifying",
                attempt=step.attempt_count,
                step_sequence=step.sequence,
                status=result.status,
                detail="التحقق من نتيجة الخطوة.",
            )
            db.commit()

            if _verify_agent_result(result):
                step.status = "succeeded"
                step.error = None
                step.checkpoint = {
                    "sequence": step.sequence,
                    "status": "succeeded",
                    "run_id": result.run_id,
                    "result_chars": len(result.text or ""),
                    "attempt": step.attempt_count,
                    "completed_at": step.finished_at.isoformat(),
                }
                _save_agent_job_checkpoint(
                    db,
                    refreshed_job,
                    phase="step_completed",
                    attempt=step.attempt_count,
                    step_sequence=step.sequence,
                    status=result.status,
                    detail="اجتازت الخطوة التحقق.",
                )
                db.commit()
                previous_results.append(
                    {
                        "title": step.title,
                        "content": (result.text or "")[-8000:],
                    }
                )
                break

            if (
                _is_retryable_agent_result(result)
                and refreshed_job.retry_count < refreshed_job.max_retries
                and step.attempt_count < 3
            ):
                _ensure_ai_quota(user, workspace, db)
                enforce_ai_cost_budget(user, db)
                step.status = "queued"
                step.error = "لم تجتز الخطوة التحقق؛ ستتم إعادة المحاولة."
                _save_agent_job_checkpoint(
                    db,
                    refreshed_job,
                    phase="retrying",
                    attempt=step.attempt_count,
                    step_sequence=step.sequence,
                    status=result.status,
                    detail="سيتم إعادة المحاولة مع الاحتفاظ بالـcheckpoint.",
                )
                db.commit()
                continue

            step.status = "failed"
            step.error = (
                "توقفت الخطوة عند حاجز أمان غير قابل لإعادة المحاولة."
                if result.status == "stopped"
                else "استُنفدت محاولات التحقق المسموح بها."
            )
            step.checkpoint = {
                "sequence": step.sequence,
                "status": "failed",
                "run_id": result.run_id,
                "attempt": step.attempt_count,
                "completed_at": step.finished_at.isoformat(),
            }
            _save_agent_job_checkpoint(
                db,
                refreshed_job,
                phase="failed",
                attempt=step.attempt_count,
                step_sequence=step.sequence,
                status=result.status,
                detail=step.error,
            )
            db.commit()
            return {
                "status": "failed",
                "run_id": last_run_id,
                "text": final_text,
                "sources": sources,
                "input_tokens": total_input_tokens or None,
                "output_tokens": total_output_tokens or None,
            }

    return {
        "status": "completed",
        "run_id": last_run_id,
        "text": final_text or "اكتملت جميع خطوات سير العمل.",
        "sources": sources,
        "input_tokens": total_input_tokens or None,
        "output_tokens": total_output_tokens or None,
    }


def _execute_agent_job(job_id: int, db=None) -> None:
    owns_session = db is None
    if db is None:
        db = SessionLocal()
    now = datetime.now(timezone.utc)
    try:
        job = db.get(AgentJob, job_id)
        if job is None:
            return
        if job.status in {"succeeded", "failed", "cancelled"}:
            return
        if job.pause_requested:
            job.status = "paused"
            _save_agent_job_checkpoint(
                db,
                job,
                phase="paused",
                attempt=job.retry_count,
                detail="تم إيقاف المهمة قبل بدء التنفيذ.",
            )
            db.commit()
            return

        if job.cancel_requested:
            job.status = "cancelled"
            job.finished_at = now
            _save_agent_job_checkpoint(
                db,
                job,
                phase="cancelled",
                attempt=job.retry_count,
                detail="تم إلغاء المهمة المجدولة.",
            )
            _sync_scheduled_agent_run(
                db,
                job,
                succeeded=False,
                error="تم إلغاء المهمة المجدولة.",
            )
            db.commit()
            return

        # A worker may proceed only if it atomically claims a queued job.
        # A duplicate delivery observing running/paused/terminal state exits.
        claimed = (
            db.query(AgentJob)
            .filter(
                AgentJob.id == job_id,
                AgentJob.status == "queued",
                AgentJob.pause_requested.is_(False),
                AgentJob.cancel_requested.is_(False),
            )
            .update(
                {
                    AgentJob.status: "running",
                    AgentJob.started_at: now,
                    AgentJob.finished_at: None,
                    AgentJob.error: None,
                },
                synchronize_session=False,
            )
        )
        if claimed != 1:
            # Do not roll back caller-owned work when another worker already claimed it.
            db.commit()
            return
        db.commit()
        db.refresh(job)

        user = db.get(User, job.user_id)
        workspace = db.get(Workspace, job.workspace_id)
        conversation = db.get(Conversation, job.conversation_id)
        if not user or not user.is_active or not workspace or not conversation:
            job.status = "failed"
            job.error = "المستخدم أو مساحة العمل أو المحادثة غير متاحة."
            job.finished_at = now
            _sync_scheduled_agent_run(
                db,
                job,
                succeeded=False,
                error=job.error,
            )
            db.commit()
            return

        membership = (
            db.query(WorkspaceMember)
            .filter(
                WorkspaceMember.workspace_id == workspace.id,
                WorkspaceMember.user_id == user.id,
            )
            .first()
        )
        if not membership:
            job.status = "failed"
            job.error = "لم تعد تملك عضوية في مساحة العمل."
            job.finished_at = now
            _sync_scheduled_agent_run(
                db,
                job,
                succeeded=False,
                error=job.error,
            )
            db.commit()
            return

        _ensure_ai_quota(user, workspace, db)
        enforce_ai_cost_budget(user, db)

        model = workspace.default_ai_model
        provider = get_provider(model)
        _save_agent_job_checkpoint(
            db,
            job,
            phase="executing",
            attempt=0,
            detail="بدأ تنفيذ Agent workflow.",
        )
        db.commit()

        async def event_sink(event: dict) -> None:
            await _agent_job_event_sink(db, job.id, event)

        workflow_result = _execute_agent_workflow(
            db,
            job,
            user,
            workspace,
            conversation,
            provider,
            event_sink,
        )

        _assert_agent_job_membership(db, job.id)
        refreshed_job = db.get(AgentJob, job.id)
        if refreshed_job is None:
            raise AgentJobAccessRevoked("مهمة الوكيل لم تعد متاحة.")
        if refreshed_job.cancel_requested:
            refreshed_job.status = "cancelled"
            refreshed_job.finished_at = datetime.now(timezone.utc)
            db.commit()
            return

        refreshed_job.run_id = workflow_result["run_id"]
        refreshed_job.result_text = workflow_result["text"]
        refreshed_job.result_sources = workflow_result["sources"]
        refreshed_job.input_tokens = workflow_result["input_tokens"]
        refreshed_job.output_tokens = workflow_result["output_tokens"]
        refreshed_job.finished_at = datetime.now(timezone.utc)

        if workflow_result["status"] == "completed":
            refreshed_job.status = "succeeded"
            _save_agent_job_checkpoint(
                db,
                refreshed_job,
                phase="completed",
                attempt=refreshed_job.retry_count,
                detail="اكتمل workflow واجتازت خطواته التحقق.",
            )
            db.add(
                Message(
                    conversation_id=conversation.id,
                    role=MessageRole.assistant,
                    content=workflow_result["text"],
                    sources=workflow_result["sources"] or None,
                )
            )
            _sync_scheduled_agent_run(
                db,
                refreshed_job,
                succeeded=True,
                conversation_id=conversation.id,
            )
        else:
            refreshed_job.status = "failed"
            refreshed_job.error = "فشل تنفيذ إحدى خطوات سير العمل."
            _save_agent_job_checkpoint(
                db,
                refreshed_job,
                phase="failed",
                attempt=refreshed_job.retry_count,
                detail=refreshed_job.error,
            )
            _sync_scheduled_agent_run(
                db,
                refreshed_job,
                succeeded=False,
                conversation_id=conversation.id,
                error=refreshed_job.error,
            )

        db.add(
            UsageLog(
                user_id=user.id,
                workspace_id=workspace.id,
                endpoint=f"/agent-jobs/{job.id}",
                model=model,
                input_tokens=workflow_result["input_tokens"],
                output_tokens=workflow_result["output_tokens"],
                provider=getattr(provider, "name", None) or settings.AI_PROVIDER,
            )
        )
        db.commit()

    except AgentJobAccessRevoked as exc:
        # The result is not persisted until after the post-runtime authorization check.
        # Keep the revoked membership change visible and finalize the job in this
        # transaction; rolling back the session can also discard the claimed job row
        # when the caller owns an outer transaction/savepoint.
        job = db.get(AgentJob, job_id)
        if job is not None:
            job.status = "failed"
            job.error = str(exc)[:1000]
            job.finished_at = datetime.now(timezone.utc)
            job.result_text = None
            job.result_sources = None
            job.input_tokens = None
            job.output_tokens = None
            for step in (
                db.query(AgentWorkflowStep)
                .filter(AgentWorkflowStep.agent_job_id == job.id)
                .all()
            ):
                step.result_text = None
                step.result_sources = None
                if step.status == "running":
                    step.status = "failed"
                    step.error = "توقّف التنفيذ بعد سحب صلاحية مساحة العمل."
            _save_agent_job_checkpoint(
                db,
                job,
                phase="failed",
                attempt=job.retry_count,
                detail=job.error,
            )
            _sync_scheduled_agent_run(
                db,
                job,
                succeeded=False,
                error=job.error,
            )
            db.commit()
    except AgentJobPaused:
        job = db.get(AgentJob, job_id)
        if job is not None:
            active_step = (
                db.query(AgentWorkflowStep)
                .filter(
                    AgentWorkflowStep.agent_job_id == job.id,
                    AgentWorkflowStep.status == "running",
                )
                .order_by(AgentWorkflowStep.sequence.asc())
                .first()
            )
            if active_step is not None:
                active_step.status = "paused"
                active_step.error = "تم إيقاف الخطوة مؤقتًا ويمكن استئنافها من checkpoint."
            job.status = "paused"
            job.finished_at = None
            _save_agent_job_checkpoint(
                db,
                job,
                phase="paused",
                attempt=job.retry_count,
                step_sequence=active_step.sequence if active_step else None,
                status="paused",
                detail="تم إيقاف مهمة الوكيل مؤقتًا ويمكن استئنافها من checkpoint.",
            )
            db.commit()
    
    except AgentJobCancelled:
        job = db.get(AgentJob, job_id)
        if job is not None:
            job.status = "cancelled"
            job.finished_at = datetime.now(timezone.utc)
            _save_agent_job_checkpoint(
                db,
                job,
                phase="cancelled",
                attempt=job.retry_count,
                detail="تم إلغاء مهمة الوكيل.",
            )
            _sync_scheduled_agent_run(
                db,
                job,
                succeeded=False,
                error="تم إلغاء المهمة المجدولة.",
            )
            db.commit()
    except Exception as exc:
        logger.exception("Long-running agent job failed: %s", job_id)
        db.rollback()
        job = db.get(AgentJob, job_id)
        if job is not None:
            job.status = "failed"
            job.error = str(exc)[:1000]
            job.finished_at = datetime.now(timezone.utc)
            _save_agent_job_checkpoint(
                db,
                job,
                phase="failed",
                attempt=job.retry_count,
                detail=job.error,
            )
            _sync_scheduled_agent_run(
                db,
                job,
                succeeded=False,
                error=job.error,
            )
            db.commit()
    finally:
        if owns_session:
            db.close()


def _next_occurrence(task: ScheduledTask, now: datetime) -> datetime | None:
    if task.schedule_type == ScheduledTaskType.once:
        return None

    tz = ZoneInfo(task.timezone_name or "UTC")
    local_next_run = task.next_run_at.astimezone(tz)
    local_now = now.astimezone(tz)
    delta = timedelta(
        days=1 if task.schedule_type == ScheduledTaskType.daily else 7
    )

    while local_next_run <= local_now:
        local_next_run += delta

    # نحافظ على وقت المستخدم المحلي في المنطقة الزمنية المحددة، ثم نخزن UTC.
    return local_next_run.astimezone(timezone.utc)


def _ensure_ai_quota(user: User, workspace: Workspace, db) -> None:
    if user.role == UserRole.admin:
        return

    since = datetime.now(timezone.utc) - timedelta(days=1)
    personal_limit = get_daily_ai_limit(user, db)
    personal_used = (
        db.query(UsageLog)
        .filter(
            UsageLog.user_id == user.id,
            UsageLog.created_at >= since,
        )
        .count()
    )
    if personal_used >= personal_limit:
        raise RuntimeError(
            f"تم الوصول إلى الحد اليومي للمستخدم ({personal_limit} طلب)."
        )

    if workspace.daily_ai_request_limit is not None:
        workspace_used = (
            db.query(UsageLog)
            .filter(
                UsageLog.workspace_id == workspace.id,
                UsageLog.created_at >= since,
            )
            .count()
        )
        if workspace_used >= workspace.daily_ai_request_limit:
            raise RuntimeError(
                f"تم الوصول إلى حد مساحة العمل اليومي ({workspace.daily_ai_request_limit} طلب)."
            )


def _scheduled_task_ai_reply(db, prompt: str, model: str, distinct_id: str | None = None, session_id: str | None = None):
    """Release read-only quota/session work before waiting for the AI provider."""
    commit_and_release_connection(db)
    async def run_with_capture_flush():
        reply = await get_ai_reply(prompt, [], model, distinct_id=distinct_id, session_id=session_id)
        await flush_pending_events()
        return reply

    return asyncio.run(run_with_capture_flush())


def _execute_scheduled_task(
    task_id: int,
    run_id: int | None = None,
    db=None,
) -> None:
    owns_session = db is None
    if db is None:
        db = SessionLocal()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    try:
        task = db.get(ScheduledTask, task_id)
        if not task or (run_id is None and not task.is_active):
            return

        run = db.get(ScheduledTaskRun, run_id) if run_id is not None else None
        if run is None:
            run = ScheduledTaskRun(
                scheduled_task_id=task.id,
                user_id=task.user_id,
                workspace_id=task.workspace_id,
                prompt=task.prompt,
                status=ScheduledTaskRunStatus.queued,
            )
            db.add(run)
            db.flush()
        else:
            run.prompt = task.prompt

        run.status = ScheduledTaskRunStatus.running
        run.started_at = now
        run.error = None
        db.commit()

        user = db.get(User, task.user_id)
        workspace = db.get(Workspace, task.workspace_id)
        if not user or not user.is_active or not workspace:
            task.is_active = False
            task.last_error = "المستخدم أو مساحة العمل غير متاحة."
            task.last_run_at = now
            run.status = ScheduledTaskRunStatus.failed
            run.finished_at = now
            run.error = task.last_error
            db.commit()
            return

        membership = (
            db.query(WorkspaceMember)
            .filter(
                WorkspaceMember.workspace_id == workspace.id,
                WorkspaceMember.user_id == user.id,
            )
            .first()
        )
        if not membership:
            task.is_active = False
            task.last_error = "لم تعد تملك عضوية في مساحة العمل."
            task.last_run_at = now
            run.status = ScheduledTaskRunStatus.failed
            run.finished_at = now
            run.error = task.last_error
            db.commit()
            return

        if not has_workspace_permission(db, membership, "scheduled_tasks.manage"):
            task.is_active = False
            task.last_error = "لم تعد تملك صلاحية scheduled_tasks.manage في مساحة العمل."
            task.last_run_at = now
            run.status = ScheduledTaskRunStatus.failed
            run.finished_at = now
            run.error = task.last_error
            db.commit()
            return

        _ensure_ai_quota(user, workspace, db)
        enforce_ai_cost_budget(user, db)

        ai_model = workspace.default_ai_model

        if task.execution_mode == ScheduledTaskExecutionMode.agent:
            title = f"Scheduled Agent: {task.prompt[:70]}".strip()
            conversation = Conversation(
                user_id=user.id,
                workspace_id=workspace.id,
                title=title,
                ai_model=ai_model,
            )
            db.add(conversation)
            db.flush()
            db.add(
                Message(
                    conversation_id=conversation.id,
                    role=MessageRole.user,
                    content=task.prompt,
                )
            )
            job = AgentJob(
                user_id=user.id,
                workspace_id=workspace.id,
                conversation_id=conversation.id,
                task=task.prompt,
                status="queued",
                agent_version=get_agent_configuration_version(user_role=user.role),
                tool_policy_snapshot=get_agent_tool_policy_snapshot(user_role=user.role),
            )
            db.add(job)
            db.flush()

            run.agent_job_id = job.id
            run.status = ScheduledTaskRunStatus.queued
            run.conversation_id = conversation.id
            task.last_run_at = now
            task.last_error = None
            next_run = _next_occurrence(task, now)
            if next_run is None:
                task.next_run_at = now
                task.is_active = False
            else:
                task.next_run_at = next_run
            db.commit()

            try:
                if execute_agent_job is not None:
                    execute_agent_job.delay(job.id)
                else:
                    _execute_agent_job(job.id, db=db)
            except Exception as exc:
                logger.exception(
                    "Failed to enqueue scheduled Agent job task_id=%s job_id=%s",
                    task.id,
                    job.id,
                )
                refreshed_job = db.get(AgentJob, job.id)
                if refreshed_job is not None:
                    refreshed_job.status = "failed"
                    refreshed_job.error = "تعذر جدولة Agent job."
                    refreshed_job.finished_at = datetime.now(timezone.utc)
                    _sync_scheduled_agent_run(
                        db,
                        refreshed_job,
                        succeeded=False,
                        conversation_id=conversation.id,
                        error=refreshed_job.error,
                    )
                    task.last_error = str(exc)[:500]
                    db.commit()
            return

        reply = _scheduled_task_ai_reply(db, task.prompt, ai_model, distinct_id=str(user.id), session_id=str(task.id))

        title_prefix = "Scheduled" if not task.prompt.startswith("م") else "مهمة مجدولة"
        title = f"{title_prefix}: {task.prompt[:70]}".strip()

        conversation = Conversation(
            user_id=user.id,
            workspace_id=workspace.id,
            title=title,
            ai_model=ai_model,
        )
        db.add(conversation)
        db.flush()

        db.add(
            Message(
                conversation_id=conversation.id,
                role=MessageRole.user,
                content=task.prompt,
            )
        )
        db.add(
            Message(
                conversation_id=conversation.id,
                role=MessageRole.assistant,
                content=reply.text,
            )
        )
        db.add(
            UsageLog(
                user_id=user.id,
                workspace_id=workspace.id,
                endpoint=f"/scheduled-tasks/{task.id}",
                model=ai_model,
                input_tokens=reply.input_tokens,
                output_tokens=reply.output_tokens,
                provider=reply.provider,
                latency_ms=reply.latency_ms,
            )
        )

        run.status = ScheduledTaskRunStatus.succeeded
        run.finished_at = now
        run.conversation_id = conversation.id
        run.error = None

        task.last_run_at = now
        task.last_error = None
        next_run = _next_occurrence(task, now)
        if next_run is None:
            task.next_run_at = now
            task.is_active = False
        else:
            task.next_run_at = next_run

        db.commit()

        try:
            notification = notify(
                db,
                user.id,
                "تم تنفيذ المهمة المجدولة",
                f"تم تشغيل: {title}",
                "scheduled_task",
            )
            logger.info(
                "Scheduled task completed: task_id=%s conversation_id=%s notification_id=%s",
                task.id,
                conversation.id,
                notification.id,
            )
        except Exception:
            logger.exception("Failed to create notification for scheduled task %s", task.id)

    except Exception as exc:
        logger.exception("Scheduled task failed: %s", task_id)
        # عند استخدام fallback داخل طلب HTTP، تكون Session مملوكة للمسار
        # وقد تكون فيها معاملة اختبار خارجية. لا نسوي rollback للـ Session
        # المستلمة حتى لا نفقد سجل التنفيذ الذي أنشأناه قبل تشغيل المزود.
        if owns_session:
            db.rollback()

        task = db.get(ScheduledTask, task_id)
        run = db.get(ScheduledTaskRun, run_id) if run_id is not None else None
        if run is not None:
            run.status = ScheduledTaskRunStatus.failed
            run.finished_at = now
            run.error = str(exc)[:500]
        if task:
            task.last_run_at = now
            task.last_error = str(exc)[:500]
            next_run = _next_occurrence(task, now)
            if next_run is None:
                task.next_run_at = now
                task.is_active = False
            else:
                task.next_run_at = next_run
            db.commit()

            try:
                notify(
                    db,
                    task.user_id,
                    "فشل تنفيذ المهمة المجدولة",
                    f"تعذر تنفيذ المهمة: {task.prompt[:120]}",
                    "scheduled_task_error",
                )
            except Exception:
                logger.exception("Failed to notify about scheduled task error %s", task_id)
    finally:
        if owns_session:
            db.close()


def _run_due_scheduled_tasks() -> None:
    db = SessionLocal()
    try:
        now = datetime.now(timezone.utc)
        due_tasks = (
            db.query(ScheduledTask.id, ScheduledTask.next_run_at)
            .filter(
                ScheduledTask.is_active.is_(True),
                ScheduledTask.next_run_at <= now,
            )
            .order_by(ScheduledTask.next_run_at.asc(), ScheduledTask.id.asc())
            .limit(50)
            .all()
        )
        due_slots = [(row[0], row[1]) for row in due_tasks]
    finally:
        db.close()

    for task_id, scheduled_for in due_slots:
        claim_db = SessionLocal()
        try:
            task = claim_db.get(ScheduledTask, task_id)
            if not task or not task.is_active or task.next_run_at != scheduled_for:
                continue

            run = ScheduledTaskRun(
                scheduled_task_id=task.id,
                user_id=task.user_id,
                workspace_id=task.workspace_id,
                prompt=task.prompt,
                scheduled_for=scheduled_for,
                status=ScheduledTaskRunStatus.queued,
            )
            claim_db.add(run)
            try:
                claim_db.commit()
                run_id = run.id
            except IntegrityError:
                # عامل آخر سبق أن حجز نفس الموعد — لا ننفذ المهمة مرتين.
                claim_db.rollback()
                continue
        finally:
            claim_db.close()

        _execute_scheduled_task(task_id, run_id)


def _run_webhook_delivery_outbox_batch(batch_size: int = 50) -> int:
    """Re-enqueue due webhook deliveries and recover abandoned sends."""
    now = datetime.now(timezone.utc)
    stale_sending_before = now - timedelta(minutes=15)
    db = SessionLocal()
    try:
        deliveries = (
            db.query(WebhookDelivery)
            .filter(
                or_(
                    and_(
                        WebhookDelivery.status == "queued",
                        or_(
                            WebhookDelivery.next_attempt_at.is_(None),
                            WebhookDelivery.next_attempt_at <= now,
                        ),
                    ),
                    and_(
                        WebhookDelivery.status == "sending",
                        WebhookDelivery.updated_at <= stale_sending_before,
                    ),
                )
            )
            .order_by(WebhookDelivery.created_at.asc(), WebhookDelivery.id.asc())
            .with_for_update(skip_locked=True)
            .limit(max(1, min(batch_size, 200)))
            .all()
        )
        delivery_ids = []
        for delivery in deliveries:
            if delivery.status == "sending":
                # Legacy/stale sending rows are recoverable only after the
                # bounded HTTP timeout plus a conservative safety interval.
                delivery.status = "queued"
                delivery.next_attempt_at = now
            delivery_ids.append(delivery.id)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Could not claim webhook delivery outbox rows")
        raise
    finally:
        db.close()

    for delivery_id in delivery_ids:
        try:
            deliver_webhook_task.delay(delivery_id)
        except Exception:
            # Keep the durable row queued; the next Beat pass will retry enqueue.
            logger.warning(
                "Could not enqueue webhook delivery %s; it remains in the outbox",
                delivery_id,
            )
    return len(delivery_ids)


def _storage_cleanup_fallback_path(relative_path: str, *, binding: dict | None = None) -> Path:
    root = Path((binding or {}).get("root_path") or settings.UPLOAD_DIR).resolve()
    target = (root / relative_path).resolve()
    if not target.is_relative_to(root):
        raise RuntimeError("Storage cleanup fallback path escaped UPLOAD_DIR")
    return target


def _perform_storage_cleanup(
    operation: str, user_id, object_key, fallback_path,
    storage_profile_id: str | None = None,
    file_attachment_id: int | None = None,
) -> None:
    from app.services.storage import delete_file, delete_user_objects

    from app.services.storage_profiles import (
        StorageBindingUnavailableError,
        capture_active_storage_binding,
    )

    if not storage_profile_id:
        raise StorageBindingUnavailableError(
            "Refusing storage cleanup without verified storage-profile provenance"
        )
    try:
        active_profile_id, binding = capture_active_storage_binding()
    except Exception as exc:
        raise StorageBindingUnavailableError(
            "The recorded storage profile cannot be resolved by this worker"
        ) from exc
    if active_profile_id != storage_profile_id:
        raise StorageBindingUnavailableError(
            "The recorded storage profile is not active on this worker; "
            "cleanup remains unresolved until that backend is available"
        )

    if operation == "delete_user_prefix":
        if user_id is None or int(user_id) < 1:
            raise RuntimeError("Invalid user id in storage cleanup outbox")
        from app.services.file_read_leases import (
            ActiveFileReadLeaseError,
            has_active_user_read_leases,
        )
        if has_active_user_read_leases(int(user_id)):
            raise ActiveFileReadLeaseError(
                "User-prefix cleanup deferred while an active reader lease exists"
            )
        from app.models.upload_cleanup_intent import UploadCleanupIntent
        from app.models.upload_lease import UploadLease

        barrier_db = SessionLocal()
        try:
            admitted_upload = (
                barrier_db.query(UploadLease.id)
                .filter(
                    or_(
                        UploadLease.account_user_id == int(user_id),
                        UploadLease.user_id == int(user_id),
                    ),
                    UploadLease.status.in_(
                        ("receiving", "queued", "processing", "cleanup_pending")
                    ),
                )
                .first()
            )
            pending_compensation = (
                barrier_db.query(UploadCleanupIntent.id)
                .filter(
                    UploadCleanupIntent.object_key.like(f"users/{int(user_id)}/%"),
                    UploadCleanupIntent.status == "pending",
                )
                .first()
            )
        finally:
            barrier_db.close()
        if admitted_upload is not None or pending_compensation is not None:
            raise ActiveFileReadLeaseError(
                "User-prefix cleanup deferred while an admitted upload or compensation remains unresolved"
            )
        delete_user_objects(int(user_id), binding=binding)
        root = Path(binding.get("root_path") or settings.UPLOAD_DIR).resolve()
        user_dir = (root / str(int(user_id))).resolve()
        if not user_dir.is_relative_to(root):
            raise RuntimeError("User cleanup path escaped UPLOAD_DIR")
        if user_dir.exists():
            shutil.rmtree(user_dir)
        return

    if operation == "delete_file":
        if file_attachment_id is not None:
            from app.services.file_read_leases import has_active_file_read_leases, ActiveFileReadLeaseError
            if has_active_file_read_leases(file_attachment_id):
                raise ActiveFileReadLeaseError("File cleanup deferred while an active reader lease exists")
        if not object_key or not fallback_path:
            raise RuntimeError("Incomplete file cleanup outbox payload")
        delete_file(object_key, _storage_cleanup_fallback_path(fallback_path, binding=binding), binding=binding)
        return

    raise RuntimeError(f"Unsupported storage cleanup operation: {operation}")


def _run_storage_cleanup_outbox_batch(batch_size: int = 50) -> int:
    """Claim durable cleanup work and fence every state write by lease ownership."""
    from uuid import uuid4

    now = datetime.now(timezone.utc)
    expired_lease = now - timedelta(minutes=15)
    claim_db = SessionLocal()
    try:
        # A database lease cannot fence an external delete already in flight.
        # Never auto-reclaim an expired running row: quarantine it so another
        # worker cannot issue a duplicate provider operation while the old
        # worker may still be active. Reconciliation must inspect provider state.
        claim_db.query(StorageCleanupOutbox).filter(
            StorageCleanupOutbox.status == "running",
            StorageCleanupOutbox.locked_at.is_not(None),
            StorageCleanupOutbox.locked_at <= expired_lease,
        ).update(
            {
                StorageCleanupOutbox.status: "unresolved",
                StorageCleanupOutbox.locked_at: None,
                StorageCleanupOutbox.lease_token: None,
                StorageCleanupOutbox.last_error: (
                    "Worker lease expired; external storage operation may still "
                    "be in flight; manual reconciliation required."
                ),
            },
            synchronize_session=False,
        )
        rows = (
            claim_db.query(StorageCleanupOutbox)
            .filter(
                StorageCleanupOutbox.status == "pending",
                StorageCleanupOutbox.available_at <= now,
            )
            .order_by(StorageCleanupOutbox.available_at.asc(), StorageCleanupOutbox.id.asc())
            .with_for_update(skip_locked=True)
            .limit(max(1, min(batch_size, 200)))
            .all()
        )
        claimed = []
        for row in rows:
            lease_token = uuid4().hex
            row.status = "running"
            row.locked_at = now
            row.lease_token = lease_token
            row.attempt_count += 1
            claimed.append(
                (
                    row.id,
                    row.operation,
                    row.user_id,
                    row.object_key,
                    row.fallback_path,
                    row.storage_profile_id,
                    row.file_attachment_id,
                    row.attempt_count,
                    lease_token,
                )
            )
        claim_db.commit()
    except Exception:
        claim_db.rollback()
        logger.exception("Could not claim storage cleanup outbox rows")
        raise
    finally:
        claim_db.close()

    for (
        row_id, operation, user_id, object_key, fallback_path,
        storage_profile_id, file_attachment_id, attempt_count, lease_token,
    ) in claimed:
        try:
            _perform_storage_cleanup(
                operation, user_id, object_key, fallback_path, storage_profile_id,
                file_attachment_id,
            )
        except Exception as exc:
            retry_db = SessionLocal()
            try:
                values = {
                    "locked_at": None,
                    "lease_token": None,
                    "last_error": str(exc)[:1000],
                }
                from app.services.file_read_leases import ActiveFileReadLeaseError
                from app.services.storage_profiles import StorageBindingUnavailableError
                if isinstance(exc, StorageBindingUnavailableError):
                    # Historical bindings are quarantined until their exact
                    # backend can be resolved; never retry against today's config.
                    values["status"] = "unresolved"
                elif isinstance(exc, ActiveFileReadLeaseError):
                    # A live reader is a deferral, not a failed cleanup attempt.
                    values["status"] = "pending"
                    values["attempt_count"] = max(0, attempt_count - 1)
                    values["available_at"] = datetime.now(timezone.utc) + timedelta(seconds=30)
                elif attempt_count >= 12:
                    values["status"] = "failed"
                else:
                    delay_seconds = min(3600, 30 * (2 ** min(attempt_count - 1, 7)))
                    values["status"] = "pending"
                    values["available_at"] = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
                updated = (
                    retry_db.query(StorageCleanupOutbox)
                    .filter(
                        StorageCleanupOutbox.id == row_id,
                        StorageCleanupOutbox.status == "running",
                        StorageCleanupOutbox.lease_token == lease_token,
                    )
                    .update(values, synchronize_session=False)
                )
                retry_db.commit()
                if not updated:
                    logger.info("Ignoring stale cleanup failure from worker for outbox item %s", row_id)
                else:
                    logger.warning(
                        "Storage cleanup outbox item %s failed on attempt %s; retry scheduled: %s",
                        row_id, attempt_count, exc,
                    )
            except Exception:
                retry_db.rollback()
                logger.exception("Could not persist retry state for storage cleanup item %s", row_id)
            finally:
                retry_db.close()
        else:
            complete_db = SessionLocal()
            try:
                owned_row = (
                    complete_db.query(StorageCleanupOutbox)
                    .filter(
                        StorageCleanupOutbox.id == row_id,
                        StorageCleanupOutbox.status == "running",
                        StorageCleanupOutbox.lease_token == lease_token,
                    )
                    .with_for_update()
                    .first()
                )
                if owned_row is None:
                    logger.info(
                        "Ignoring stale cleanup completion from worker for outbox item %s",
                        row_id,
                    )
                else:
                    # Finalize metadata and outbox state in one transaction only
                    # after the physical object deletion has succeeded.
                    if owned_row.file_attachment_id is not None:
                        attachment = complete_db.get(
                            FileAttachment, owned_row.file_attachment_id
                        )
                        if attachment is not None:
                            complete_db.delete(attachment)
                    if owned_row.operation == "delete_file" and owned_row.object_key:
                        from app.models.upload_cleanup_intent import UploadCleanupIntent
                        from app.models.upload_lease import UploadLease

                        completed_at = datetime.now(timezone.utc)
                        intents = (
                            complete_db.query(UploadCleanupIntent)
                            .filter(
                                UploadCleanupIntent.object_key == owned_row.object_key,
                                UploadCleanupIntent.status == "pending",
                                UploadCleanupIntent.storage_profile_id
                                == owned_row.storage_profile_id,
                            )
                            .all()
                        )
                        for intent in intents:
                            if intent.lease_id and intent.generation is not None:
                                complete_db.query(UploadLease).filter(
                                    UploadLease.id == intent.lease_id,
                                    UploadLease.generation == intent.generation,
                                    UploadLease.status == "cleanup_pending",
                                ).update(
                                    {
                                        UploadLease.status: "cleaned",
                                        UploadLease.updated_at: completed_at,
                                    },
                                    synchronize_session=False,
                                )
                            intent.status = "completed"
                            intent.attempt_count += 1
                            intent.last_error_code = None
                            intent.completed_at = completed_at
                            intent.updated_at = completed_at
                    owned_row.status = "completed"
                    owned_row.locked_at = None
                    owned_row.lease_token = None
                    owned_row.completed_at = datetime.now(timezone.utc)
                    owned_row.last_error = None
                complete_db.commit()
            except Exception:
                complete_db.rollback()
                logger.exception("Could not finalize storage cleanup item %s", row_id)
            finally:
                complete_db.close()
    return len(claimed)

def _redis_ssl_options(redis_url: str) -> dict | None:
    """Require verified TLS only for Redis URLs that explicitly use rediss://."""
    if urlsplit(redis_url).scheme.lower() != "rediss":
        return None
    return {"ssl_cert_reqs": ssl.CERT_REQUIRED}


try:
    from celery import Celery

    from app.config import settings

    celery_app = Celery(
        "ai_backend",
        broker=settings.CELERY_BROKER_URL,
        backend=settings.CELERY_RESULT_BACKEND,
    )
    # Upstash/managed TLS endpoints use rediss:// and must verify certificates.
    # Local Redis/Valkey test services use redis:// and must remain plain TCP.
    celery_ssl_options = {}
    broker_ssl_options = _redis_ssl_options(settings.CELERY_BROKER_URL)
    result_backend_ssl_options = _redis_ssl_options(settings.CELERY_RESULT_BACKEND)
    if broker_ssl_options is not None:
        celery_ssl_options["broker_use_ssl"] = broker_ssl_options
    if result_backend_ssl_options is not None:
        celery_ssl_options["redis_backend_use_ssl"] = result_backend_ssl_options
    if celery_ssl_options:
        celery_app.conf.update(**celery_ssl_options)
    celery_app.conf.timezone = "UTC"
    celery_app.conf.beat_schedule = {
        "run-due-scheduled-tasks": {
            "task": "run_due_scheduled_tasks",
            "schedule": 60.0,
        },
    }
    if os.getenv("STORAGE_CLEANUP_OUTBOX_ENABLED", "").strip().lower() == "true":
        celery_app.conf.beat_schedule["process-storage-cleanup-outbox"] = {
            "task": "process_storage_cleanup_outbox",
            "schedule": 60.0,
        }
    # Recovery remains opt-in: do not add a new periodic worker/scheduler
    # to existing deployments until the operator explicitly enables it.
    if os.getenv("WEBHOOK_DELIVERY_RECOVERY_ENABLED", "").strip().lower() == "true":
        celery_app.conf.beat_schedule["recover-webhook-deliveries"] = {
            "task": "recover_webhook_deliveries",
            "schedule": 60.0,
        }

    @celery_app.task(name="send_email_task")
    def send_email_task(to: str, subject: str, body: str) -> None:
        send_email(to, subject, body)

    @celery_app.task(name="execute_scheduled_task")
    def execute_scheduled_task(task_id: int, run_id: int) -> None:
        _execute_scheduled_task(task_id, run_id)

    @celery_app.task(name="execute_agent_job")
    def execute_agent_job(job_id: int) -> None:
        _execute_agent_job(job_id)

    @celery_app.task(name="deliver_webhook_task")
    def deliver_webhook_task(delivery_id: int) -> None:
        from app.services.webhook_service import deliver_webhook_delivery

        deliver_webhook_delivery(delivery_id)


    @celery_app.task(name="run_due_scheduled_tasks")
    def run_due_scheduled_tasks() -> None:
        _run_due_scheduled_tasks()

    @celery_app.task(name="process_storage_cleanup_outbox")
    def process_storage_cleanup_outbox() -> int:
        return _run_storage_cleanup_outbox_batch()

    @celery_app.task(name="recover_webhook_deliveries")
    def recover_webhook_deliveries() -> int:
        return _run_webhook_delivery_outbox_batch()

    _CELERY_AVAILABLE = True
except ImportError:
    celery_app = None
    send_email_task = None
    execute_scheduled_task = None
    execute_agent_job = None
    run_due_scheduled_tasks = None
    recover_webhook_deliveries = None
    process_storage_cleanup_outbox = None
    _CELERY_AVAILABLE = False
    logger.info("مكتبة celery غير مثبّتة — المهام الخلفية غير مفعّلة")


def queue_email(to: str, subject: str, body: str) -> None:
    """يحاول جدولة الإيميل عبر Celery؛ لو مو متاح أو فشل الاتصال بـ Redis، يرسله مباشرة."""
    if _CELERY_AVAILABLE:
        try:
            send_email_task.delay(to, subject, body)
            return
        except Exception:
            logger.warning("تعذر إرسال المهمة لـ Celery/Redis — إرسال مباشر بدلها")
    send_email(to, subject, body)