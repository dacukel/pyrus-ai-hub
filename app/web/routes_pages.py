import datetime
from collections.abc import Sequence
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency
from app.core.config import Settings, get_settings
from app.db.models.analysis import AnalysisJob
from app.db.models.audit import AuditLog
from app.db.models.document import (
    Document,
    DocumentAccessPolicy,
    DocumentExtraction,
    DocumentFragment,
    DocumentSyncRun,
    DocumentTable,
    DocumentVersion,
    KnowledgeArticle,
    KnowledgeSection,
)
from app.db.models.field_mapping import FieldMapping
from app.db.models.source import PyrusSource
from app.db.models.sync import SyncRun
from app.db.models.task import PyrusTask, PyrusTaskSource
from app.db.models.user import User
from app.services.dashboard import get_dashboard_data
from app.web.csrf import generate_csrf_token, verify_csrf_token
from app.web.deps import require_web_user
from app.web.request_context import get_redis
from app.web.templates import templates

router = APIRouter(tags=["web-pages"])


def _audit(db: Session, actor: str, action: str, entity_type: str, entity_id: str | None, details: dict) -> None:
    db.add(
        AuditLog(
            actor=actor,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            details_json=details,
            created_at=datetime.datetime.now(tz=datetime.UTC),
        )
    )
    db.commit()


@router.get("/")
def dashboard(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    redis_client: Annotated[Any, Depends(get_redis)],
) -> Any:
    data = get_dashboard_data(db, redis_client)
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {"current_user": user, "active_nav": "dashboard", **data},
    )


@router.get("/sources")
def sources_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Any:
    sources = db.execute(select(PyrusSource).order_by(PyrusSource.name)).scalars().all()
    counts: dict[int, int] = {}
    for source_id, _ in db.execute(select(PyrusTaskSource.source_id, PyrusTaskSource.id)).all():
        counts[source_id] = counts.get(source_id, 0) + 1
    last_sync_by_source: dict[int, SyncRun] = {}
    for run in db.execute(select(SyncRun).order_by(SyncRun.started_at.desc())).scalars().all():
        last_sync_by_source.setdefault(run.source_id, run)

    # Раздел G3B-15 Этапа G3: safe storage status на странице администратора
    # — только счётчики, не значения полей ("не показывай значения
    # чувствительных полей на общей странице").
    encrypted_counts: dict[int, int] = {}
    plaintext_sensitive_counts: dict[int, int] = {}
    for source_id, encrypted, cnt in db.execute(
        select(
            PyrusTaskSource.source_id,
            PyrusTask.encrypted_raw_payload.is_not(None),
            func.count(),
        )
        .join(PyrusTask, PyrusTask.id == PyrusTaskSource.task_id)
        .group_by(PyrusTaskSource.source_id, PyrusTask.encrypted_raw_payload.is_not(None))
    ).all():
        if encrypted:
            encrypted_counts[source_id] = cnt
        else:
            plaintext_sensitive_counts[source_id] = cnt

    field_mapping_counts: dict[int, int] = {}
    for source_id, cnt in db.execute(
        select(FieldMapping.source_id, func.count()).group_by(FieldMapping.source_id)
    ).all():
        field_mapping_counts[source_id] = cnt

    csrf_token = generate_csrf_token(settings.session_secret, "web-session")
    return templates.TemplateResponse(
        request,
        "sources.html",
        {
            "current_user": user,
            "active_nav": "sources",
            "sources": sources,
            "task_counts": counts,
            "last_sync_by_source": last_sync_by_source,
            "encrypted_counts": encrypted_counts,
            "plaintext_sensitive_counts": plaintext_sensitive_counts,
            "field_mapping_counts": field_mapping_counts,
            "csrf_token": csrf_token,
        },
    )


@router.post("/sources/{source_id}/toggle")
def toggle_source(
    source_id: int,
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    field: Annotated[str, Form()],
    value: Annotated[str, Form()],
    csrf_token: Annotated[str, Form()],
) -> Any:
    if not verify_csrf_token(settings.session_secret, "web-session", csrf_token):
        return RedirectResponse("/sources", status_code=303)

    source = db.get(PyrusSource, source_id)
    if source is None:
        return RedirectResponse("/sources", status_code=303)

    bool_value = value == "true"
    old_value = None
    if field == "chat_visible":
        old_value = source.chat_visible
        source.chat_visible = bool_value
    elif field == "enabled":
        # Явное локальное решение администратора. НЕ запускает синхронизацию
        # автоматически (см. раздел AB Этапа E) — это отдельное действие.
        old_value = source.enabled
        source.enabled = bool_value
    else:
        return RedirectResponse("/sources", status_code=303)

    db.commit()
    _audit(
        db,
        user.username,
        "source_setting_changed",
        "pyrus_source",
        str(source_id),
        {"field": field, "old_value": old_value, "new_value": bool_value},
    )
    return RedirectResponse("/sources", status_code=303)


