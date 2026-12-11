"""Этап G4F: поисковый индекс документов — ОТДЕЛЬНЫЙ от task_search_documents.
Проверяет полнотекстовый поиск (russian+simple), точные фильтры и то, что
задачи (task_search_documents) не участвуют в этом индексе."""

import datetime
import uuid

from sqlalchemy.orm import Session

from app.db.enums import (
    DocumentExtractionStatus,
    DocumentPipelineStatus,
    DocumentSourceType,
    FragmentType,
    Sensitivity,
)
from app.db.models.document import Document, DocumentFragment, DocumentVersion
from app.services.documents.search_index import reindex_document_version, search_documents


def _make_document_with_fragment(db: Session, *, text_content: str, filename: str = "smeta.csv") -> Document:
    file_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    document = Document(
        pyrus_file_id=str(file_id),
        filename=filename,
        source_type=DocumentSourceType.TASK_FIELD,
        sensitivity=Sensitivity.INTERNAL,
        download_status=DocumentPipelineStatus.READY,
        extraction_status=DocumentExtractionStatus.DONE,
    )
    db.add(document)
    db.flush()
    version = DocumentVersion(
        document_id=document.id,
        version_number=1,
        created_at=datetime.datetime.now(datetime.UTC),
    )
    db.add(version)
    db.flush()
    fragment = DocumentFragment(
        document_version_id=version.id,
        fragment_type=FragmentType.TABLE,
        sequence=0,
        text=text_content,
        sensitivity=Sensitivity.INTERNAL,
        created_at=datetime.datetime.now(datetime.UTC),
    )
    db.add(fragment)
    db.flush()
    reindex_document_version(db, version.id)
    db.flush()
    return document


def test_search_finds_document_by_text(db_session: Session) -> None:
    # G5: document_fragments теперь содержит тысячи РЕАЛЬНЫХ синхронизированных
    # фрагментов (живые данные растут в фоне) — "аренда" встречается во многих
    # настоящих документах, поэтому ранжирование по всей таблице стало
    # недетерминированным (новый тестовый фрагмент может выпасть за LIMIT 20).
    # Скоупим запрос через document_id (уже поддерживается search_documents),
    # чтобы тест проверял именно попадание в FTS-индекс, а не место в рейтинге
    # относительно всего боевого датасета.
    document = _make_document_with_fragment(db_session, text_content="Аренда офиса в Москве, сумма 1000 рублей")
    results = search_documents(db_session, query_text="аренда", document_id=document.id)
    assert any(r.document_id == document.id for r in results)


def test_search_by_exact_filename(db_session: Session) -> None:
    unique_name = f"уникальный-{uuid.uuid4().hex[:8]}.csv"
    document = _make_document_with_fragment(db_session, text_content="что-то", filename=unique_name)
    results = search_documents(db_session, filename=unique_name)
    assert len(results) == 1
    assert results[0].document_id == document.id


def test_search_does_not_match_unrelated_text(db_session: Session) -> None:
    _make_document_with_fragment(db_session, text_content="счёт на оплату газа")
    nonsense_token = f"жамблбукс{uuid.uuid4().hex[:8]}"
    results = search_documents(db_session, query_text=nonsense_token)
    assert results == []
