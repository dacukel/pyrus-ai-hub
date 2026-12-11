"""Регрессия: CLI `analyze` безусловно перезапускал execute_analysis_job даже
для задач в терминальном статусе (validation_failed/failed/blocked_by_redaction),
тратя новые OpenAI-запросы при каждом повторном вызове — обнаружено живым
тестом Этапа D (идемпотентность 50-задачного прогона). API уже ограничивал
повтор статусами pending/retryable — теперь CLI и API используют одну и ту же
константу."""

from app.db.enums import AnalysisJobStatus
from app.services.analysis.analyzer import RESUMABLE_JOB_STATUSES, RETRY_ELIGIBLE_JOB_STATUSES


def test_resumable_statuses_are_only_pending_and_retryable() -> None:
    assert {AnalysisJobStatus.PENDING, AnalysisJobStatus.RETRYABLE} == RESUMABLE_JOB_STATUSES


def test_succeeded_is_not_resumable() -> None:
    assert AnalysisJobStatus.SUCCEEDED not in RESUMABLE_JOB_STATUSES


def test_validation_failed_is_not_resumable_but_is_retry_eligible() -> None:
    assert AnalysisJobStatus.VALIDATION_FAILED not in RESUMABLE_JOB_STATUSES
    assert AnalysisJobStatus.VALIDATION_FAILED in RETRY_ELIGIBLE_JOB_STATUSES


def test_blocked_by_redaction_is_not_resumable_but_is_retry_eligible() -> None:
    assert AnalysisJobStatus.BLOCKED_BY_REDACTION not in RESUMABLE_JOB_STATUSES
    assert AnalysisJobStatus.BLOCKED_BY_REDACTION in RETRY_ELIGIBLE_JOB_STATUSES


def test_succeeded_is_not_retry_eligible() -> None:
    assert AnalysisJobStatus.SUCCEEDED not in RETRY_ELIGIBLE_JOB_STATUSES