@router.get("/syncs")
def syncs_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
) -> Any:
    runs = db.execute(select(SyncRun).order_by(SyncRun.id.desc()).limit(100)).scalars().all()
    sources = {s.id: s.name for s in db.execute(select(PyrusSource)).scalars().all()}
    return templates.TemplateResponse(
        request,
        "syncs.html",
        {"current_user": user, "active_nav": "syncs", "runs": runs, "sources": sources},
    )


@router.get("/syncs/{run_id}")
def sync_detail_page(
    run_id: int,
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
) -> Any:
    run = db.get(SyncRun, run_id)
    if run is None:
        return templates.TemplateResponse(
            request, "error.html", {"current_user": user, "status_code": 404, "message": "Запуск синхронизации не найден"}, status_code=404
        )
    source = db.get(PyrusSource, run.source_id)
    return templates.TemplateResponse(
        request,
        "sync_detail.html",
        {"current_user": user, "active_nav": "syncs", "run": run, "source": source},
    )


@router.get("/audit")
def audit_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    limit: int = 100,
) -> Any:
    entries = db.execute(
        select(AuditLog).order_by(AuditLog.id.desc()).limit(min(limit, 500))
    ).scalars().all()
    return templates.TemplateResponse(
        request, "audit.html", {"current_user": user, "active_nav": "audit", "entries": entries}
    )


@router.get("/settings")
def settings_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Any:
    from app.services.dashboard import get_chatgpt_integration_status

    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "current_user": user,
            "active_nav": "settings",
            "app_env": settings.app_env,
            "session_cookie_secure": settings.session_cookie_secure,
            "read_only_mode": settings.read_only_mode,
            "enable_writeback": settings.enable_writeback,
            "enable_batch": settings.enable_batch,
            "enable_embeddings": settings.enable_embeddings,
            "enable_gpt_action": settings.enable_gpt_action,
            "enable_mcp": settings.enable_mcp,
            "enable_webhook": settings.enable_webhook,
            "integration_api_key_configured": bool(
                settings.integration_api_key and settings.integration_api_key != "replace_me"
            ),
            "mcp_internal_token_configured": bool(
                settings.mcp_internal_token and settings.mcp_internal_token != "replace_me"
            ),
            "chatgpt_integration": get_chatgpt_integration_status(db),
        },
    )


@router.get("/analysis-jobs")
def analysis_jobs_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    status: str | None = None,
    limit: int = 100,
) -> Any:
    query = select(AnalysisJob).order_by(AnalysisJob.id.desc()).limit(min(limit, 300))
    if status:
        query = query.where(AnalysisJob.status == status)
    jobs = db.execute(query).scalars().all()
    task_ids = {job.task_id for job in jobs}
    tasks = {}
    if task_ids:
        tasks = {
            t.id: t
            for t in db.execute(select(PyrusTask).where(PyrusTask.id.in_(task_ids))).scalars().all()
        }
    return templates.TemplateResponse(
        request,
        "analysis_jobs.html",
        {
            "current_user": user,
            "active_nav": "analysis_jobs",
            "jobs": jobs,
            "tasks": tasks,
            "status_filter": status,
        },
    )


# --- Продолжение Этапа G4, раздел 19/20: документный admin-контур. НЕ
# показывает расшифрованное содержимое и не выдаёт публичный download URL —
# только метаданные, безопасные текстовые фрагменты (уже в БД как plaintext
# структурный экстракт, не бинарник) и агрегаты. Полноценный
# authenticated+audited decrypt-on-demand просмотр (раздел 20) НЕ реализован
# в этом проходе — честный пробел, отмечен в финальном отчёте Этапа G4.

