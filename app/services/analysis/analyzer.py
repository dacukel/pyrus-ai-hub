"""Оркестрация анализа одной задачи: allowlist -> redaction -> OpenAI -> валидация -> сохранение.

Принцип: 1 задача Pyrus = 1 независимый результат анализа. Ошибка одной
задачи не должна останавливать очередь остальных (см. app/tasks/analysis_tasks.py).
"""

import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.clients.openai_client import OpenAIClient, OpenAIOutputError, OpenAIRequestError
from app.core.config import Settings, get_settings
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.core.metrics import (
    ANALYSIS_JOBS_FAILED_TOTAL,
    ANALYSIS_JOBS_TOTAL,
    ANALYSIS_REDACTION_BLOCKED_TOTAL,
    ANALYSIS_VALIDATION_FAILED_TOTAL,
)
from app.db.enums import AnalysisJobStatus
from app.db.models.analysis import AnalysisJob, AnalysisProfile, AnalysisResult
from app.db.models.audit import AuditLog
from app.db.models.task import PyrusComment, PyrusTask
from app.schemas.analysis import TaskAnalysisResult
from app.services.analysis.cost import estimate_cost_usd, is_daily_budget_exceeded
from app.services.analysis.validation import validate_result
from app.services.field_allowlist import FieldAllowlistNotFoundError
from app.services.payload_builder import build_ai_payload
from app.services.redaction import scan_for_leaks

logger = get_logger(__name__)

# Статусы, для которых повторный вызов "проанализируй эту задачу" безопасно
# запускает НОВЫЙ запрос к OpenAI. Остальные (succeeded/failed/validation_failed/
# blocked_by_redaction) — терминальные: повторный запуск требует явного retry
# (см. app/api/routes/analysis.py::retry_job, python -m app.cli analyze
# пропускает такие job без обращения к OpenAI — иначе каждый повторный вызов
# analyze тратил бы токены на заведомо непроходящие задачи, что нарушает
# идемпотентность; найдено live-тестом Этапа D).
RESUMABLE_JOB_STATUSES = frozenset({AnalysisJobStatus.PENDING, AnalysisJobStatus.RETRYABLE})

RETRY_ELIGIBLE_JOB_STATUSES = frozenset(
    {
        AnalysisJobStatus.RETRYABLE,
        AnalysisJobStatus.FAILED,
        AnalysisJobStatus.VALIDATION_FAILED,
        AnalysisJobStatus.BLOCKED_BY_REDACTION,
    }
)


class DailyBudgetExceededError(AppError):
    """OPENAI_DAILY_BUDGET_USD исчерпан на сегодня — новые анализы не запускаются."""


class TaskNotFoundError(AppError):
    pass


class AnalysisProfileNotFoundError(AppError):
    pass


