"""Этап G4G: синхронизация Базы знаний — синтетическое дерево разделов/статей
(respx-мок), проверяет дедупликацию разделов, привязку статьи к разделу,
document_chat_visible=False по умолчанию и создание новой версии при смене
pyrus_version."""

import uuid

import httpx
import respx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clients.pyrus import PyrusClient
from app.core.config import Settings
from app.db.models.document import KnowledgeArticle, KnowledgeArticleVersion, KnowledgeSection
from app.services.documents.knowledge_sync import sync_knowledge_base

AUTH_URL = "https://accounts.pyrus.test/api/v4/auth"
API_URL = "https://api.pyrus.test"


def _settings() -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[arg-type]
        pyrus_auth_url=AUTH_URL,
        pyrus_login="bot@example.com",
        pyrus_security_key="secret",
    )


_STRUCTURE = {
    "items": [
        {
            "id": "topic-1",
            "type": "topic",
            "title": "Согласование договора",
            "access_right": "read",
            "is_open_for_organization": True,
            "children": [
                {"id": "article-1", "type": "article", "title": "Инструкция по чек-листу"},
            ],
        }
    ]
}

_ARTICLE_V1 = {
    "id": "article-1",
    "title": "Инструкция по чек-листу",
    "body": "# Инструкция\nПервая версия.",
    "version": 1,
    "access_right": "read",
    "is_open_for_organization": True,
    "is_public": False,
}


@respx.mock
async def _run_sync(db_session: Session, article_payload: dict) -> dict[str, int]:
    respx.post(AUTH_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "api_url": API_URL})
    )
    respx.get(f"{API_URL}/knowledgebase/structure").mock(
        return_value=httpx.Response(200, json=_STRUCTURE)
    )
    respx.get(f"{API_URL}/knowledgebase/article-1").mock(
        return_value=httpx.Response(200, json=article_payload)
    )
    async with PyrusClient(_settings()) as client:
        return await sync_knowledge_base(db_session, client)


@respx.mock
async def _run_sync_custom(
    db_session: Session, structure: dict, article_payloads: dict[str, dict | int]
) -> dict[str, int]:
    """article_payloads: {article_id: dict-payload | http-status-int (403/404)}."""
    respx.post(AUTH_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "api_url": API_URL})
    )
    respx.get(f"{API_URL}/knowledgebase/structure").mock(return_value=httpx.Response(200, json=structure))
    for article_id, payload in article_payloads.items():
        if isinstance(payload, int):
            respx.get(f"{API_URL}/knowledgebase/{article_id}").mock(return_value=httpx.Response(payload, json={}))
        else:
            respx.get(f"{API_URL}/knowledgebase/{article_id}").mock(return_value=httpx.Response(200, json=payload))
    async with PyrusClient(_settings()) as client:
        return await sync_knowledge_base(db_session, client)


async def test_sync_creates_section_and_article(db_session: Session) -> None:
    result = await _run_sync(db_session, _ARTICLE_V1)
    assert result["sections_synced"] == 1
    assert result["articles_created"] == 1

    section = db_session.execute(
        select(KnowledgeSection).where(KnowledgeSection.pyrus_topic_id == "topic-1")
    ).scalar_one()
    article = db_session.execute(
        select(KnowledgeArticle).where(KnowledgeArticle.pyrus_article_id == "article-1")
    ).scalar_one()
    assert article.section_id == section.id
    assert article.document_chat_visible is False
    assert article.pyrus_version == 1

    versions = db_session.execute(
        select(KnowledgeArticleVersion).where(KnowledgeArticleVersion.article_id == article.id)
    ).scalars().all()
    assert len(versions) == 1
    assert versions[0].body_markdown == "# Инструкция\nПервая версия."


async def test_sync_is_idempotent_without_version_change(db_session: Session) -> None:
    await _run_sync(db_session, _ARTICLE_V1)
    result2 = await _run_sync(db_session, _ARTICLE_V1)
    assert result2["articles_created"] == 0
    assert result2["articles_updated"] == 1
    assert result2["new_versions"] == 0

    article = db_session.execute(
        select(KnowledgeArticle).where(KnowledgeArticle.pyrus_article_id == "article-1")
    ).scalar_one()
    versions = db_session.execute(
        select(KnowledgeArticleVersion).where(KnowledgeArticleVersion.article_id == article.id)
    ).scalars().all()
    assert len(versions) == 1


async def test_sync_creates_new_version_when_pyrus_version_changes(db_session: Session) -> None:
    await _run_sync(db_session, _ARTICLE_V1)
    article_v2 = {**_ARTICLE_V1, "version": 2, "body": "# Инструкция\nВторая версия."}
    result2 = await _run_sync(db_session, article_v2)
    assert result2["new_versions"] == 1

    article = db_session.execute(
        select(KnowledgeArticle).where(KnowledgeArticle.pyrus_article_id == "article-1")
    ).scalar_one()
    assert article.pyrus_version == 2
    assert article.body_markdown == "# Инструкция\nВторая версия."
    versions = db_session.execute(
        select(KnowledgeArticleVersion).where(KnowledgeArticleVersion.article_id == article.id)
    ).scalars().all()
    assert len(versions) == 2


