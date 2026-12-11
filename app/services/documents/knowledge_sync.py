"""Этап G4G: синхронизация Базы знаний Pyrus — read-only, отдельные таблицы
(knowledge_sections/knowledge_articles/knowledge_article_versions), НЕ
смешивается с задачами. Локальное версионирование через
KnowledgeArticleVersion — у Pyrus нет отдельного API истории версий статьи
(раздел G4/1 — подтверждено, только текущее /knowledgebase/{id}), поэтому
"версия" здесь — снимок body_markdown на момент каждой синхронизации, когда
pyrus_version увеличился.

document_chat_visible по умолчанию False для ВСЕХ статей (раздел 25) —
отдельно от document_chat_visible каждого документа-вложения статьи.

Продолжение Этапа G4, раздел 13: статья, переставшая возвращаться API, НЕ
удаляется локально — помечается sync_status="not_seen" (первый пропущенный
run) либо "possibly_deleted" (уже был not_seen на предыдущем run). Доступ
запрещён (403) отдельно помечается как "permission_changed" — это НЕ то же
самое, что удаление. Успешная повторная синхронизация возвращает статью в
"active"."""

import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clients.pyrus import PyrusClient
from app.core.exceptions import PyrusAccessDeniedError
from app.core.logging import get_logger
from app.db.enums import DocumentSourceType
from app.db.models.audit import AuditLog
from app.db.models.document import (
    Document,
    DocumentSource,
    KnowledgeArticle,
    KnowledgeArticleVersion,
    KnowledgeSection,
)
from app.services.documents.inventory import declared_mime_from_filename
from app.services.documents.kb_search import index_article

logger = get_logger(__name__)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _audit_kb(db: Session, action: str, article_id: int, details: dict | None = None) -> None:
    db.add(
        AuditLog(
            actor="knowledge_sync",
            action=action,
            entity_type="knowledge_article",
            entity_id=str(article_id),
            details_json=details or {},
            created_at=_now(),
        )
    )


def _flatten_sections(items: list[dict], parent_id: int | None, db: Session) -> dict[str, int]:
    """Обходит дерево /knowledgebase/structure, upsert'ит topic-узлы в
    knowledge_sections. Возвращает {pyrus_topic_id: local_id} для article-узлов
    родителя — используется при синхронизации статей."""
    topic_id_map: dict[str, int] = {}
    for item in items or []:
        if item.get("type") != "topic":
            continue
        section = db.execute(
            select(KnowledgeSection).where(KnowledgeSection.pyrus_topic_id == str(item["id"]))
        ).scalar_one_or_none()
        if section is None:
            section = KnowledgeSection(
                pyrus_topic_id=str(item["id"]),
                title=item.get("title", ""),
                parent_section_id=parent_id,
                access_right=item.get("access_right"),
                is_open_for_organization=bool(item.get("is_open_for_organization", False)),
                is_public=bool(item.get("is_public", False)),
                synced_at=_now(),
            )
            db.add(section)
            db.flush()
        else:
            section.title = item.get("title", section.title)
            section.parent_section_id = parent_id
            section.access_right = item.get("access_right")
            section.is_open_for_organization = bool(item.get("is_open_for_organization", False))
            section.is_public = bool(item.get("is_public", False))
            section.synced_at = _now()
        topic_id_map[str(item["id"])] = section.id
        children = item.get("children") or []
        topic_id_map.update(_flatten_sections(children, section.id, db))
    return topic_id_map


def _collect_article_ids(items: list[dict]) -> list[tuple[str, str | None]]:
    """Возвращает [(pyrus_article_id, parent_pyrus_topic_id)] для всех
    article-узлов дерева, рекурсивно."""
    found: list[tuple[str, str | None]] = []

    def _walk(nodes: list[dict], parent_topic_id: str | None) -> None:
        for node in nodes or []:
            if node.get("type") == "article":
                found.append((str(node["id"]), parent_topic_id))
            elif node.get("type") == "topic":
                _walk(node.get("children") or [], str(node["id"]))

    _walk(items, None)
    return found


def _sync_article_attachments(db: Session, article: KnowledgeArticle, data: dict) -> int:
    """Раздел 13: вложения статей БЗ — через тот же документный конвейер
    (Document.source_type=KNOWLEDGE_ARTICLE), но НЕ через discover_files_in_task_payload
    (та функция рассчитана на форму задачи Pyrus, не на структуру статьи БЗ)."""
    attachments = data.get("attachments") or []
    created = 0
    for att in attachments:
        file_id = att.get("id") or att.get("attachment_id")
        if not file_id:
            continue
        document = db.execute(
            select(Document).where(Document.pyrus_file_id == str(file_id))
        ).scalar_one_or_none()
        if document is None:
            document = Document(
                pyrus_file_id=str(file_id),
                filename=att.get("name"),
                mime_type_declared=declared_mime_from_filename(att.get("name")),
                size_bytes=att.get("size"),
                pyrus_md5=att.get("md5"),
                source_type=DocumentSourceType.KNOWLEDGE_ARTICLE,
                knowledge_article_id=article.id,
            )
            db.add(document)
            db.flush()
            created += 1
        already_linked = db.execute(
            select(DocumentSource).where(
                DocumentSource.document_id == document.id,
                DocumentSource.knowledge_article_id == article.id,
            )
        ).scalar_one_or_none()
        if already_linked is None:
            db.add(
                DocumentSource(
                    document_id=document.id,
                    source_type=DocumentSourceType.KNOWLEDGE_ARTICLE,
                    knowledge_article_id=article.id,
                    discovered_at=_now(),
                )
            )
    return created