@router.get("/documents")
def documents_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    status_filter: str | None = None,
    sensitivity_filter: str | None = None,
    source_id: int | None = None,
    limit: int = 200,
) -> Any:
    query = select(Document).order_by(Document.id.desc()).limit(min(limit, 500))
    if status_filter:
        query = query.where(Document.download_status == status_filter)
    if sensitivity_filter:
        query = query.where(Document.sensitivity == sensitivity_filter)
    if source_id:
        query = query.where(Document.source_id == source_id)
    documents = db.execute(query).scalars().all()

    status_counts: dict[str, int] = {}
    for (status_value,) in db.execute(select(Document.download_status)).all():
        key = status_value.value
        status_counts[key] = status_counts.get(key, 0) + 1

    sources = {s.id: s.name for s in db.execute(select(PyrusSource)).scalars().all()}

    return templates.TemplateResponse(
        request,
        "documents.html",
        {
            "current_user": user,
            "active_nav": "documents",
            "documents": documents,
            "status_counts": status_counts,
            "sources": sources,
            "status_filter": status_filter,
            "sensitivity_filter": sensitivity_filter,
            "source_id_filter": source_id,
        },
    )


@router.get("/documents/{document_id}")
def document_detail_page(
    document_id: int,
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
) -> Any:
    document = db.get(Document, document_id)
    if document is None:
        return templates.TemplateResponse(
            request, "error.html",
            {"current_user": user, "status_code": 404, "message": "Документ не найден"}, status_code=404,
        )
    source = db.get(PyrusSource, document.source_id) if document.source_id else None
    version = db.execute(
        select(DocumentVersion).where(DocumentVersion.document_id == document.id)
    ).scalar_one_or_none()
    extraction = None
    fragments: Sequence[DocumentFragment] = []
    tables: Sequence[DocumentTable] = []
    if version is not None:
        extraction = db.execute(
            select(DocumentExtraction).where(DocumentExtraction.document_version_id == version.id)
        ).scalar_one_or_none()
        fragments = db.execute(
            select(DocumentFragment)
            .where(DocumentFragment.document_version_id == version.id)
            .order_by(DocumentFragment.sequence)
            .limit(20)
        ).scalars().all()
        tables = db.execute(
            select(DocumentTable).where(DocumentTable.document_version_id == version.id)
        ).scalars().all()
    return templates.TemplateResponse(
        request,
        "document_detail.html",
        {
            "current_user": user,
            "active_nav": "documents",
            "document": document,
            "source": source,
            "version": version,
            "extraction": extraction,
            "fragments": fragments,
            "tables": tables,
        },
    )


_INLINE_ACTIVE_CONTENT_MIME_PREFIXES = ("text/html", "image/svg+xml", "application/xhtml+xml")


