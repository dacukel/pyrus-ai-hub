"""Продолжение Этапа G4, раздел 14: поиск по Базе знаний — ОТДЕЛЬНЫЙ индекс
от document_fragments/task_search_documents."""

import datetime
import uuid

from sqlalchemy.orm import Session

from app.db.models.document import KnowledgeArticle
from app.services.documents.kb_search import index_article, search_knowledge_base


def _make_article(db: Session, *, title: str, body: str, visible: bool = False) -> KnowledgeArticle:
    article = KnowledgeArticle(
        pyrus_article_id=f"art-{uuid.uuid4().hex[:8]}",
        title=title,
        body_markdown=body,
        document_chat_visible=visible,
        synced_at=datetime.datetime.now(datetime.UTC),
    )
    db.add(article)
    db.flush()
    index_article(db, article)
    db.flush()
    return article


def test_search_finds_article_by_title(db_session: Session) -> None:
    article = _make_article(db_session, title="Уникальнаятемазаявок", body="описание")
    results = search_knowledge_base(db_session, query_text="Уникальнаятемазаявок")
    assert any(r.article_id == article.id for r in results)


def test_search_finds_article_by_body(db_session: Session) -> None:
    article = _make_article(db_session, title="Заголовок", body="Уникальныйтекствнутристатьи")
    results = search_knowledge_base(db_session, query_text="Уникальныйтекствнутристатьи")
    assert any(r.article_id == article.id for r in results)


def test_search_only_visible_excludes_invisible(db_session: Session) -> None:
    article = _make_article(db_session, title="Скрытаятемапоиска", body="x", visible=False)
    results = search_knowledge_base(db_session, query_text="Скрытаятемапоиска", only_visible=True)
    assert article.id not in [r.article_id for r in results]

    results_admin = search_knowledge_base(db_session, query_text="Скрытаятемапоиска", only_visible=False)
    assert any(r.article_id == article.id for r in results_admin)


def test_search_by_exact_article_id(db_session: Session) -> None:
    article = _make_article(db_session, title="Точный поиск по ID", body="x")
    results = search_knowledge_base(db_session, article_id=article.id)
    assert len(results) == 1
    assert results[0].article_id == article.id
