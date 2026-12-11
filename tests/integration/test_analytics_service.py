import datetime

from sqlalchemy.orm import Session

from app.db.models.search_document import TaskSearchDocument
from app.db.models.task import PyrusTask
from app.services import analytics as analytics_service
from app.services.search_query import SearchFilters


def _make_doc(
    db: Session,
    *,
    pyrus_task_id: int,
    has_analysis: bool,
    analysis_job_status: str | None,
    analysis_is_stale: bool = False,
    confidence: float | None = None,
    data_sufficient: bool | None = None,
    request_type: str | None = None,
) -> None:
    now = datetime.datetime.now(tz=datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=pyrus_task_id,
        form_id=999999,
        normalized_payload={},
        first_seen_at=now,
        last_seen_at=now,
        is_archived=False,
    )
    db.add(task)
    db.flush()
    doc = TaskSearchDocument(
        task_id=task.id,
        pyrus_task_id=pyrus_task_id,
        primary_source_id=None,
        form_id=999999,
        is_archived=False,
        create_date=now,
        last_modified_date=now,
        current_step=1,
        title="x",
        text_content="x",
        has_analysis=has_analysis,
        analysis_job_status=analysis_job_status,
        analysis_is_stale=analysis_is_stale,
        request_type=request_type,
        category=None,
        priority=None,
        status=None,
        risk_flags=[],
        data_sufficient=data_sufficient,
        confidence=confidence,
        indexed_at=now,
    )
    db.add(doc)
    db.commit()


def test_summary_zero_tasks(db_session: Session) -> None:
    summary = analytics_service.get_summary(db_session, SearchFilters(form_id=-999))
    assert summary.total_tasks == 0
    assert summary.coverage_percent == 0.0
    assert summary.average_confidence is None


def test_summary_separates_statuses_without_mixing(db_session: Session) -> None:
    _make_doc(db_session, pyrus_task_id=700001, has_analysis=True, analysis_job_status="succeeded", confidence=0.9)
    _make_doc(db_session, pyrus_task_id=700002, has_analysis=False, analysis_job_status="validation_failed")
    _make_doc(db_session, pyrus_task_id=700003, has_analysis=False, analysis_job_status="failed")
    _make_doc(db_session, pyrus_task_id=700004, has_analysis=False, analysis_job_status="blocked_by_redaction")
    _make_doc(db_session, pyrus_task_id=700005, has_analysis=True, analysis_job_status="succeeded", analysis_is_stale=True)
    _make_doc(db_session, pyrus_task_id=700006, has_analysis=False, analysis_job_status=None)

    filters = SearchFilters(form_id=999999)
    all_docs = [700001, 700002, 700003, 700004, 700005, 700006]
    summary = analytics_service.get_summary(db_session, filters)

    assert summary.total_tasks == len(all_docs)
    assert summary.analyzed_tasks == 1
    assert summary.validation_failed == 1
    assert summary.failed == 1
    assert summary.blocked_by_redaction == 1
    assert summary.stale == 1
    assert summary.not_analyzed == 1
    assert summary.average_confidence == 0.9


def test_distributions_only_include_valid_non_stale_results(db_session: Session) -> None:
    _make_doc(
        db_session,
        pyrus_task_id=700101,
        has_analysis=True,
        analysis_job_status="succeeded",
        request_type="incident",
        confidence=0.8,
    )
    _make_doc(
        db_session,
        pyrus_task_id=700102,
        has_analysis=True,
        analysis_job_status="succeeded",
        analysis_is_stale=True,
        request_type="incident",
        confidence=0.8,
    )
    _make_doc(db_session, pyrus_task_id=700103, has_analysis=False, analysis_job_status="validation_failed")

    distributions = analytics_service.get_distributions(db_session, SearchFilters(form_id=999999))
    incident_rows = [r for r in distributions["request_type"] if r["value"] == "incident"]
    assert len(incident_rows) == 1
    assert incident_rows[0]["count"] == 1


def test_data_quality_report_counts(db_session: Session) -> None:
    _make_doc(db_session, pyrus_task_id=700201, has_analysis=True, analysis_job_status="succeeded", data_sufficient=True)
    _make_doc(db_session, pyrus_task_id=700202, has_analysis=True, analysis_job_status="succeeded", data_sufficient=False)

    report = analytics_service.get_data_quality_report(db_session, SearchFilters(form_id=999999))
    assert report["sufficient"] >= 1
    assert report["insufficient"] >= 1
