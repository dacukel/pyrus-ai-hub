"""Этап G5C, раздел 21: минимальная административная консоль — НЕ основной
интерфейс владельца (это ChatGPT v2/MCP v2, раздел 21 п.1-2). Web UI нужен
для: проверки catalog mappings, разрешения конфликтов контрагентов,
просмотра качества данных, executive-сводки для директора. Без большой
дизайн-системы — переиспользует существующие templates/base.html и
CSS (раздел 21: "Не строй большую дизайнерскую систему")."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency
from app.core.config import Settings, get_settings
from app.db.models.user import User
from app.services.canonical.catalog_mappings import (
    MappingReviewError,
    approve_mapping,
    list_mapping_reviews,
    reject_mapping,
)
from app.services.canonical.counterparty_matching import (
    CounterpartyReviewError,
    resolve_counterparty_conflict,
)
from app.services.canonical.executive import get_executive_overview
from app.services.canonical.financial_table_audit import audit_financial_tables
from app.services.canonical.financial_table_mappings import (
    FinancialTableMappingError,
    list_financial_table_mappings,
    review_financial_table_mapping,
)
from app.services.canonical.lineage import LineageError, get_fact_lineage
from app.services.canonical.marts import get_counterparties_overview, get_data_quality_overview
from app.tasks.canonical_tasks import refresh_canonical_facts_for_source
from app.web.csrf import generate_csrf_token, verify_csrf_token
from app.web.deps import require_web_user
from app.web.templates import templates

router = APIRouter(tags=["web-g5"])


@router.get("/executive")
def executive_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
) -> Any:
    overview = get_executive_overview(db)
    return templates.TemplateResponse(
        request, "g5_executive.html",
        {"current_user": user, "active_nav": "executive", "overview": overview},
    )


@router.get("/mappings/review")
def mappings_review_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    status: str = "pending_review",
) -> Any:
    mappings = list_mapping_reviews(db, status=status)
    csrf_token = generate_csrf_token(settings.session_secret, "web-session")
    return templates.TemplateResponse(
        request, "g5_mappings_review.html",
        {
            "current_user": user, "active_nav": "mappings_review", "mappings": mappings,
            "status": status, "csrf_token": csrf_token,
            "statuses": ("pending_review", "verified", "probable", "ambiguous", "incorrect"),
        },
    )


@router.post("/mappings/review/{mapping_id}/approve")
def mappings_review_approve(
    mapping_id: int,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    column: Annotated[int, Form()],
    comment: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
) -> Any:
    if not verify_csrf_token(settings.session_secret, "web-session", csrf_token):
        return RedirectResponse("/mappings/review", status_code=303)
    try:
        mapping = approve_mapping(
            db, mapping_id=mapping_id, canonical_value_column=column,
            reviewed_by=user.username, comment=comment or None,
        )
        db.commit()
        # Раздел G5C/22: диспатчим асинхронно (Celery) — живой замер показал
        # 104с на источник с 6614 задачами, что превышает типичный таймаут
        # веб-запроса; не блокируем HTTP-ответ.
        refresh_canonical_facts_for_source.delay(mapping.source_id)
    except MappingReviewError:
        db.rollback()
    return RedirectResponse("/mappings/review", status_code=303)


@router.post("/mappings/review/{mapping_id}/reject")
def mappings_review_reject(
    mapping_id: int,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    new_status: Annotated[str, Form()],
    comment: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
) -> Any:
    if not verify_csrf_token(settings.session_secret, "web-session", csrf_token):
        return RedirectResponse("/mappings/review", status_code=303)
    try:
        mapping = reject_mapping(
            db, mapping_id=mapping_id, status=new_status,
            reviewed_by=user.username, comment=comment or None,
        )
        db.commit()
        refresh_canonical_facts_for_source.delay(mapping.source_id)
    except MappingReviewError:
        db.rollback()
    return RedirectResponse("/mappings/review", status_code=303)


@router.get("/counterparties")
def counterparties_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    match_status: str | None = None,
) -> Any:
    from sqlalchemy import text

    conditions = ["1=1"]
    params: dict[str, Any] = {}
    if match_status:
        conditions.append("match_status = :match_status")
        params["match_status"] = match_status
    rows = db.execute(
        text(
            f"SELECT id, inn, kpp, raw_name, canonical_name, match_status, occurrences "
            f"FROM counterparties WHERE {' AND '.join(conditions)} ORDER BY occurrences DESC LIMIT 200"
        ),
        params,
    ).mappings().all()
    return templates.TemplateResponse(
        request, "g5_counterparties.html",
        {
            "current_user": user, "active_nav": "counterparties",
            "summary": get_counterparties_overview(db), "items": rows, "match_status": match_status,
        },
    )


@router.get("/counterparties/review")
def counterparties_review_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Any:
    from sqlalchemy import text

    conflicts = db.execute(
        text(
            "SELECT id, inn, kpp, raw_name, canonical_name, match_status, occurrences "
            "FROM counterparties WHERE match_status IN ('conflict','ambiguous') ORDER BY occurrences DESC LIMIT 200"
        )
    ).mappings().all()
    aliases_by_cp: dict[int, list] = {}
    if conflicts:
        cp_ids = [c["id"] for c in conflicts]
        alias_rows = db.execute(
            text(
                "SELECT counterparty_id, source_name, normalized_name, occurrences "
                "FROM counterparty_aliases WHERE counterparty_id = ANY(:ids) ORDER BY occurrences DESC"
            ),
            {"ids": cp_ids},
        ).mappings().all()
        for a in alias_rows:
            aliases_by_cp.setdefault(a["counterparty_id"], []).append(a)

    csrf_token = generate_csrf_token(settings.session_secret, "web-session")
    return templates.TemplateResponse(
        request, "g5_counterparties_review.html",
        {
            "current_user": user, "active_nav": "counterparties_review",
            "conflicts": conflicts, "aliases_by_cp": aliases_by_cp, "csrf_token": csrf_token,
        },
    )


@router.post("/counterparties/review/{counterparty_id}/resolve")
def counterparties_review_resolve(
    counterparty_id: int,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    resolution: Annotated[str, Form()],
    comment: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
) -> Any:
    if not verify_csrf_token(settings.session_secret, "web-session", csrf_token):
        return RedirectResponse("/counterparties/review", status_code=303)
    try:
        resolve_counterparty_conflict(
            db, counterparty_id=counterparty_id, resolution=resolution,
            reviewed_by=user.username, comment=comment or None,
        )
        db.commit()
    except CounterpartyReviewError:
        db.rollback()
    return RedirectResponse("/counterparties/review", status_code=303)


@router.get("/data-quality")
def data_quality_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
) -> Any:
    overview = get_data_quality_overview(db)
    return templates.TemplateResponse(
        request, "g5_data_quality.html",
        {"current_user": user, "active_nav": "data_quality", "overview": overview},
    )


@router.get("/lineage/{entity_type}/{entity_id}")
def lineage_page(
    entity_type: str,
    entity_id: int,
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
) -> Any:
    try:
        lineage = get_fact_lineage(db, entity_type=entity_type, entity_id=entity_id)
        error = None
    except LineageError as exc:
        lineage = None
        error = str(exc)
    return templates.TemplateResponse(
        request, "g5_lineage.html",
        {
            "current_user": user, "active_nav": "lineage", "lineage": lineage, "error": error,
            "entity_type": entity_type, "entity_id": entity_id,
        },
    )


@router.get("/financial-mappings")
def financial_mappings_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    status: str | None = None,
) -> Any:
    mappings = list_financial_table_mappings(db, status=status)
    return templates.TemplateResponse(
        request, "g5_financial_mappings.html",
        {
            "current_user": user, "active_nav": "financial_mappings", "mappings": mappings,
            "status": status,
            "statuses": ("pending_review", "verified", "probable", "ambiguous", "not_applicable", "rejected"),
        },
    )


@router.get("/financial-mappings/review")
def financial_mappings_review_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Any:
    mappings = list_financial_table_mappings(db, status="pending_review")
    csrf_token = generate_csrf_token(settings.session_secret, "web-session")
    return templates.TemplateResponse(
        request, "g5_financial_mappings_review.html",
        {"current_user": user, "active_nav": "financial_mappings_review", "mappings": mappings, "csrf_token": csrf_token},
    )


@router.post("/financial-mappings/audit")
def financial_mappings_audit_run(
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    csrf_token: Annotated[str, Form()] = "",
) -> Any:
    """Раздел 8: перезапускает read-only аудит document_tables — обновляет
    evidence/table_count у существующих mappings, создаёт новые для новых
    table_signature. НЕ трогает review_status уже проверенных."""
    if not verify_csrf_token(settings.session_secret, "web-session", csrf_token):
        return RedirectResponse("/financial-mappings", status_code=303)
    audit_financial_tables(db)
    db.commit()
    return RedirectResponse("/financial-mappings", status_code=303)


@router.get("/financial-mappings/{mapping_id}")
def financial_mapping_detail_page(
    mapping_id: int,
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Any:
    from app.db.models.canonical import FinancialTableMapping

    mapping = db.get(FinancialTableMapping, mapping_id)
    csrf_token = generate_csrf_token(settings.session_secret, "web-session")
    return templates.TemplateResponse(
        request, "g5_financial_mapping_detail.html",
        {"current_user": user, "active_nav": "financial_mappings", "mapping": mapping, "csrf_token": csrf_token},
    )


@router.post("/financial-mappings/{mapping_id}/review")
def financial_mapping_review_submit(
    mapping_id: int,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    status: Annotated[str, Form()],
    amount_column: Annotated[int | None, Form()] = None,
    currency_column: Annotated[int | None, Form()] = None,
    counterparty_column: Annotated[int | None, Form()] = None,
    legal_entity_column: Annotated[int | None, Form()] = None,
    document_number_column: Annotated[int | None, Form()] = None,
    document_date_column: Annotated[int | None, Form()] = None,
    comment: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
) -> Any:
    """Раздел 11: только verified разрешает confirmed financial facts
    (раздел 7/10). Пересчёт затронутых documents/facts — раздел 11:
    "пересчитать только затронутые" — честный пробел: document_cell-
    источник финансовых фактов ещё не строится (раздел G5C/7 comment),
    поэтому пересчитывать пока нечего; при появлении такого пайплайна
    здесь нужно вызвать targeted recompute, не полный backfill."""
    if not verify_csrf_token(settings.session_secret, "web-session", csrf_token):
        return RedirectResponse(f"/financial-mappings/{mapping_id}", status_code=303)
    try:
        review_financial_table_mapping(
            db, mapping_id=mapping_id, status=status, reviewed_by=user.username, comment=comment or None,
            amount_column=amount_column, currency_column=currency_column,
            counterparty_column=counterparty_column, legal_entity_column=legal_entity_column,
            document_number_column=document_number_column, document_date_column=document_date_column,
        )
        db.commit()
    except FinancialTableMappingError:
        db.rollback()
    return RedirectResponse(f"/financial-mappings/{mapping_id}", status_code=303)
