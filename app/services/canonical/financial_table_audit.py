"""Этап G5-финал, раздел 7-8: read-only аудит уже обработанных финансовых
таблиц (document_tables/document_cells, Этап G4). Живой аудит (2026-08-25)
показал: Document.detected_headers пуст для ВСЕХ 109 таблиц; строка с
индексом 0 не всегда содержит реальные заголовки (пример: table_id=31 —
трудовой договор с объединённой строкой заголовка документа, не финансовый
реестр). Поэтому: (1) header row определяется эвристически как первая
строка, где большинство ячеек РАЗЛИЧНЫ (не объединённая ячейка с одним
повторяющимся текстом), (2) колонки НЕ назначаются автоматически — только
raw заголовки собираются как evidence для человека (раздел 8: "если header
однозначен — mapping можно перевести в verified после проверки реальных
строк", т.е. это ручное решение, не эвристика).

НЕ выводит финансовые значения — только заголовки/структуру."""

import json
import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

_HEADER_KEYWORDS = {
    "amount": ("сумма", "итого", "к оплате", "оплачено", "остаток", "total", "amount"),
    "currency": ("валюта", "currency", "руб", "usd", "eur"),
    "counterparty": ("контрагент", "поставщик", "получатель", "плательщик", "организация"),
    "legal_entity": ("юр. лицо", "юридическое лицо", "наша организация"),
    "vat": ("ндс", "vat"),
    "document_number": ("№ документа", "номер документа", "№ счета", "номер счёта"),
    "document_date": ("дата документа", "дата счета", "дата счёта"),
    "payment_date": ("дата оплаты", "дата платежа"),
    "due_date": ("срок оплаты", "срок"),
    "status": ("статус", "status"),
}


def _normalize_sheet_name(sheet_name: str | None) -> str:
    if not sheet_name:
        return "unnamed"
    return re.sub(r"\d+", "#", sheet_name.strip().lower())


def compute_table_signature(source_id: int | None, sheet_name: str | None, column_count: int | None) -> str:
    return f"{source_id or 'none'}:{_normalize_sheet_name(sheet_name)}:{column_count or 0}"


def _find_header_row(db: Session, table_id: int, row_count: int) -> tuple[int | None, list[tuple[int, str]]]:
    """Эвристика: первая из первых 5 строк, где хотя бы 2 РАЗЛИЧНЫХ
    непустых значения (не объединённая ячейка с одним повторяющимся
    текстом на весь ряд, как в table_id=31). Возвращает РЕАЛЬНЫЕ
    (column_index, значение) пары — раздел G5-финал: живой аудит показал,
    что document_cells.column_index не всегда 0-индексирован с начала без
    пропусков (пример: table_id=45 начинается с column_index=1) — ранняя
    версия аудита ошибочно использовала позицию в Python-списке вместо
    настоящего column_index, что привело к неверным colonnes в первых
    approved mappings (найдено при controlled reconciliation, раздел 9)."""
    rows = db.execute(
        text(
            """
            SELECT dtr.row_index, dc.column_index, dc.displayed_value
            FROM document_table_rows dtr
            JOIN document_cells dc ON dc.row_id = dtr.id
            WHERE dtr.table_id = :table_id AND dtr.row_index < :max_row
            ORDER BY dtr.row_index, dc.column_index
            """
        ),
        {"table_id": table_id, "max_row": min(row_count, 5)},
    ).mappings().all()

    by_row: dict[int, list[tuple[int, str]]] = {}
    for r in rows:
        by_row.setdefault(r["row_index"], []).append((r["column_index"], (r["displayed_value"] or "").strip()))

    for row_index in sorted(by_row):
        pairs = by_row[row_index]
        distinct_nonempty = {v for _c, v in pairs if v}
        if len(distinct_nonempty) >= 2:
            return row_index, pairs
    return None, []


def _guess_column_roles(headers: list[tuple[int, str]]) -> dict[str, int]:
    """Только КАНДИДАТЫ для evidence — не проставляются в mapping
    автоматически (раздел 8: перевод в verified — ручное решение). Значение
    — РЕАЛЬНЫЙ column_index (не позиция в списке — см. docstring
    _find_header_row про найденный баг несовпадения индексации)."""
    guesses: dict[str, int] = {}
    for col_idx, header in headers:
        header_lower = header.lower()
        for role, keywords in _HEADER_KEYWORDS.items():
            if role in guesses:
                continue
            if any(kw in header_lower for kw in keywords):
                guesses[role] = col_idx
    return guesses


