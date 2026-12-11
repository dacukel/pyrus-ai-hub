"""Полный pipeline анализа: OpenAI замокан на уровне OpenAIClient (реальная БД).

Покрывает чек-лист Этапа D: valid result, malformed result, wrong task ID,
nonexistent evidence ID, wrong evidence excerpt, timeout/429/500,
low confidence -> escalation, idempotent rerun, stale analysis,
blocked_by_redaction, отсутствие field allowlist.
"""

import datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.services.analysis.analyzer as analyzer_module
from app.clients.openai_client import AnalysisUsage, OpenAIOutputError, OpenAIRequestError
from app.core.config import Settings
from app.db.enums import AnalysisJobStatus
from app.db.models.analysis import AnalysisProfile, AnalysisResult
from app.db.models.task import PyrusTask
from app.schemas.analysis import (
    DataQuality,
    Evidence,
    EvidenceSourceType,
    Priority,
    RequestType,
    TaskAnalysisResult,
    TaskStatus,
)
from app.services.analysis.analyzer import execute_analysis_job, get_or_create_job
from app.services.analysis.profiles import get_or_create_service_desk_profile


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        openai_api_key="test-key",
        openai_bulk_model="test-bulk",
        openai_escalation_model="test-escalation",
        analysis_confidence_threshold=0.7,
    )