async def sync_knowledge_base(db: Session, client: PyrusClient) -> dict[str, int]:
    """Полная синхронизация структуры + статей. Последовательно (не
    параллельно) — Base небольшая (раздел G4A: 26 разделов / 23 статьи
    подтверждено живым тестом), рейт-лимит Pyrus не требует пакетной загрузки."""
    structure = await client.get_knowledgebase_structure()
    items = structure.get("items") or []

    topic_map = _flatten_sections(items, None, db)
    db.flush()

    article_refs = _collect_article_ids(items)
    touched_pyrus_ids: set[str] = set()
    articles_created = 0
    articles_updated = 0
    new_versions = 0
    attachments_discovered = 0
    errors = 0
    permission_changed = 0

    for pyrus_article_id, parent_topic_id in article_refs:
        touched_pyrus_ids.add(pyrus_article_id)
        try:
            data = await client.get_knowledgebase_article(pyrus_article_id)
        except PyrusAccessDeniedError:
            existing = db.execute(
                select(KnowledgeArticle).where(KnowledgeArticle.pyrus_article_id == pyrus_article_id)
            ).scalar_one_or_none()
            if existing is not None:
                existing.sync_status = "permission_changed"
            permission_changed += 1
            logger.warning("knowledge_article_permission_changed", pyrus_article_id=pyrus_article_id)
            continue
        except Exception as exc:  # noqa: BLE001 - раздел 8: одна статья не должна прерывать всю синхронизацию
            errors += 1
            logger.warning("knowledge_article_sync_failed", pyrus_article_id=pyrus_article_id, error=str(exc))
            continue

        section_local_id = topic_map.get(parent_topic_id) if parent_topic_id else None
        article = db.execute(
            select(KnowledgeArticle).where(KnowledgeArticle.pyrus_article_id == pyrus_article_id)
        ).scalar_one_or_none()
        pyrus_version = data.get("version")
        body = data.get("body")

        if article is None:
            article = KnowledgeArticle(
                pyrus_article_id=pyrus_article_id,
                section_id=section_local_id,
                title=data.get("title", ""),
                body_markdown=body,
                author_ref={"author": data.get("author")} if data.get("author") else {},
                pyrus_version=pyrus_version,
                access_right=data.get("access_right"),
                is_open_for_organization=bool(data.get("is_open_for_organization", False)),
                is_public=bool(data.get("is_public", False)),
                document_chat_visible=False,
                sync_status="active",
                synced_at=_now(),
            )
            db.add(article)
            db.flush()
            articles_created += 1
            _audit_kb(db, "knowledge_article_synced", article.id)
            db.add(
                KnowledgeArticleVersion(
                    article_id=article.id,
                    pyrus_version=pyrus_version or 1,
                    body_markdown=body,
                    synced_at=_now(),
                )
            )
            new_versions += 1
        else:
            version_changed = pyrus_version is not None and pyrus_version != article.pyrus_version
            article.section_id = section_local_id
            article.title = data.get("title", article.title)
            article.body_markdown = body
            article.pyrus_version = pyrus_version
            article.access_right = data.get("access_right")
            article.is_open_for_organization = bool(data.get("is_open_for_organization", False))
            article.is_public = bool(data.get("is_public", False))
            article.sync_status = "active"  # успешный fetch -> снимаем not_seen/possibly_deleted/permission_changed
            article.synced_at = _now()
            articles_updated += 1
            if version_changed:
                _audit_kb(db, "knowledge_article_changed", article.id, {"pyrus_version": pyrus_version})
                db.add(
                    KnowledgeArticleVersion(
                        article_id=article.id,
                        pyrus_version=pyrus_version,
                        body_markdown=body,
                        synced_at=_now(),
                    )
                )
                new_versions += 1
        attachments_discovered += _sync_article_attachments(db, article, data)
        db.flush()
        index_article(db, article)
    db.flush()

    not_seen, possibly_deleted = _mark_stale_articles(db, touched_pyrus_ids)
    db.flush()

    return {
        "sections_synced": len(topic_map),
        "articles_found": len(article_refs),
        "articles_created": articles_created,
        "articles_updated": articles_updated,
        "new_versions": new_versions,
        "attachments_discovered": attachments_discovered,
        "errors": errors,
        "permission_changed": permission_changed,
        "not_seen": not_seen,
        "possibly_deleted": possibly_deleted,
    }


def _mark_stale_articles(db: Session, touched_pyrus_ids: set[str]) -> tuple[int, int]:
    """Раздел 13: статьи, не встреченные в этом полном обходе структуры —
    active -> not_seen -> possibly_deleted (два подряд пропущенных run)."""
    all_articles = db.execute(select(KnowledgeArticle)).scalars().all()
    not_seen = 0
    possibly_deleted = 0
    for article in all_articles:
        if article.pyrus_article_id in touched_pyrus_ids:
            continue
        if article.sync_status == "active":
            article.sync_status = "not_seen"
            not_seen += 1
        elif article.sync_status == "not_seen":
            article.sync_status = "possibly_deleted"
            possibly_deleted += 1
        elif article.sync_status == "possibly_deleted":
            possibly_deleted += 1
    return not_seen, possibly_deleted