@router.get("/documents/{document_id}/download")
def document_download(
    document_id: int,
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Any:
    """Продолжение Этапа G4, раздел 20: единственный путь получить бинарное
    содержимое документа — authenticated (require_web_user) + authorized
    (is_admin) + audit + decrypt-on-demand ТОЛЬКО в память (не на диск) +
    Content-Disposition: attachment (не inline) + no-store + без постоянного
    публичного URL (сам маршрут требует активной сессии на каждый запрос)."""
    import io

    from app.services.documents import storage as document_storage

    if not user.is_admin:
        _audit(db, user.username, "document_access_denied", "document", str(document_id), {"reason": "not_admin"})
        raise HTTPException(status_code=403, detail="Скачивание документов доступно только администратору")

    document = db.get(Document, document_id)
    if document is None:
        raise HTTPException(status_code=404, detail="Документ не найден")
    if document.download_status.value not in ("clean", "ready") or not document.storage_key:
        _audit(
            db, user.username, "document_access_denied", "document", str(document_id),
            {"reason": "not_clean_or_missing_binary", "status": document.download_status.value},
        )
        raise HTTPException(status_code=409, detail="Документ ещё не готов к скачиванию (не CLEAN/READY)")

    try:
        plaintext = document_storage.read_decrypted(document.storage_key, quarantined=False, settings=settings)
    except Exception as exc:  # noqa: BLE001 - не раскрываем внутреннюю причину пользователю
        _audit(db, user.username, "document_access_denied", "document", str(document_id), {"reason": "decrypt_failed"})
        raise HTTPException(status_code=500, detail="Не удалось расшифровать документ") from exc

    _audit(db, user.username, "document_accessed", "document", str(document_id), {"action": "download"})

    media_type = document.mime_type_detected or "application/octet-stream"
    if any(media_type.startswith(p) for p in _INLINE_ACTIVE_CONTENT_MIME_PREFIXES):
        # Раздел 20: HTML/SVG никогда не отдаются как active content —
        # Content-Disposition: attachment ниже уже не даёт браузеру
        # рендерить inline, но подменяем MIME на безопасный дополнительно.
        media_type = "application/octet-stream"

    safe_filename = (document.filename or f"document_{document.id}").replace('"', "")
    return StreamingResponse(
        io.BytesIO(plaintext),
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{safe_filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/documents/quarantine")
def documents_quarantine_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
) -> Any:
    documents = db.execute(
        select(Document)
        .where(Document.download_status.in_(["QUARANTINED", "INFECTED", "BLOCKED"]))
        .order_by(Document.id.desc())
        .limit(200)
    ).scalars().all()
    sources = {s.id: s.name for s in db.execute(select(PyrusSource)).scalars().all()}
    return templates.TemplateResponse(
        request,
        "document_quarantine.html",
        {"current_user": user, "active_nav": "documents", "documents": documents, "sources": sources},
    )


@router.get("/documents/errors")
def documents_errors_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
) -> Any:
    documents = db.execute(
        select(Document)
        .where(Document.error.is_not(None))
        .order_by(Document.id.desc())
        .limit(200)
    ).scalars().all()
    sources = {s.id: s.name for s in db.execute(select(PyrusSource)).scalars().all()}
    return templates.TemplateResponse(
        request,
        "document_errors.html",
        {"current_user": user, "active_nav": "documents", "documents": documents, "sources": sources},
    )


@router.get("/documents/storage")
def documents_storage_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Any:
    from app.services.documents.preflight import run_preflight_check

    report = run_preflight_check(db, settings)
    return templates.TemplateResponse(
        request,
        "document_storage.html",
        {"current_user": user, "active_nav": "documents", "report": report},
    )


@router.get("/document-sync-runs")
def document_sync_runs_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
) -> Any:
    runs = db.execute(select(DocumentSyncRun).order_by(DocumentSyncRun.id.desc()).limit(100)).scalars().all()
    return templates.TemplateResponse(
        request,
        "document_sync_runs.html",
        {"current_user": user, "active_nav": "document_sync_runs", "runs": runs},
    )


@router.get("/document-policies")
def document_policies_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
) -> Any:
    policies = db.execute(select(DocumentAccessPolicy).order_by(DocumentAccessPolicy.name)).scalars().all()
    assigned_counts: dict[str, int] = {}
    for policy_name, cnt in db.execute(
        select(Document.access_policy, func.count()).where(Document.access_policy.is_not(None)).group_by(Document.access_policy)
    ).all():
        assigned_counts[policy_name] = cnt
    return templates.TemplateResponse(
        request,
        "document_policies.html",
        {
            "current_user": user,
            "active_nav": "document_policies",
            "policies": policies,
            "assigned_counts": assigned_counts,
        },
    )


@router.get("/knowledge")
def knowledge_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
) -> Any:
    articles = db.execute(select(KnowledgeArticle).order_by(KnowledgeArticle.title)).scalars().all()
    sections = {s.id: s.title for s in db.execute(select(KnowledgeSection)).scalars().all()}
    return templates.TemplateResponse(
        request,
        "knowledge.html",
        {"current_user": user, "active_nav": "knowledge", "articles": articles, "sections": sections},
    )


@router.get("/knowledge/sync-runs")
def knowledge_sync_runs_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
) -> Any:
    events = db.execute(
        select(AuditLog)
        .where(AuditLog.actor == "knowledge_sync")
        .order_by(AuditLog.id.desc())
        .limit(200)
    ).scalars().all()
    return templates.TemplateResponse(
        request,
        "knowledge_sync_runs.html",
        {"current_user": user, "active_nav": "knowledge", "events": events},
    )


@router.get("/knowledge/{article_id}")
def knowledge_detail_page(
    article_id: int,
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
) -> Any:
    article = db.get(KnowledgeArticle, article_id)
    if article is None:
        return templates.TemplateResponse(
            request, "error.html",
            {"current_user": user, "status_code": 404, "message": "Статья не найдена"}, status_code=404,
        )
    section = db.get(KnowledgeSection, article.section_id) if article.section_id else None
    return templates.TemplateResponse(
        request,
        "knowledge_detail.html",
        {"current_user": user, "active_nav": "knowledge", "article": article, "section": section},
    )
