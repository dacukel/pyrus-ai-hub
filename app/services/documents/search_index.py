"""Этап G4F: полнотекстовый поиск по документам — ОТДЕЛЬНЫЙ от
app/services/search_index.py (задачи), собственный tsvector
(document_fragments.search_vector, GIN-индекс), собственная функция поиска.

Поддерживает точные фильтры (filename, document_id, task_id, mime, source_id,
sensitivity, page, sheet) через обычные SQL-индексы (раздел G4F: "SQL indexes,
no full-fragment-scan-in-Python") + полнотекстовый запрос по russian+simple
конфигурации, как и для задач (app/services/search_index.py:153) — для
единообразия поведения поиска в системе.

Контрагент/номер документа/дата как СТРУКТУРНЫЕ фильтры не реализованы в
Этапе G4 — для документов ещё не построен аналог field_mapping.py (раздел
G4/7, только для полей Pyrus-задач); честный пробел, не выдумывается."""

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.models.document import DocumentFragment


def index_fragment(db: Session, fragment: DocumentFragment) -> None:
    """Индексирует ОДИН фрагмент. Индексируется fragment.text (не
    text_redacted — редактирование текста фрагментов документов ещё не
    реализовано, см. пробел выше; в текущей волне G4B-1 все документы —
    из internal-источника, не чувствительные)."""
    db.execute(
        text(
            "UPDATE document_fragments SET search_vector = "
            "to_tsvector('russian', :text_content) || to_tsvector('simple', :text_content) "
            "WHERE id = :fragment_id"
        ),
        {"text_content": fragment.text or "", "fragment_id": fragment.id},
    )


def reindex_document_version(db: Session, document_version_id: int) -> int:
    fragments = db.execute(
        text("SELECT id FROM document_fragments WHERE document_version_id = :vid"),
        {"vid": document_version_id},
    ).scalars().all()
    for fragment_id in fragments:
        db.execute(
            text(
                "UPDATE document_fragments df SET search_vector = "
                "to_tsvector('russian', COALESCE(df.text, '')) || "
                "to_tsvector('simple', COALESCE(df.text, '')) "
                "WHERE df.id = :fid"
            ),
            {"fid": fragment_id},
        )
    db.flush()
    return len(fragments)


class DocumentSearchResult:
    def __init__(
        self,
        document_id: int,
        fragment_id: int,
        filename: str | None,
        page: int | None,
        sheet: str | None,
        snippet: str,
        rank: float,
    ) -> None:
        self.document_id = document_id
        self.fragment_id = fragment_id
        self.filename = filename
        self.page = page
        self.sheet = sheet
        self.snippet = snippet
        self.rank = rank


def search_documents(
    db: Session,
    *,
    query_text: str | None = None,
    filename: str | None = None,
    document_id: int | None = None,
    task_id: int | None = None,
    source_id: int | None = None,
    mime_type: str | None = None,
    sensitivity: str | None = None,
    page: int | None = None,
    sheet: str | None = None,
    limit: int = 20,
) -> list[DocumentSearchResult]:
    """Раздел G4F: точные фильтры — обычные WHERE по индексированным
    столбцам; полнотекстовый запрос — только если query_text задан, через
    document_fragments.search_vector (GIN), НЕ полное сканирование в Python."""
    conditions = ["1=1"]
    params: dict[str, object] = {"limit": limit}

    if document_id is not None:
        conditions.append("d.id = :document_id")
        params["document_id"] = document_id
    if task_id is not None:
        conditions.append("d.task_id = :task_id")
        params["task_id"] = task_id
    if source_id is not None:
        conditions.append("d.source_id = :source_id")
        params["source_id"] = source_id
    if filename is not None:
        conditions.append("d.filename = :filename")
        params["filename"] = filename
    if mime_type is not None:
        conditions.append("d.mime_type_declared = :mime_type")
        params["mime_type"] = mime_type
    if sensitivity is not None:
        conditions.append("d.sensitivity = :sensitivity")
        params["sensitivity"] = sensitivity
    if page is not None:
        conditions.append("df.page = :page")
        params["page"] = page
    if sheet is not None:
        conditions.append("df.sheet = :sheet")
        params["sheet"] = sheet

    rank_expr = "0.0::float AS rank"
    if query_text:
        conditions.append(
            "df.search_vector @@ (to_tsquery('russian', :tsquery) || to_tsquery('simple', :tsquery))"
        )
        params["tsquery"] = " & ".join(query_text.split())
        rank_expr = (
            "ts_rank(df.search_vector, to_tsquery('russian', :tsquery) || "
            "to_tsquery('simple', :tsquery)) AS rank"
        )

    sql = text(
        f"""
        SELECT df.id AS fragment_id, d.id AS document_id, d.filename, df.page, df.sheet,
               LEFT(COALESCE(df.text, ''), 300) AS snippet, {rank_expr}
        FROM document_fragments df
        JOIN document_versions dv ON dv.id = df.document_version_id
        JOIN documents d ON d.id = dv.document_id
        WHERE {" AND ".join(conditions)}
        ORDER BY rank DESC, df.id
        LIMIT :limit
        """
    )
    rows = db.execute(sql, params).mappings().all()
    return [
        DocumentSearchResult(
            document_id=row["document_id"],
            fragment_id=row["fragment_id"],
            filename=row["filename"],
            page=row["page"],
            sheet=row["sheet"],
            snippet=row["snippet"],
            rank=float(row["rank"]),
        )
        for row in rows
    ]