def get_or_create_job(
    db: Session, task: PyrusTask, profile: AnalysisProfile
) -> tuple[AnalysisJob, bool]:
    """Идемпотентность: (task_id, last_modified_date, profile_version). Возвращает (job, created)."""
    existing = db.execute(
        select(AnalysisJob).where(
            AnalysisJob.task_id == task.id,
            AnalysisJob.last_modified_date == task.last_modified_date,
            AnalysisJob.profile_version == profile.version,
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing, False

    job = AnalysisJob(
        task_id=task.id,
        profile_id=profile.id,
        last_modified_date=task.last_modified_date,
        profile_version=profile.version,
        status=AnalysisJobStatus.PENDING,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job, True


def _audit(db: Session, actor: str, action: str, job: AnalysisJob) -> None:
    db.add(
        AuditLog(
            actor=actor,
            action=action,
            entity_type="analysis_job",
            entity_id=str(job.id),
            details_json={"status": job.status.value, "escalated": job.escalated},
            created_at=datetime.datetime.now(tz=datetime.UTC),
        )
    )
    db.commit()


async def execute_analysis_job(
    db: Session, job_id: int, settings: Settings | None = None, actor: str = "system"
) -> AnalysisJob:
    settings = settings or get_settings()
    job = db.get(AnalysisJob, job_id)
    if job is None:
        raise AppError(f"AnalysisJob id={job_id} не найден")

    # SUCCEEDED job повторно не обрабатываем (идемпотентность на уровне запуска).
    if job.status == AnalysisJobStatus.SUCCEEDED:
        return job

    if is_daily_budget_exceeded(db, settings):
        job.status = AnalysisJobStatus.RETRYABLE
        job.error = "OPENAI_DAILY_BUDGET_USD исчерпан на сегодня"
        db.commit()
        return job

    task = db.get(PyrusTask, job.task_id)
    if task is None:
        job.status = AnalysisJobStatus.FAILED
        job.error = f"PyrusTask id={job.task_id} не найден"
        db.commit()
        return job

    profile = db.get(AnalysisProfile, job.profile_id)
    if profile is None:
        job.status = AnalysisJobStatus.FAILED
        job.error = f"AnalysisProfile id={job.profile_id} не найден"
        db.commit()
        return job

    if not profile.bulk_model or not profile.escalation_model:
        job.status = AnalysisJobStatus.FAILED
        job.error = (
            "AI analysis is not configured: set available "
            "OPENAI_BULK_MODEL and OPENAI_ESCALATION_MODEL"
        )
        db.commit()
        ANALYSIS_JOBS_TOTAL.labels(status="failed").inc()
        return job

    job.status = AnalysisJobStatus.RUNNING
    db.commit()

    try:
        comments = db.execute(
            select(PyrusComment).where(PyrusComment.task_id == task.id)
        ).scalars().all()
        payload, redaction_report = build_ai_payload(task, comments)
    except FieldAllowlistNotFoundError as exc:
        job.status = AnalysisJobStatus.FAILED
        job.error = str(exc)
        db.commit()
        ANALYSIS_JOBS_TOTAL.labels(status="failed").inc()
        return job

    job.redaction_report = redaction_report

    leaks = scan_for_leaks(payload)
    if leaks:
        job.status = AnalysisJobStatus.BLOCKED_BY_REDACTION
        job.error = f"Обнаружены потенциальные утечки после redaction: {leaks}"
        db.commit()
        ANALYSIS_REDACTION_BLOCKED_TOTAL.inc()
        ANALYSIS_JOBS_TOTAL.labels(status="blocked_by_redaction").inc()
        _audit(db, actor, "analysis_blocked", job)
        return job

    escalated = False
    try:
        async with OpenAIClient(settings) as client:
            result, usage = await client.analyze(
                model=profile.bulk_model,
                system_prompt=profile.system_prompt,
                payload=payload,
                response_schema=TaskAnalysisResult,
            )
            validation_error = validate_result(result, task.pyrus_task_id, payload)

            needs_escalation = (
                validation_error is not None or result.confidence < profile.confidence_threshold
            )
            if needs_escalation:
                escalated = True
                logger.info(
                    "analysis_escalating",
                    job_id=job.id,
                    reason="validation_failed" if validation_error else "low_confidence",
                )
                result, usage = await client.analyze(
                    model=profile.escalation_model,
                    system_prompt=profile.system_prompt,
                    payload=payload,
                    response_schema=TaskAnalysisResult,
                )
                validation_error = validate_result(result, task.pyrus_task_id, payload)
    except OpenAIRequestError as exc:
        model_unavailable = exc.status_code in {400, 401, 403, 404}
        job.status = AnalysisJobStatus.FAILED if model_unavailable else AnalysisJobStatus.RETRYABLE
        job.error = str(exc)
        job.retry_count += 1
        job.escalated = escalated
        db.commit()
        ANALYSIS_JOBS_FAILED_TOTAL.inc()
        ANALYSIS_JOBS_TOTAL.labels(status=job.status.value).inc()
        return job
    except OpenAIOutputError as exc:
        job.status = AnalysisJobStatus.VALIDATION_FAILED
        job.error = str(exc)
        job.escalated = escalated
        db.commit()
        ANALYSIS_VALIDATION_FAILED_TOTAL.inc()
        ANALYSIS_JOBS_TOTAL.labels(status="validation_failed").inc()
        return job

    if validation_error is not None:
        job.status = AnalysisJobStatus.VALIDATION_FAILED
        job.error = validation_error
        job.escalated = escalated
        db.commit()
        ANALYSIS_VALIDATION_FAILED_TOTAL.inc()
        ANALYSIS_JOBS_TOTAL.labels(status="validation_failed").inc()
        return job

    now = datetime.datetime.now(tz=datetime.UTC)
    analysis_result = AnalysisResult(
        job_id=job.id,
        task_id=task.id,
        schema_version=result.schema_version,
        result_json=result.model_dump(mode="json"),
        confidence=result.confidence,
        model=usage.model,
        escalated=escalated,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        request_id=usage.response_id,
        duration_ms=usage.duration_ms,
        estimated_cost_usd=estimate_cost_usd(usage, settings, escalation=escalated),
        is_stale=False,
        created_at=now,
    )
    db.add(analysis_result)
    db.flush()
    db.execute(
        update(AnalysisResult)
        .where(AnalysisResult.task_id == task.id, AnalysisResult.id != analysis_result.id)
        .values(is_stale=True)
    )

    job.status = AnalysisJobStatus.SUCCEEDED
    job.escalated = escalated
    job.error = None  # очищаем ошибку предыдущей неуспешной попытки, если была
    db.commit()
    ANALYSIS_JOBS_TOTAL.labels(status="succeeded").inc()
    _audit(db, actor, "analysis_succeeded", job)
    return job
