"""Продолжение Этапа G4, раздел 14: полнотекстовый поиск по Базе знаний —
ОТДЕЛЬНЫЙ индекс от document_fragments (документы) и task_search_documents
(задачи). russian+simple, как и остальные индексы системы (единообразие)."""

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.models.document import KnowledgeArticle


def index_article(db: Session, article: KnowledgeArticle) -> None:
    db.execute(
        text(
            "UPDATE knowledge_articles SET search_vector = "
            "to_tsvector('russian', :title || ' ' || COALESCE(:body, '')) || "
            "to_tsvector('simple', :title || ' ' || COALESCE(:body, '')) "
            "WHERE id = :article_id"
        ),
        {"article_id": article.id, "title": article.title, "body": article.body_markdown},
    )


class KbSearchResult:
    def __init__(self, article_id: int, pyrus_article_id: str, title: str, snippet: str, rank: float) -> None:
        self.article_id = article_id
        self.pyrus_article_id = pyrus_article_id
        self.title = title
        self.snippet = snippet
        self.rank = rank


def search_knowledge_base(
    db: Session,
    *,
    query_text: str | None = None,
    section_id: int | None = None,
    article_id: int | None = None,
    only_visible: bool = False,
    limit: int = 10,
) -> list[KbSearchResult]:
    """only_visible=True — фильтр document_chat_visible=true (используется
    черновиком MCP v2, раздел 25); Web UI/админ-поиск использует False, чтобы
    видеть все статьи независимо от готовности к показу в ChatGPT."""
    conditions = ["1=1"]
    params: dict[str, object] = {"limit": limit}

    if section_id is not None:
        conditions.append("section_id = :section_id")
        params["section_id"] = section_id
    if article_id is not None:
        conditions.append("id = :article_id")
        params["article_id"] = article_id
    if only_visible:
        conditions.append("document_chat_visible = true")

    rank_expr = "0.0::float AS rank"
    if query_text:
        conditions.append(
            "search_vector @@ (to_tsquery('russian', :tsquery) || to_tsquery('simple', :tsquery))"
        )
        params["tsquery"] = " & ".join(query_text.split())
        rank_expr = (
            "ts_rank(search_vector, to_tsquery('russian', :tsquery) || "
            "to_tsquery('simple', :tsquery)) AS rank"
        )

    sql = text(
        f"""
        SELECT id AS article_id, pyrus_article_id, title,
               LEFT(COALESCE(body_markdown, ''), 300) AS snippet, {rank_expr}
        FROM knowledge_articles
        WHERE {" AND ".join(conditions)}
        ORDER BY rank DESC, id
        LIMIT :limit
        """
    )
    rows = db.execute(sql, params).mappings().all()
    return [
        KbSearchResult(
            article_id=row["article_id"],
            pyrus_article_id=row["pyrus_article_id"],
            title=row["title"],
            snippet=row["snippet"],
            rank=float(row["rank"]),
        )
        for row in rows
    ]