def _make_task(db: Session, pyrus_task_id: int) -> PyrusTask:
    now = datetime.datetime.now(tz=datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=pyrus_task_id,
        form_id=900002,
        create_date=now,
        last_modified_date=now,
        current_step=1,
        normalized_payload={"fields": [{"id": 1, "type": "text", "value": "VPN не работает"}]},
        first_seen_at=now,
        last_seen_at=now,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def _good_result(task_id: int, confidence: float = 0.9) -> TaskAnalysisResult:
    return TaskAnalysisResult(
        task_id=task_id,
        summary="VPN не работает",
        request_type=RequestType.INCIDENT,
        priority=Priority.NORMAL,
        status=TaskStatus.NEW,
        data_quality=DataQuality(sufficient=True, missing=[], contradictions=[]),
        confidence=confidence,
        evidence=[
            Evidence(
                source_type=EvidenceSourceType.FIELD,
                source_id="Проблема",
                reason="Прямое указание в поле",
                excerpt="VPN не работает",
            )
        ],
    )


def _usage(model: str) -> AnalysisUsage:
    return AnalysisUsage(model=model, input_tokens=100, output_tokens=50, response_id="resp_1", duration_ms=500)


class _FakeOpenAIClient:
    def __init__(self, queue: list[Any]) -> None:
        self._queue = list(queue)

    async def __aenter__(self) -> "_FakeOpenAIClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def analyze(self, **_kwargs: Any) -> Any:
        item = self._queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _patch_openai(monkeypatch: pytest.MonkeyPatch, queue: list[Any]) -> None:
    monkeypatch.setattr(
        analyzer_module, "OpenAIClient", lambda settings=None: _FakeOpenAIClient(queue)
    )


@pytest.fixture
def profile(db_session: Session) -> AnalysisProfile:
    return get_or_create_service_desk_profile(db_session, _settings())


async def test_valid_result_is_stored(
    db_session: Session, profile: AnalysisProfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _make_task(db_session, 900001)
    job, created = get_or_create_job(db_session, task, profile)
    assert created is True
    _patch_openai(monkeypatch, [(_good_result(task.pyrus_task_id), _usage("test-bulk"))])

    job = await execute_analysis_job(db_session, job.id, settings=_settings(), actor="test")

    assert job.status == AnalysisJobStatus.SUCCEEDED
    assert job.escalated is False
    result = db_session.execute(
        select(AnalysisResult).where(AnalysisResult.job_id == job.id)
    ).scalar_one()
    assert result.confidence == 0.9
    assert result.is_stale is False


async def test_malformed_result_marks_validation_failed(
    db_session: Session, profile: AnalysisProfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _make_task(db_session, 900002)
    job, _created = get_or_create_job(db_session, task, profile)
    _patch_openai(monkeypatch, [OpenAIOutputError("OpenAI не вернул структурированный ответ")])

    job = await execute_analysis_job(db_session, job.id, settings=_settings(), actor="test")
    assert job.status == AnalysisJobStatus.VALIDATION_FAILED


async def test_wrong_task_id_escalates_then_fails(
    db_session: Session, profile: AnalysisProfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _make_task(db_session, 700020)
    job, _created = get_or_create_job(db_session, task, profile)
    wrong = _good_result(7000000001)
    _patch_openai(
        monkeypatch,
        [(wrong, _usage("test-bulk")), (wrong, _usage("test-escalation"))],
    )
    job = await execute_analysis_job(db_session, job.id, settings=_settings(), actor="test")
    assert job.status == AnalysisJobStatus.VALIDATION_FAILED
    assert job.escalated is True


async def test_nonexistent_evidence_id_escalates_then_succeeds(
    db_session: Session, profile: AnalysisProfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _make_task(db_session, 700021)
    job, _created = get_or_create_job(db_session, task, profile)
    bad = _good_result(task.pyrus_task_id)
    bad.evidence = [
        Evidence(
            source_type=EvidenceSourceType.FIELD, source_id="НЕТ ТАКОГО ПОЛЯ", reason="x", excerpt="x"
        )
    ]
    good = _good_result(task.pyrus_task_id)
    _patch_openai(monkeypatch, [(bad, _usage("test-bulk")), (good, _usage("test-escalation"))])

    job = await execute_analysis_job(db_session, job.id, settings=_settings(), actor="test")
    assert job.status == AnalysisJobStatus.SUCCEEDED
    assert job.escalated is True


async def test_wrong_evidence_excerpt_is_rejected(
    db_session: Session, profile: AnalysisProfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _make_task(db_session, 700022)
    job, _created = get_or_create_job(db_session, task, profile)
    bad = _good_result(task.pyrus_task_id)
    bad.evidence = [
        Evidence(
            source_type=EvidenceSourceType.FIELD,
            source_id="Проблема",
            reason="x",
            excerpt="совсем другая цитата, которой не было",
        )
    ]
    _patch_openai(monkeypatch, [(bad, _usage("test-bulk")), (bad, _usage("test-escalation"))])

    job = await execute_analysis_job(db_session, job.id, settings=_settings(), actor="test")
    assert job.status == AnalysisJobStatus.VALIDATION_FAILED


@pytest.mark.parametrize(
    "error_message", ["timeout after 3 attempts", "429 rate limited", "500 internal server error"]
)
async def test_retryable_openai_errors_mark_job_retryable(
    db_session: Session,
    profile: AnalysisProfile,
    monkeypatch: pytest.MonkeyPatch,
    error_message: str,
) -> None:
    task = _make_task(db_session, hash(error_message) % 1_000_000 + 900100)
    job, _created = get_or_create_job(db_session, task, profile)
    _patch_openai(monkeypatch, [OpenAIRequestError(error_message)])

    job = await execute_analysis_job(db_session, job.id, settings=_settings(), actor="test")
    assert job.status == AnalysisJobStatus.RETRYABLE
    assert job.retry_count == 1
    assert job.error == error_message


async def test_low_confidence_triggers_escalation(
    db_session: Session, profile: AnalysisProfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _make_task(db_session, 700023)
    job, _created = get_or_create_job(db_session, task, profile)
    low = _good_result(task.pyrus_task_id, confidence=0.3)
    high = _good_result(task.pyrus_task_id, confidence=0.95)
    _patch_openai(monkeypatch, [(low, _usage("test-bulk")), (high, _usage("test-escalation"))])

    job = await execute_analysis_job(db_session, job.id, settings=_settings(), actor="test")
    assert job.status == AnalysisJobStatus.SUCCEEDED
    assert job.escalated is True
    result = db_session.execute(
        select(AnalysisResult).where(AnalysisResult.job_id == job.id)
    ).scalar_one()
    assert result.confidence == 0.95


async def test_idempotent_rerun_does_not_call_openai_again(
    db_session: Session, profile: AnalysisProfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _make_task(db_session, 700024)
    job, created = get_or_create_job(db_session, task, profile)
    assert created is True
    _patch_openai(monkeypatch, [(_good_result(task.pyrus_task_id), _usage("test-bulk"))])
    job = await execute_analysis_job(db_session, job.id, settings=_settings(), actor="test")
    assert job.status == AnalysisJobStatus.SUCCEEDED

    job2, created2 = get_or_create_job(db_session, task, profile)
    assert created2 is False
    assert job2.id == job.id

    # Пустая очередь: если бы OpenAI вызвался снова, упало бы с IndexError.
    _patch_openai(monkeypatch, [])
    job3 = await execute_analysis_job(db_session, job.id, settings=_settings(), actor="test")
    assert job3.status == AnalysisJobStatus.SUCCEEDED


async def test_stale_analysis_on_task_change(
    db_session: Session, profile: AnalysisProfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _make_task(db_session, 700025)
    job1, _created = get_or_create_job(db_session, task, profile)
    _patch_openai(monkeypatch, [(_good_result(task.pyrus_task_id), _usage("test-bulk"))])
    job1 = await execute_analysis_job(db_session, job1.id, settings=_settings(), actor="test")
    result1 = db_session.execute(
        select(AnalysisResult).where(AnalysisResult.job_id == job1.id)
    ).scalar_one()
    assert result1.is_stale is False

    task.last_modified_date = task.last_modified_date + datetime.timedelta(hours=1)
    db_session.commit()
    job2, created2 = get_or_create_job(db_session, task, profile)
    assert created2 is True
    _patch_openai(monkeypatch, [(_good_result(task.pyrus_task_id), _usage("test-bulk"))])
    job2 = await execute_analysis_job(db_session, job2.id, settings=_settings(), actor="test")
    assert job2.status == AnalysisJobStatus.SUCCEEDED

    db_session.refresh(result1)
    assert result1.is_stale is True
    result2 = db_session.execute(
        select(AnalysisResult).where(AnalysisResult.job_id == job2.id)
    ).scalar_one()
    assert result2.is_stale is False


async def test_leak_detected_after_redaction_blocks_request(
    db_session: Session, profile: AnalysisProfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _make_task(db_session, 700026)
    job, _created = get_or_create_job(db_session, task, profile)
    monkeypatch.setattr(analyzer_module, "scan_for_leaks", lambda payload: {"email": 1})
    _patch_openai(monkeypatch, [])  # OpenAI не должен вызываться вообще

    job = await execute_analysis_job(db_session, job.id, settings=_settings(), actor="test")
    assert job.status == AnalysisJobStatus.BLOCKED_BY_REDACTION


async def test_task_without_field_allowlist_fails(
    db_session: Session, profile: AnalysisProfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _make_task(db_session, 900010)
    task.form_id = 1  # нет allowlist для этой формы
    db_session.commit()
    job, _created = get_or_create_job(db_session, task, profile)
    _patch_openai(monkeypatch, [])

    job = await execute_analysis_job(db_session, job.id, settings=_settings(), actor="test")
    assert job.status == AnalysisJobStatus.FAILED


async def test_error_field_cleared_on_successful_retry(
    db_session: Session, profile: AnalysisProfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Регрессия: job.error оставался виден после успешного повтора —
    обнаружено живым тестом Этапа D (status=succeeded, но error всё ещё
    показывал сообщение от предыдущей неудачной попытки)."""
    task = _make_task(db_session, 900011)
    job, _created = get_or_create_job(db_session, task, profile)
    wrong = _good_result(7000000001)
    _patch_openai(
        monkeypatch, [(wrong, _usage("test-bulk")), (wrong, _usage("test-escalation"))]
    )
    job = await execute_analysis_job(db_session, job.id, settings=_settings(), actor="test")
    assert job.status == AnalysisJobStatus.VALIDATION_FAILED
    assert job.error is not None

    # Ручной retry (как в API/CLI retry): сброс в PENDING, повторный запуск.
    job.status = AnalysisJobStatus.PENDING
    db_session.commit()
    good = _good_result(task.pyrus_task_id)
    _patch_openai(monkeypatch, [(good, _usage("test-bulk"))])
    job = await execute_analysis_job(db_session, job.id, settings=_settings(), actor="test")

    assert job.status == AnalysisJobStatus.SUCCEEDED
    assert job.error is None
