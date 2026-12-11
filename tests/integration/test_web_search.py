import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.models.search_document import TaskSearchDocument
from app.db.models.task import PyrusTask
from app.services.search_query import SearchFilters, search_tasks

# form_id, которого точно нет среди реально синхронизированных задач (form_id=900002
# в dev БД) — тесты работают внутри SAVEPOINT-транзакции, которая видит уже
# закоммиченные реальные 231 задачи, поэтому изоляция синтетических данных
# нужна не только от других тестов, но и от реальных данных. Каждый вызов
# search_tasks() в этом файле обязан передавать form_id=_TEST_FORM_ID.
_TEST_FORM_ID = 999999


def _make_doc(
    db: Session,
    *,
    pyrus_task_id: int,
    text_content: str,
    title: str | None = None,
    priority: str | None = None,
    status: str | None = None,
    has_analysis: bool = False,
    confidence: float | None = None,
    modified_days_ago: int = 0,
) -> TaskSearchDocument:
    now = datetime.datetime.now(tz=datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=pyrus_task_id,
        form_id=_TEST_FORM_ID,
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
        form_id=_TEST_FORM_ID,
        is_archived=False,
        create_date=now,
        last_modified_date=now - datetime.timedelta(days=modified_days_ago),
        current_step=1,
        title=title or text_content[:50],
        text_content=text_content,
        has_analysis=has_analysis,
        analysis_job_status="succeeded" if has_analysis else None,
        analysis_is_stale=False,
        request_type=None,
        category=None,
        priority=priority,
        status=status,
        risk_flags=[],
        data_sufficient=None,
        confidence=confidence,
        indexed_at=now,
    )
    db.add(doc)
    db.flush()
    db.execute(
        text(
            "UPDATE task_search_documents SET search_vector = "
            "to_tsvector('russian', :t) || to_tsvector('simple', :t) WHERE id = :id"
        ),
        {"t": text_content, "id": doc.id},
    )
    db.commit()
    return doc


def _filters(**kwargs: object) -> SearchFilters:
    kwargs.setdefault("form_id", _TEST_FORM_ID)
    return SearchFilters(**kwargs)  # type: ignore[arg-type]


def test_search_by_exact_numeric_id_ignores_morphology(db_session: Session) -> None:
    _make_doc(db_session, pyrus_task_id=555001, text_content="проблема с сервером")
    _make_doc(db_session, pyrus_task_id=555002, text_content="другая задача")

    page = search_tasks(db_session, _filters(q="555001"))
    assert page.total == 1
    assert page.items[0].pyrus_task_id == 555001


def test_search_russian_word_matches_inflected_forms(db_session: Session) -> None:
    """FTS russian config должен находить 'проблемы' по запросу 'проблема' (стемминг)."""
    _make_doc(db_session, pyrus_task_id=555003, text_content="возникли проблемы с VPN подключением")

    page = search_tasks(db_session, _filters(q="проблема"))
    assert page.total == 1
    assert page.items[0].pyrus_task_id == 555003


def test_search_finds_latin_acronym_exactly(db_session: Session) -> None:
    _make_doc(db_session, pyrus_task_id=555004, text_content="не работает VPN на ноутбуке")
    _make_doc(db_session, pyrus_task_id=555005, text_content="не работает принтер")

    page = search_tasks(db_session, _filters(q="VPN"))
    assert page.total == 1
    assert page.items[0].pyrus_task_id == 555004


def test_search_no_query_returns_all_with_filters_only(db_session: Session) -> None:
    _make_doc(db_session, pyrus_task_id=555006, text_content="a", priority="high")
    _make_doc(db_session, pyrus_task_id=555007, text_content="b", priority="low")

    page = search_tasks(db_session, _filters(priority="high"))
    assert page.total == 1
    assert page.items[0].pyrus_task_id == 555006


def test_search_pagination_respects_limit_and_offset(db_session: Session) -> None:
    for i in range(5):
        _make_doc(db_session, pyrus_task_id=555100 + i, text_content=f"пагинация тест {i}")

    page1 = search_tasks(db_session, _filters(q="пагинация", limit=2, offset=0))
    assert len(page1.items) == 2
    assert page1.total == 5
    assert page1.has_more is True

    page2 = search_tasks(db_session, _filters(q="пагинация", limit=2, offset=4))
    assert len(page2.items) == 1
    assert page2.has_more is False


def test_search_limit_is_clamped_to_max(db_session: Session) -> None:
    from app.services.search_query import MAX_LIMIT

    page = search_tasks(db_session, _filters(limit=99999))
    assert page.limit == MAX_LIMIT


def test_snippet_html_never_contains_raw_script_tag(db_session: Session) -> None:
    """PostgreSQL ts_headline распознаёт '<script>' как HTML-тег и убирает его из
    сниппета (стандартный parser). Дополнительно (см. tests/unit/test_search_snippet.py)
    отдельно проверяется, что _render_snippet() экранирует произвольный текст,
    а не полагается только на это поведение Postgres."""
    _make_doc(
        db_session,
        pyrus_task_id=555200,
        text_content="уникальнаяфразатеста999 <script>alert(1)</script> рядом со совпадением",
    )
    page = search_tasks(db_session, _filters(q="уникальнаяфразатеста999"))
    assert page.total == 1
    snippet = str(page.items[0].snippet_html)
    assert "<script>" not in snippet
    assert "<mark>" in snippet


def test_coverage_counts_only_non_analysis_filters(db_session: Session) -> None:
    _make_doc(db_session, pyrus_task_id=555300, text_content="учёт покрытия теста", has_analysis=True)
    _make_doc(db_session, pyrus_task_id=555301, text_content="учёт покрытия теста", has_analysis=False)

    page = search_tasks(db_session, _filters(q="покрытия"))
    assert page.coverage.matched == 2
    assert page.coverage.analyzed == 1
    assert page.coverage.percent == 50.0