def audit_financial_tables(db: Session) -> list[dict[str, Any]]:
    """Раздел 8: read-only аудит — группирует все document_tables по
    table_signature, определяет header row эвристически, собирает evidence
    (заголовки, НЕ значения), создаёт/обновляет FinancialTableMapping со
    статусом pending_review (кроме уже review-нутых вручную — evidence
    обновляется, review_status не трогается)."""
    from app.db.models.canonical import FinancialTableMapping

    tables = db.execute(
        text(
            """
            SELECT dt.id, dt.sheet_name, dt.row_count, dt.column_count, dt.hidden,
                   d.source_id, d.mime_type_declared
            FROM document_tables dt
            JOIN document_versions dv ON dv.id = dt.document_version_id
            JOIN documents d ON d.id = dv.document_id
            WHERE dt.hidden = false
            """
        )
    ).mappings().all()

    signature_groups: dict[str, dict[str, Any]] = {}
    for t in tables:
        sig = compute_table_signature(t["source_id"], t["sheet_name"], t["column_count"])
        group = signature_groups.setdefault(
            sig,
            {
                "source_id": t["source_id"],
                "document_type": t["mime_type_declared"],
                "table_signature": sig,
                "sample_table_ids": [],
                "table_count": 0,
                "header_row": None,
                "headers": None,
            },
        )
        group["table_count"] += 1
        if len(group["sample_table_ids"]) < 5:
            group["sample_table_ids"].append(t["id"])
        if group["headers"] is None and t["row_count"]:
            header_row, headers = _find_header_row(db, t["id"], t["row_count"])
            if headers:
                group["header_row"] = header_row
                group["headers"] = headers

    results = []
    for sig, group in signature_groups.items():
        header_pairs: list[tuple[int, str]] = group["headers"] or []
        column_guesses = _guess_column_roles(header_pairs)
        headers_display = [f"[{col_idx}] {text_val}" for col_idx, text_val in header_pairs]
        can_determine_amount = "amount" in column_guesses
        can_determine_currency = "currency" in column_guesses
        can_determine_counterparty = "counterparty" in column_guesses
        can_determine_legal_entity = "legal_entity" in column_guesses
        can_determine_date_status = "document_date" in column_guesses or "status" in column_guesses

        evidence = {
            "headers": headers_display,
            "header_row": group["header_row"],
            "column_guesses": column_guesses,
            "can_determine_amount": can_determine_amount,
            "can_determine_currency": can_determine_currency,
            "can_determine_counterparty": can_determine_counterparty,
            "can_determine_legal_entity": can_determine_legal_entity,
            "can_determine_date_status": can_determine_date_status,
        }

        existing = db.execute(
            text(
                "SELECT id, review_status FROM financial_table_mappings "
                "WHERE table_signature = :sig AND source_id IS NOT DISTINCT FROM :source_id"
            ),
            {"sig": sig, "source_id": group["source_id"]},
        ).mappings().first()

        if existing is None:
            mapping = FinancialTableMapping(
                source_id=group["source_id"],
                document_type=group["document_type"],
                table_signature=sig,
                header_row=group["header_row"],
                review_status="pending_review",
                evidence=evidence,
                sample_table_ids=group["sample_table_ids"],
                table_count=group["table_count"],
            )
            db.add(mapping)
            db.flush()
            mapping_id = mapping.id
            review_status = "pending_review"
        else:
            db.execute(
                text(
                    "UPDATE financial_table_mappings SET evidence = :evidence, sample_table_ids = :sample_ids, "
                    "table_count = :table_count, header_row = COALESCE(header_row, :header_row) WHERE id = :id"
                ),
                {
                    "evidence": json.dumps(evidence), "sample_ids": json.dumps(group["sample_table_ids"]),
                    "table_count": group["table_count"], "header_row": group["header_row"], "id": existing["id"],
                },
            )
            mapping_id = existing["id"]
            review_status = existing["review_status"]

        results.append(
            {
                "mapping_id": mapping_id,
                "table_signature": sig,
                "source_id": group["source_id"],
                "table_count": group["table_count"],
                "headers": headers_display,
                "review_status": review_status,
                "can_determine_amount": can_determine_amount,
                "can_determine_currency": can_determine_currency,
            }
        )

    return results