_TWO_ARTICLE_STRUCTURE = {
    "items": [
        {
            "id": "topic-2",
            "type": "topic",
            "title": "Раздел с двумя статьями",
            "children": [
                {"id": "article-a", "type": "article", "title": "Статья A"},
                {"id": "article-b", "type": "article", "title": "Статья B"},
            ],
        }
    ]
}
_ONE_ARTICLE_STRUCTURE = {
    "items": [
        {
            "id": "topic-2",
            "type": "topic",
            "title": "Раздел с двумя статьями",
            "children": [{"id": "article-a", "type": "article", "title": "Статья A"}],
        }
    ]
}
_ARTICLE_A = {"id": "article-a", "title": "Статья A", "body": "текст A", "version": 1}
_ARTICLE_B = {"id": "article-b", "title": "Статья B", "body": "текст B", "version": 1}


async def test_article_missing_from_structure_becomes_not_seen_then_possibly_deleted(
    db_session: Session,
) -> None:
    await _run_sync_custom(db_session, _TWO_ARTICLE_STRUCTURE, {"article-a": _ARTICLE_A, "article-b": _ARTICLE_B})
    article_b = db_session.execute(
        select(KnowledgeArticle).where(KnowledgeArticle.pyrus_article_id == "article-b")
    ).scalar_one()
    assert article_b.sync_status == "active"

    # Не проверяем точный агрегат not_seen/possibly_deleted в result — БД в
    # тестах общая (SAVEPOINT-изоляция), там же реальные статьи БЗ с прошлых
    # живых синхронизаций; проверяем только per-article переход, это и есть
    # реальный инвариант.
    await _run_sync_custom(db_session, _ONE_ARTICLE_STRUCTURE, {"article-a": _ARTICLE_A})
    db_session.refresh(article_b)
    assert article_b.sync_status == "not_seen"

    await _run_sync_custom(db_session, _ONE_ARTICLE_STRUCTURE, {"article-a": _ARTICLE_A})
    db_session.refresh(article_b)
    assert article_b.sync_status == "possibly_deleted"


async def test_article_reappearing_reverts_to_active(db_session: Session) -> None:
    await _run_sync_custom(db_session, _TWO_ARTICLE_STRUCTURE, {"article-a": _ARTICLE_A, "article-b": _ARTICLE_B})
    await _run_sync_custom(db_session, _ONE_ARTICLE_STRUCTURE, {"article-a": _ARTICLE_A})
    await _run_sync_custom(db_session, _TWO_ARTICLE_STRUCTURE, {"article-a": _ARTICLE_A, "article-b": _ARTICLE_B})

    article_b = db_session.execute(
        select(KnowledgeArticle).where(KnowledgeArticle.pyrus_article_id == "article-b")
    ).scalar_one()
    assert article_b.sync_status == "active"


async def test_permission_denied_marks_permission_changed(db_session: Session) -> None:
    await _run_sync_custom(db_session, _ONE_ARTICLE_STRUCTURE, {"article-a": _ARTICLE_A})
    result2 = await _run_sync_custom(db_session, _ONE_ARTICLE_STRUCTURE, {"article-a": 403})
    article_a = db_session.execute(
        select(KnowledgeArticle).where(KnowledgeArticle.pyrus_article_id == "article-a")
    ).scalar_one()
    assert article_a.sync_status == "permission_changed"
    assert result2["permission_changed"] == 1


async def test_article_attachments_are_discovered_as_documents(db_session: Session) -> None:
    from app.db.models.document import Document

    article_with_attachment = {
        **_ARTICLE_A,
        "attachments": [{"id": 7000000001, "name": "инструкция.pdf", "size": 12345}],
    }
    await _run_sync_custom(db_session, _ONE_ARTICLE_STRUCTURE, {"article-a": article_with_attachment})
    document = db_session.execute(
        select(Document).where(Document.pyrus_file_id == "7000000001")
    ).scalar_one()
    assert document.filename == "инструкция.pdf"
    assert document.source_type.value == "knowledge_article"


async def test_article_attachment_with_uuid_file_id_is_stored_as_string(db_session: Session) -> None:
    """Живой баг Этапа G4 (продолжение): реальные вложения статей БЗ
    используют UUID-идентификатор (не числовой, как у вложений задач) —
    раньше это падало с ValueError при int()."""
    from app.db.models.document import Document

    fake_uuid_file_id = str(uuid.uuid4())
    article_with_uuid_attachment = {
        **_ARTICLE_A,
        "attachments": [{"id": fake_uuid_file_id, "name": "справка.pdf", "size": 500}],
    }
    await _run_sync_custom(db_session, _ONE_ARTICLE_STRUCTURE, {"article-a": article_with_uuid_attachment})
    document = db_session.execute(
        select(Document).where(Document.pyrus_file_id == fake_uuid_file_id)
    ).scalar_one()
    assert document.filename == "справка.pdf"
