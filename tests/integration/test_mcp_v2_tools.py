"""Этап G4H / GATE D: MCP v2 документные инструменты. Главный инвариант:
документы с access_policy != "business" (включая NULL и "secret_excluded")
и статьи БЗ с document_chat_visible=false НИКОГДА не появляются в
результатах. access_policy теперь строго бинарный (business/
secret_excluded, см. app/services/documents/access_classification.py) —
раньше тест использовал произвольную строку "finance_readonly" как "любое
не-NULL значение = видимо"; это больше не так, видимость требует именно
"business"."""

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
from app.db.models.document import Document, DocumentFragment, DocumentVersion, KnowledgeArticle
from app.integrations.mcp_v2 import tools
from app.services.documents.search_index import reindex_document_version


def _make_document(
    db: Session, *, access_policy: str | None, text_content: str,
    download_status: DocumentPipelineStatus = DocumentPipelineStatus.READY,
) -> Document:
    document = Document(
        pyrus_file_id=str(uuid.uuid4().int % 900_000_000 + 1_000_000_000),
        filename="test.csv",
        source_type=DocumentSourceType.TASK_FIELD,
        sensitivity=Sensitivity.INTERNAL,
        access_policy=access_policy,
        download_status=download_status,
        extraction_status=DocumentExtractionStatus.DONE,
    )
    db.add(document)
    db.flush()
    version = DocumentVersion(document_id=document.id, version_number=1, created_at=datetime.datetime.now(datetime.UTC))
    db.add(version)
    db.flush()
    db.add(
        DocumentFragment(
            document_version_id=version.id,
            fragment_type=FragmentType.PARAGRAPH,
            sequence=0,
            text=text_content,
            sensitivity=Sensitivity.INTERNAL,
            created_at=datetime.datetime.now(datetime.UTC),
        )
    )
    db.flush()
    reindex_document_version(db, version.id)
    db.flush()
    return document


def test_search_documents_excludes_documents_without_access_policy(db_session: Session) -> None:
    _make_document(db_session, access_policy=None, text_content="уникальныйтокенбезполитики")
    result = tools.search_documents_tool(db_session, "уникальныйтокенбезполитики")
    assert result.results == []


def test_search_documents_includes_documents_with_business_access_policy(db_session: Session) -> None:
    document = _make_document(db_session, access_policy="business", text_content="уникальныйтокенсполитикой")
    result = tools.search_documents_tool(db_session, "уникальныйтокенсполитикой")
    assert any(r.document_id == document.id for r in result.results)


def test_search_documents_excludes_secret_excluded_policy(db_session: Session) -> None:
    """GATE D, раздел 4: secret_excluded — не видим НИКОМУ, даже owner_full
    (роль здесь role=None = ALL_ALLOWED-scope, самый широкий доступ)."""
    _make_document(db_session, access_policy="secret_excluded", text_content="уникальныйтокенсекретный")
    result = tools.search_documents_tool(db_session, "уникальныйтокенсекретный")
    assert result.results == []


def test_fetch_document_returns_none_without_access_policy(db_session: Session) -> None:
    document = _make_document(db_session, access_policy=None, text_content="x")
    assert tools.fetch_document_tool(db_session, document.id) is None


def test_fetch_document_returns_none_for_quarantined_document(db_session: Session) -> None:
    """Раздел 4: карантин/заражение блокирует видимость независимо от
    access_policy — раньше scan_status/download_status не проверялись
    здесь вообще (реальный, отдельный от access_policy пробел)."""
    document = _make_document(
        db_session, access_policy="business", text_content="x",
        download_status=DocumentPipelineStatus.QUARANTINED,
    )
    assert tools.fetch_document_tool(db_session, document.id) is None


def test_fetch_document_never_exposes_storage_key_or_binary(db_session: Session) -> None:
    document = _make_document(db_session, access_policy="business", text_content="x")
    result = tools.fetch_document_tool(db_session, document.id)
    assert result is not None
    dumped = result.model_dump()
    assert "storage_key" not in dumped
    assert "encryption_key_version" not in dumped


def test_search_knowledge_base_excludes_invisible_articles(db_session: Session) -> None:
    article = KnowledgeArticle(
        pyrus_article_id=f"art-{uuid.uuid4().hex[:8]}",
        title="Невидимая статья про уникальныйтокенбз",
        body_markdown="содержимое",
        document_chat_visible=False,
        synced_at=datetime.datetime.now(datetime.UTC),
    )
    db_session.add(article)
    db_session.flush()
    result = tools.search_knowledge_base_tool(db_session, "уникальныйтокенбз")
    assert result.results == []


def test_search_knowledge_base_includes_visible_articles(db_session: Session) -> None:
    from app.services.documents.kb_search import index_article

    article = KnowledgeArticle(
        pyrus_article_id=f"art-{uuid.uuid4().hex[:8]}",
        title="Видимая статья про уникальныйтокенвидим",
        body_markdown="содержимое",
        document_chat_visible=True,
        synced_at=datetime.datetime.now(datetime.UTC),
    )
    db_session.add(article)
    db_session.flush()
    index_article(db_session, article)
    db_session.flush()
    result = tools.search_knowledge_base_tool(db_session, "уникальныйтокенвидим")
    assert any(r.article_id == article.id for r in result.results)


def test_fetch_knowledge_article_none_when_not_visible(db_session: Session) -> None:
    article = KnowledgeArticle(
        pyrus_article_id=f"art-{uuid.uuid4().hex[:8]}",
        title="Скрытая",
        body_markdown="секрет",
        document_chat_visible=False,
        synced_at=datetime.datetime.now(datetime.UTC),
    )
    db_session.add(article)
    db_session.flush()
    assert tools.fetch_knowledge_article_tool(db_session, article.id) is None
