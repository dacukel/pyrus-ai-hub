"""Этап G4H: безопасные выходные схемы черновика MCP v2.

Раздел 20 мастер-промпта Этапа G4 — что MCP НИКОГДА не возвращает: бинарные
данные, путь в файловой системе, ключ шифрования, download-токен Pyrus,
заголовок Authorization, документ целиком без ограничений, скрытые листы без
разрешения, PII без роли. Разрешено: безопасный заголовок/метаданные,
редактированный фрагмент, ссылка page/sheet/cell, исходная задача, внутренний
URL, coverage, sensitivity, access-решение.

Все текстовые поля здесь — уже обрезанные/безопасные фрагменты
(document_fragments.text), не полный файл."""

from pydantic import BaseModel, Field


class DocumentSearchResultItem(BaseModel):
    document_id: int
    filename: str | None
    mime_type: str | None
    sensitivity: str
    page: int | None = None
    sheet: str | None = None
    snippet: str = Field(description="Обрезанный фрагмент текста (не полный документ)")
    source_task_id: int | None = None
    internal_url: str | None = Field(default=None, description="Ссылка на задачу Pyrus, если настроена")


class SearchDocumentsOutput(BaseModel):
    query: str
    results: list[DocumentSearchResultItem]
    total_count: int
    access_note: str = (
        "Показаны только документы с явно назначенной access_policy — "
        "остальные не готовы для показа в ChatGPT (раздел 20 Этапа G4)."
    )


class DocumentAccessDenied(BaseModel):
    document_id: int
    reason: str


class FetchDocumentOutput(BaseModel):
    document_id: int
    filename: str | None
    mime_type: str | None
    sensitivity: str
    access_policy: str | None
    download_status: str
    extraction_status: str
    page_count: int | None = None
    source_task_id: int | None = None
    internal_url: str | None = None
    coverage_note: str = "Метаданные и безопасные фрагменты — не бинарное содержимое файла."


class DocumentFragmentItem(BaseModel):
    fragment_id: int
    fragment_type: str
    page: int | None = None
    sheet: str | None = None
    row_start: int | None = None
    row_end: int | None = None
    column_start: int | None = None
    column_end: int | None = None
    text: str


class GetDocumentFragmentsOutput(BaseModel):
    document_id: int
    fragments: list[DocumentFragmentItem]


class DocumentTableCellItem(BaseModel):
    row_index: int
    column_index: int
    cell_address: str | None
    displayed_value: str | None


class GetDocumentTableOutput(BaseModel):
    document_id: int
    table_index: int
    sheet_name: str | None
    row_count: int | None
    column_count: int | None
    hidden: bool
    cells: list[DocumentTableCellItem]
    note: str | None = None


class KnowledgeArticleSearchItem(BaseModel):
    article_id: int
    pyrus_article_id: str
    title: str
    section_title: str | None = None
    snippet: str


class SearchKnowledgeBaseOutput(BaseModel):
    query: str
    results: list[KnowledgeArticleSearchItem]
    access_note: str = (
        "Показаны только статьи с document_chat_visible=true — по умолчанию "
        "все статьи скрыты до ручной проверки (раздел 25 Этапа G4)."
    )


class FetchKnowledgeArticleOutput(BaseModel):
    article_id: int
    pyrus_article_id: str
    title: str
    body_markdown: str | None
    section_title: str | None = None
    pyrus_version: int | None = None
