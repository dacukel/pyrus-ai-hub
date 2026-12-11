"""Построение запросов /search и /api/v1/search поверх task_search_documents.

Один документ на задачу — без N+1 и без полного чтения всех задач в Python
(см. docs/ARCHITECTURE.md, раздел AQ мастер-промпта Этапа E). Числовой запрос
трактуется как точный pyrus_task_id (не зависит от морфологии), иначе —
полнотекстовый поиск (russian ⊕ simple tsvector, см. app.services.search_index).
"""

import dataclasses
import datetime
import html

from markupsafe import Markup
from sqlalchemy import ColumnElement, Select, case, func, select
from sqlalchemy.orm import Session

from app.db.models.search_document import TaskSearchDocument
from app.db.models.source import PyrusSource

MAX_LIMIT = 100
DEFAULT_LIMIT = 20

VALID_SORTS = frozenset({"relevance", "newest", "oldest", "priority", "confidence"})

_SNIPPET_START = ""
_SNIPPET_STOP = ""
_HEADLINE_OPTIONS = (
    f"MaxFragments=1,MaxWords=35,MinWords=15,StartSel={_SNIPPET_START},StopSel={_SNIPPET_STOP}"
)


@dataclasses.dataclass
class SearchFilters:
    q: str | None = None
    source_id: int | None = None
    form_id: int | None = None
    created_from: datetime.datetime | None = None
    created_to: datetime.datetime | None = None
    modified_from: datetime.datetime | None = None
    modified_to: datetime.datetime | None = None
    request_type: str | None = None
    category: str | None = None
    priority: str | None = None
    status: str | None = None
    risk_flag: str | None = None
    data_sufficient: bool | None = None
    has_analysis: bool | None = None
    analysis_status: str | None = None
    analysis_stale: bool | None = None
    confidence_min: float | None = None
    confidence_max: float | None = None
    # Раздел G3B-7: фактическое Pyrus-состояние (is_closed), НЕ AI-статус
    # (тот — filters.status, из AnalysisResult). "Покажи только нерешённые
    # задачи" должно фильтровать по этому полю: is_archived=False.
    is_archived: bool | None = None
    chat_visible_only: bool = False
    limit: int = DEFAULT_LIMIT
    offset: int = 0
    sort: str = "relevance"


@dataclasses.dataclass
class SearchResultItem:
    task_id: int
    pyrus_task_id: int
    title: str | None
    source_id: int | None
    source_name: str | None
    create_date: datetime.datetime | None
    last_modified_date: datetime.datetime | None
    current_step: int | None
    is_archived: bool
    request_type: str | None
    category: str | None
    priority: str | None
    status: str | None
    confidence: float | None
    data_sufficient: bool | None
    analysis_job_status: str | None
    has_analysis: bool
    analysis_is_stale: bool
    snippet_html: Markup | None


@dataclasses.dataclass
class CoverageStats:
    matched: int
    analyzed: int
    percent: float


@dataclasses.dataclass
class SearchResultPage:
    items: list[SearchResultItem]
    total: int
    limit: int
    offset: int
    has_more: bool
    coverage: CoverageStats


def _build_tsquery(q: str) -> ColumnElement[bool]:
    return func.websearch_to_tsquery("russian", q).op("||")(
        func.websearch_to_tsquery("simple", q)
    )


def _numeric_id(q: str | None) -> int | None:
    stripped = (q or "").strip()
    return int(stripped) if stripped.isdigit() else None


