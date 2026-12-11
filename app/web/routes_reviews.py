import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency
from app.core.config import Settings, get_settings
from app.db.enums import AnalysisRating
from app.db.models.analysis import AnalysisJob, AnalysisResult, AnalysisReview
from app.db.models.task import PyrusTask
from app.db.models.user import User
from app.web.csrf import generate_csrf_token, verify_csrf_token
from app.web.deps import require_web_user
from app.web.templates import templates

router = APIRouter(tags=["web-reviews"])

LOW_CONFIDENCE_THRESHOLD = 0.7


@router.get("/reviews")
def reviews_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Any:
    reviewed_result_ids = {
        row[0] for row in db.execute(select(AnalysisReview.result_id)).all()
    }

    succeeded_results = db.execute(
        select(AnalysisResult).where(AnalysisResult.is_stale.is_(False)).order_by(AnalysisResult.id.desc())
    ).scalars().all()

    not_reviewed = []
    low_confidence = []
    stale_results = []
    for result in succeeded_results:
        job = db.get(AnalysisJob, result.job_id)
        task = db.get(PyrusTask, result.task_id)
        is_stale = job is not None and task is not None and job.last_modified_date != task.last_modified_date
        entry = {"result": result, "task": task, "job": job}
        if is_stale:
            stale_results.append(entry)
        elif result.id not in reviewed_result_ids:
            not_reviewed.append(entry)
            if (result.confidence or 1.0) < LOW_CONFIDENCE_THRESHOLD:
                low_confidence.append(entry)

    validation_failed_jobs = db.execute(
        select(AnalysisJob)
        .where(AnalysisJob.status == "validation_failed")
        .order_by(AnalysisJob.id.desc())
    ).scalars().all()
    validation_failed = [
        {"job": job, "task": db.get(PyrusTask, job.task_id)} for job in validation_failed_jobs
    ]

    csrf_token = generate_csrf_token(settings.session_secret, "web-session")
    return templates.TemplateResponse(
        request,
        "reviews.html",
        {
            "current_user": user,
            "active_nav": "reviews",
            "not_reviewed": not_reviewed,
            "low_confidence": low_confidence,
            "stale_results": stale_results,
            "validation_failed": validation_failed,
            "csrf_token": csrf_token,
            "ratings": list(AnalysisRating),
        },
    )


@router.post("/reviews/{result_id}")
def submit_review(
    result_id: int,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    rating: Annotated[str, Form()],
    comment: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
) -> Any:
    if not verify_csrf_token(settings.session_secret, "web-session", csrf_token):
        return RedirectResponse("/reviews", status_code=303)

    result = db.get(AnalysisResult, result_id)
    if result is None:
        return RedirectResponse("/reviews", status_code=303)

    try:
        rating_enum = AnalysisRating(rating)
    except ValueError:
        return RedirectResponse("/reviews", status_code=303)

    # Ручная оценка — только локальная БД, никогда не отправляется в Pyrus
    # (см. раздел AE Этапа E).
    review = AnalysisReview(
        result_id=result.id,
        rating=rating_enum,
        comment=comment or None,
        reviewed_by=user.username,
        created_at=datetime.datetime.now(tz=datetime.UTC),
    )
    db.add(review)
    db.commit()
    return RedirectResponse("/reviews", status_code=303)
