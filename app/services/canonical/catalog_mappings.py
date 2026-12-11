"""Этап G5B, раздел 2: per-(source, field) профиль извлечения значения из
Pyrus catalog-полей ({item_id, item_ids, headers, values, rows} — раздел
G5A, docs/ARCHITECTURE.md "2026-08-25"). Каждый catalog-field встреченный при
извлечении получает строку в catalog_field_mappings; review_status решает,
допустимо ли использовать извлечённое значение в подтверждённых
управленческих/финансовых витринах (раздел 2, пункты 4-6):

- verified/probable — используется извлечение по mapping.canonical_value_column
  (после ручной проверки), pending/ambiguous/incorrect — используется
  запасной эвристический выбор (первое непустое значение) ТОЛЬКО для
  отображения/аудита, НЕ для подтверждённых сумм и группировок (это решают
  вызывающие витрины/сервисы через фильтр по review_status, не эта функция)."""

import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.canonical import CatalogFieldMapping
from app.services.canonical.parsing import value_to_text

REVIEW_STATUSES = ("verified", "probable", "ambiguous", "incorrect", "pending_review")


def is_catalog_shape(raw: object) -> bool:
    return isinstance(raw, dict) and "values" in raw and "headers" in raw


def get_or_create_catalog_field_mapping(
    db: Session,
    *,
    source_id: int,
    pyrus_field_id: int,
    field_name: str | None,
    canonical_entity: str,
    headers: list,
    values: list,
) -> CatalogFieldMapping:
    mapping = db.execute(
        select(CatalogFieldMapping).where(
            CatalogFieldMapping.source_id == source_id,
            CatalogFieldMapping.pyrus_field_id == pyrus_field_id,
        )
    ).scalar_one_or_none()

    if mapping is None:
        mapping = CatalogFieldMapping(
            source_id=source_id,
            pyrus_field_id=pyrus_field_id,
            field_name=field_name,
            canonical_entity=canonical_entity,
            headers=headers,
            canonical_value_column=None,
            additional_identifier_columns=[],
            sample_values=list(values) if values else [],
            mapping_version=1,
            review_status="pending_review",
            occurrences=1,
        )
        db.add(mapping)
        db.flush()
        return mapping

    mapping.occurrences += 1
    # headers/sample_values обновляются только пока mapping не прошёл
    # проверку — после review сохраняем то, что видел проверяющий.
    if mapping.review_status == "pending_review":
        if headers and not mapping.headers:
            mapping.headers = headers
        if values and any(v for v in values):
            # Обновляем на непустой пример строки — первая встреченная строка
            # часто пустая (см. docs/ARCHITECTURE.md), полезнее хранить строку,
            # где реально видно заполнение колонок.
            mapping.sample_values = list(values)
    return mapping


def extract_catalog_aware_text(
    db: Session,
    *,
    source_id: int,
    pyrus_field_id: int,
    field_name: str | None,
    canonical_entity: str,
    raw_value: object,
) -> tuple[str | None, str]:
    """Возвращает (текст, review_status). Для НЕ-catalog значений
    review_status всегда "verified" — нет неоднозначности колонки, нечего
    проверять (раздел 2 касается только catalog-полей)."""
    if not isinstance(raw_value, dict) or not is_catalog_shape(raw_value):
        return value_to_text(raw_value), "verified"

    raw_values = raw_value.get("values")
    raw_headers = raw_value.get("headers")
    values: list = raw_values if isinstance(raw_values, list) else []
    headers: list = raw_headers if isinstance(raw_headers, list) else []

    mapping = get_or_create_catalog_field_mapping(
        db,
        source_id=source_id,
        pyrus_field_id=pyrus_field_id,
        field_name=field_name,
        canonical_entity=canonical_entity,
        headers=headers,
        values=values,
    )

    text: str | None = None
    if mapping.canonical_value_column is not None and 0 <= mapping.canonical_value_column < len(values):
        candidate = values[mapping.canonical_value_column]
        if isinstance(candidate, str) and candidate.strip():
            text = candidate.strip()

    if text is None:
        # Эвристика (первое непустое значение) — используется как запасной
        # вариант ДО ручной проверки (pending_review/ambiguous/incorrect)
        # либо если у verified/probable записи почему-то нет выбранной
        # колонки. Само по себе НЕ повышает review_status.
        text = value_to_text(raw_value)

    return text, mapping.review_status


def audit_catalog_mappings(db: Session) -> list[dict]:
    """Раздел G5B/2, пункт 9-10: сводка по review_status — БЕЗ sample_values
    (не показывать значения каталога/названия контрагентов в обычном
    terminal-отчёте, только счётчики и метаданные полей)."""
    mappings = db.execute(select(CatalogFieldMapping)).scalars().all()
    return [
        {
            "id": m.id,
            "source_id": m.source_id,
            "pyrus_field_id": m.pyrus_field_id,
            "field_name": m.field_name,
            "canonical_entity": m.canonical_entity,
            "headers": m.headers,
            "review_status": m.review_status,
            "occurrences": m.occurrences,
            "canonical_value_column": m.canonical_value_column,
            "mapping_version": m.mapping_version,
        }
        for m in mappings
    ]


def list_mapping_reviews(db: Session, *, status: str | None = "pending_review") -> list[CatalogFieldMapping]:
    """Для ручной проверки — здесь sample_values ПОКАЗЫВАЕТСЯ намеренно:
    это инструмент для доверенного оператора, принимающего решение о
    canonical_value_column, показ примера — весь смысл проверки."""
    stmt = select(CatalogFieldMapping)
    if status:
        stmt = stmt.where(CatalogFieldMapping.review_status == status)
    return list(db.execute(stmt.order_by(CatalogFieldMapping.id)).scalars().all())


class MappingReviewError(Exception):
    pass


def approve_mapping(
    db: Session, *, mapping_id: int, canonical_value_column: int, reviewed_by: str, comment: str | None = None
) -> CatalogFieldMapping:
    mapping = db.get(CatalogFieldMapping, mapping_id)
    if mapping is None:
        raise MappingReviewError(f"catalog_field_mapping {mapping_id} не найден")
    if canonical_value_column < 0 or canonical_value_column >= len(mapping.headers or []):
        raise MappingReviewError(
            f"canonical_value_column={canonical_value_column} вне диапазона headers "
            f"(0..{len(mapping.headers or []) - 1})"
        )
    mapping.canonical_value_column = canonical_value_column
    mapping.review_status = "verified"
    mapping.review_comment = comment
    mapping.reviewed_by = reviewed_by
    mapping.reviewed_at = datetime.datetime.now(datetime.UTC)
    mapping.mapping_version += 1
    db.flush()
    return mapping


def reject_mapping(
    db: Session, *, mapping_id: int, status: str, reviewed_by: str, comment: str | None = None
) -> CatalogFieldMapping:
    if status not in ("ambiguous", "incorrect", "probable"):
        raise MappingReviewError(f"недопустимый статус отклонения: {status}")
    mapping = db.get(CatalogFieldMapping, mapping_id)
    if mapping is None:
        raise MappingReviewError(f"catalog_field_mapping {mapping_id} не найден")
    mapping.review_status = status
    mapping.review_comment = comment
    mapping.reviewed_by = reviewed_by
    mapping.reviewed_at = datetime.datetime.now(datetime.UTC)
    mapping.mapping_version += 1
    db.flush()
    return mapping