def apply_base_filters(query: Select, filters: SearchFilters) -> Select:
    doc = TaskSearchDocument
    if filters.source_id is not None:
        query = query.where(doc.primary_source_id == filters.source_id)
    if filters.form_id is not None:
        query = query.where(doc.form_id == filters.form_id)
    if filters.created_from is not None:
        query = query.where(doc.create_date >= filters.created_from)
    if filters.created_to is not None:
        query = query.where(doc.create_date <= filters.created_to)
    if filters.modified_from is not None:
        query = query.where(doc.last_modified_date >= filters.modified_from)
    if filters.modified_to is not None:
        query = query.where(doc.last_modified_date <= filters.modified_to)
    if filters.request_type is not None:
        query = query.where(doc.request_type == filters.request_type)
    if filters.category is not None:
        query = query.where(doc.category == filters.category)
    if filters.priority is not None:
        query = query.where(doc.priority == filters.priority)
    if filters.status is not None:
        query = query.where(doc.status == filters.status)
    if filters.is_archived is not None:
        query = query.where(doc.is_archived == filters.is_archived)
    if filters.risk_flag is not None:
        # ARRAY.Comparator.any() принимает скаляр (документированное поведение
        # SQLAlchemy: "value = ANY(array_column)") — сигнатура stub'ов mypy уже
        # для этого случая, ложное срабатывание.
        query = query.where(doc.risk_flags.any(filters.risk_flag))  # type: ignore[arg-type]
    if filters.chat_visible_only:
        query = query.where(
            doc.primary_source_id.in_(select(PyrusSource.id).where(PyrusSource.chat_visible.is_(True)))
        )

    numeric_id = _numeric_id(filters.q)
    if numeric_id is not None:
        query = query.where(doc.pyrus_task_id == numeric_id)
    elif filters.q and filters.q.strip():
        tsquery = _build_tsquery(filters.q.strip())
        query = query.where(doc.search_vector.op("@@")(tsquery))
    return query


def apply_analysis_filters(query: Select, filters: SearchFilters) -> Select:
    doc = TaskSearchDocument
    if filters.has_analysis is not None:
        query = query.where(doc.has_analysis.is_(filters.has_analysis))
    if filters.analysis_status is not None:
        query = query.where(doc.analysis_job_status == filters.analysis_status)
    if filters.analysis_stale is not None:
        query = query.where(doc.analysis_is_stale.is_(filters.analysis_stale))
    if filters.data_sufficient is not None:
        query = query.where(doc.data_sufficient.is_(filters.data_sufficient))
    if filters.confidence_min is not None:
        query = query.where(doc.confidence >= filters.confidence_min)
    if filters.confidence_max is not None:
        query = query.where(doc.confidence <= filters.confidence_max)
    return query


def compute_coverage(db: Session, filters: SearchFilters) -> CoverageStats:
    """Покрытие по не-аналитическим фильтрам: "из скольких задач,
    подходящих под выбранный фильтр/период, есть ИИ-анализ"."""
    doc = TaskSearchDocument
    base = apply_base_filters(select(doc.id), filters)
    matched = db.execute(select(func.count()).select_from(base.subquery())).scalar_one()
    analyzed_q = base.where(doc.has_analysis.is_(True))
    analyzed = db.execute(select(func.count()).select_from(analyzed_q.subquery())).scalar_one()
    percent = round(analyzed / matched * 100, 1) if matched else 0.0
    return CoverageStats(matched=matched, analyzed=analyzed, percent=percent)


def _render_snippet(raw: str | None) -> Markup | None:
    if not raw:
        return None
    escaped = html.escape(raw)
    escaped = escaped.replace(_SNIPPET_START, "<mark>").replace(_SNIPPET_STOP, "</mark>")
    return Markup(escaped)  # noqa: S704 - экранировано вручную выше, кроме собственных тегов


