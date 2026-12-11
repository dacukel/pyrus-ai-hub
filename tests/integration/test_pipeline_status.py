"""GATE D, раздел 5/14: видимость документного конвейера.

Ключевые требования, которые легко нарушить:
- ETA считается по ФАКТИЧЕСКОЙ скорости, а не по номиналу расписания;
- при остановленном конвейере ETA должен быть None, а не оптимистичное
  число (деление на ноль или подстановка номинала — обман);
- нереализованные стадии (vision/embeddings/summarization) должны быть
  отличимы от реализованных, но простаивающих.
"""

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.documents.pipeline_status import TERMINAL_STATUSES, get_pipeline_status


def test_returns_totals_and_remaining(db_session: Session) -> None:
    s = get_pipeline_status(db_session)
    assert s["documents_total"] >= 0
    assert s["terminal_status_count"] >= 0
    assert s["remaining"] == s["pending"]
    assert s["coverage_basis"] == "discovered_attachments"
    assert 0 <= s["processed_share_pct"] <= 100


def test_checkpoint_reflects_processed_share(db_session: Session) -> None:
    s = get_pipeline_status(db_session)
    share = s["processed_share_pct"]
    expected = "D0"
    for pct, name in ((100, "D100"), (50, "D50"), (10, "D10")):
        if share >= pct:
            expected = name
            break
    assert s["checkpoint"] == expected


def test_unimplemented_stages_are_marked_not_merely_zero(db_session: Session) -> None:
    """Ноль у vision/embeddings/summarization означает «стадии нет».
    Без этого флага нельзя отличить непостроенную стадию от простаивающей."""
    s = get_pipeline_status(db_session)
    impl = s["stages_implemented"]
    assert impl["vision"] is False
    assert impl["embeddings"] is False
    assert impl["summarization"] is False
    assert impl["download"] is True and impl["extract"] is True and impl["ocr"] is True
    assert s["stages"]["vision_completed"] == 0
    assert s["stages"]["embedded"] == 0


def test_eta_is_none_when_throughput_unknown(db_session: Session) -> None:
    """Если ни за одно окно не завершился документ — честный None.
    Оптимистичная оценка здесь хуже отсутствия оценки."""
    s = get_pipeline_status(db_session)
    if all(s["throughput"][k] is None for k in s["throughput"]):
        assert s["estimated_remaining_hours"] is None
        assert s["estimated_completion_at"] is None


def test_throughput_windows_present(db_session: Session) -> None:
    s = get_pipeline_status(db_session)
    for key in ("documents_per_hour_1h", "documents_per_hour_6h", "documents_per_hour_24h"):
        assert key in s["throughput"]


def test_terminal_statuses_include_blocked_and_infected() -> None:
    """INFECTED/BLOCKED — законченный исход, а не незавершённая работа:
    иначе они вечно висели бы в remaining и портили ETA."""
    assert set(TERMINAL_STATUSES) == {"READY", "FAILED", "INFECTED", "BLOCKED"}


def test_terminal_statuses_match_db_storage_case(db_session: Session) -> None:
    """Живой найденный баг: колонка объявлена Enum(native_enum=False), и
    SQLAlchemy пишет ИМЯ члена ("READY"), а не value ("ready"). Сравнение в
    нижнем регистре давало 0 совпадений — конвейер выглядел остановившимся,
    хотя работал. Проверяем реальным запросом к БД, что константы совпадают
    с тем, как значения действительно хранятся."""
    stored = {
        r[0]
        for r in db_session.execute(
            text("SELECT DISTINCT download_status FROM documents")
        ).all()
    }
    if not stored:
        return  # пустая таблица — сравнивать не с чем
    # Хотя бы один терминальный статус обязан существовать в реальной БД
    # ровно в том регистре, в каком его ищет сервис.
    assert stored & set(TERMINAL_STATUSES), (
        f"регистр не совпадает: в БД {sorted(stored)}, ищем {sorted(TERMINAL_STATUSES)}"
    )


def test_throughput_is_measured_when_documents_recently_completed(db_session: Session) -> None:
    """Если в БД есть документы, дошедшие до терминала за последние 24 часа,
    скорость обязана быть ненулевой. Прежний тест допускал полностью пустой
    throughput как валидное состояние и поэтому не поймал регистровый баг."""
    recent = db_session.execute(
        text(
            """
            SELECT count(*) FROM documents
            WHERE extraction_status = 'DONE'
              AND updated_at > now() - interval '24 hours'
            """
        ),
    ).scalar_one()
    status = get_pipeline_status(db_session)
    if recent:
        assert status["throughput"]["documents_per_hour_24h"] is not None, (
            f"{recent} документов завершено за 24ч, но скорость не измерена"
        )


def test_pipeline_and_coverage_share_downloaded_and_processed_semantics(
    db_session: Session,
) -> None:
    from app.services.documents.pipeline_status import get_pipeline_status
    from app.services.sweeps import pipeline_coverage

    status = get_pipeline_status(db_session)
    coverage = pipeline_coverage(db_session)["documents"]
    assert status["stages"]["downloaded"] == coverage["downloaded"]
    assert status["stages"]["extracted"] == coverage["processed"]
    assert status["stages"]["indexed"] == coverage["indexed_documents"]
    assert status["pending"] == coverage["pending"]
