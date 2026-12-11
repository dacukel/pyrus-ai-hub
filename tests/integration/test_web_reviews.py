import datetime
import re

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db.models.analysis import AnalysisJob, AnalysisProfile, AnalysisResult
from app.db.models.task import PyrusTask


def _make_result(db: Session) -> AnalysisResult:
    now = datetime.datetime.now(tz=datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=800001,
        form_id=900002,
        normalized_payload={},
        first_seen_at=now,
        last_seen_at=now,
        last_modified_date=now,
        is_archived=False,
    )
    db.add(task)
    db.flush()

    profile = AnalysisProfile(
        code="review-test-profile",
        name="Review test",
        version=1,
        system_prompt="x",
        schema_json={},
        bulk_model="test-bulk-model",
        escalation_model="test-escalation-model",
    )
    db.add(profile)
    db.flush()

    job = AnalysisJob(
        task_id=task.id,
        profile_id=profile.id,
        last_modified_date=now,
        profile_version=1,
        status="succeeded",
    )
    db.add(job)
    db.flush()

    result = AnalysisResult(
        job_id=job.id,
        task_id=task.id,
        schema_version="1.0",
        result_json={"summary": "тестовый результат для проверки"},
        confidence=0.5,
        model="test-bulk-model",
        is_stale=False,
        created_at=now,
    )
    db.add(result)
    db.commit()
    db.refresh(result)
    return result


def _extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match is not None
    return match.group(1)


def test_reviews_page_lists_unreviewed_result(authed_client: TestClient, db_session: Session) -> None:
    _make_result(db_session)
    response = authed_client.get("/reviews")
    assert response.status_code == 200
    assert "тестовый результат" in response.text


def test_submit_review_creates_review_row(authed_client: TestClient, db_session: Session) -> None:
    from sqlalchemy import select

    from app.db.models.analysis import AnalysisReview

    result = _make_result(db_session)
    page = authed_client.get("/reviews")
    csrf_token = _extract_csrf(page.text)

    response = authed_client.post(
        f"/reviews/{result.id}",
        data={"rating": "correct", "comment": "выглядит верно", "csrf_token": csrf_token},
        follow_redirects=False,
    )
    assert response.status_code == 303

    review = db_session.execute(
        select(AnalysisReview).where(AnalysisReview.result_id == result.id)
    ).scalar_one_or_none()
    assert review is not None
    assert review.rating.value == "correct"
    assert review.comment == "выглядит верно"


def test_submit_review_requires_valid_csrf(authed_client: TestClient, db_session: Session) -> None:
    from sqlalchemy import select

    from app.db.models.analysis import AnalysisReview

    result = _make_result(db_session)
    response = authed_client.post(
        f"/reviews/{result.id}",
        data={"rating": "correct", "comment": "", "csrf_token": "forged"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    review = db_session.execute(
        select(AnalysisReview).where(AnalysisReview.result_id == result.id)
    ).scalar_one_or_none()
    assert review is None


def test_reviews_require_authentication(client: TestClient) -> None:
    response = client.get("/reviews", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")