def search_tasks(db: Session, filters: SearchFilters) -> SearchResultPage:
    doc = TaskSearchDocument
    limit = max(1, min(filters.limit, MAX_LIMIT))
    offset = max(0, filters.offset)
    sort = filters.sort if filters.sort in VALID_SORTS else "relevance"

    coverage = compute_coverage(db, filters)

    base_query = apply_base_filters(select(doc), filters)
    base_query = apply_analysis_filters(base_query, filters)

    total = db.execute(select(func.count()).select_from(base_query.subquery())).scalar_one()

    numeric_id = _numeric_id(filters.q)
    has_text_query = numeric_id is None and bool(filters.q and filters.q.strip())

    listing_query = base_query
    rank_label = None
    snippet_label = None
    if has_text_query:
        tsquery = _build_tsquery(filters.q.strip())  # type: ignore[union-attr]
        rank_expr = func.ts_rank_cd(doc.search_vector, tsquery)
        snippet_expr = func.ts_headline("russian", doc.text_content, tsquery, _HEADLINE_OPTIONS)
        listing_query = listing_query.add_columns(
            rank_expr.label("rank"), snippet_expr.label("snippet")
        )
        rank_label = "rank"
        snippet_label = "snippet"

    if sort == "relevance" and rank_label:
        listing_query = listing_query.order_by(
            listing_query.selected_columns["rank"].desc(), doc.last_modified_date.desc()
        )
    elif sort == "oldest":
        listing_query = listing_query.order_by(doc.last_modified_date.asc().nulls_last())
    elif sort == "confidence":
        listing_query = listing_query.order_by(doc.confidence.desc().nulls_last())
    elif sort == "priority":
        priority_rank = case(
            (doc.priority == "critical", 0),
            (doc.priority == "high", 1),
            (doc.priority == "normal", 2),
            (doc.priority == "low", 3),
            else_=4,
        )
        listing_query = listing_query.order_by(priority_rank.asc(), doc.last_modified_date.desc())
    else:
        listing_query = listing_query.order_by(doc.last_modified_date.desc().nulls_last())

    listing_query = listing_query.limit(limit).offset(offset)
    rows = db.execute(listing_query).all()

    source_ids = {row[0].primary_source_id for row in rows if row[0].primary_source_id is not None}
    source_names: dict[int, str] = {}
    if source_ids:
        source_rows = db.execute(
            select(PyrusSource.id, PyrusSource.name).where(PyrusSource.id.in_(source_ids))
        ).all()
        source_names = {row.id: row.name for row in source_rows}

    items: list[SearchResultItem] = []
    for row in rows:
        document = row[0]
        raw_snippet = getattr(row, snippet_label) if snippet_label else None
        snippet_html = _render_snippet(raw_snippet)
        if snippet_html is None and document.text_content:
            snippet_html = Markup(html.escape(document.text_content[:200]))
        items.append(
            SearchResultItem(
                task_id=document.task_id,
                pyrus_task_id=document.pyrus_task_id,
                title=document.title,
                source_id=document.primary_source_id,
                source_name=source_names.get(document.primary_source_id or -1),
                create_date=document.create_date,
                last_modified_date=document.last_modified_date,
                current_step=document.current_step,
                is_archived=document.is_archived,
                request_type=document.request_type,
                category=document.category,
                priority=document.priority,
                status=document.status,
                confidence=document.confidence,
                data_sufficient=document.data_sufficient,
                analysis_job_status=document.analysis_job_status,
                has_analysis=document.has_analysis,
                analysis_is_stale=document.analysis_is_stale,
                snippet_html=snippet_html,
            )
        )

    return SearchResultPage(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
        has_more=offset + len(items) < total,
        coverage=coverage,
    )


def export_rows(db: Session, filters: SearchFilters, max_rows: int) -> list[dict]:
    """Для CSV/XLSX/JSON-экспорта — не ограничено MAX_LIMIT (это лимит API-страницы),
    но ограничено max_rows (см. app.core.config.Settings.export_max_rows)."""
    doc = TaskSearchDocument
    query = apply_base_filters(select(doc), filters)
    query = apply_analysis_filters(query, filters)
    query = query.order_by(doc.last_modified_date.desc().nulls_last()).limit(max_rows)

    documents = db.execute(query).scalars().all()
    source_ids = {d.primary_source_id for d in documents if d.primary_source_id is not None}
    source_names: dict[int, str] = {}
    if source_ids:
        source_rows = db.execute(
            select(PyrusSource.id, PyrusSource.name).where(PyrusSource.id.in_(source_ids))
        ).all()
        source_names = {row.id: row.name for row in source_rows}

    rows = []
    for d in documents:
        rows.append(
            {
                "task_id": d.pyrus_task_id,
                "source": source_names.get(d.primary_source_id or -1, ""),
                "created_at": d.create_date,
                "modified_at": d.last_modified_date,
                "pyrus_step": d.current_step,
                "summary": (d.title or "")[:300],
                "request_type": d.request_type,
                "category": d.category,
                "priority": d.priority,
                "status": d.status,
                "confidence": d.confidence,
                "data_sufficient": d.data_sufficient,
                "analysis_status": d.analysis_job_status,
            }
        )
    return rows
