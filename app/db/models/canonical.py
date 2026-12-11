"""Этап G5: единая каноническая бизнес-модель.

Дизайн обоснован в docs/ARCHITECTURE.md ("Этап G5 — канонический слой").
Кратко: business_processes/services/employees_or_roles/contract_facts НЕ
созданы как отдельные сущности — реальные данные (field_mappings, раздел
G5/4) не подтверждают их существование как независимых объектов в 28
синхронизированных источниках (нет отдельного поля "услуга"/"процесс",
contract_reference не встретился ни в одном source_field_mappings). Вместо
выдумывания пустых таблиц — текстовые поля на task_facts/financial_facts
и honest gap в отчёте. document_facts — не физическая таблица (уже есть
`documents`), см. app/services/canonical/views.py для readonly-обёртки.

Все денежные суммы — Numeric(18, 2) (Decimal в Python), НЕ Float. Валюты
разных сумм не складываются в один канонический total без явного правила
конвертации (курс+дата) — не реализовано в G5 (раздел 11 мастер-промпта:
"не конвертировать валюты без утверждённого курса").
"""

import datetime
import decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin


class BusinessDomain(Base, TimestampMixin):
    """Раздел G5/5: business_domains — из РЕАЛЬНЫХ значений
    PyrusSource.business_domain (Этап G1), не выдуманы заново."""

    __tablename__ = "business_domains"
    __table_args__ = (UniqueConstraint("name", name="uq_business_domain_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    source_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class LegalEntity(Base, TimestampMixin):
    """Собственные юридические лица компании (раздел G5/8) — отличаются от
    Counterparty полем is_own_entity; ключ ИНН(+КПП), раздел G5/7."""

    __tablename__ = "legal_entities"
    __table_args__ = (UniqueConstraint("inn", "kpp", name="uq_legal_entity_inn_kpp"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    inn: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    kpp: Mapped[str | None] = mapped_column(String(16), nullable=True)
    ogrn: Mapped[str | None] = mapped_column(String(20), nullable=True)
    raw_name: Mapped[str] = mapped_column(String(500), nullable=False)
    canonical_name: Mapped[str] = mapped_column(String(500), nullable=False)
    is_own_entity: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    match_status: Mapped[str] = mapped_column(String(16), default="unmatched", nullable=False)
    occurrences: Mapped[int] = mapped_column(Integer, default=1, nullable=False)


class Counterparty(Base, TimestampMixin):
    """Раздел G5/7: контрагенты — ключ ИНН(+КПП), доп. сигналы ОГРН/название.
    match_status: exact/probable/ambiguous/unmatched/conflict."""

    __tablename__ = "counterparties"
    __table_args__ = (UniqueConstraint("inn", "kpp", name="uq_counterparty_inn_kpp"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    inn: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    kpp: Mapped[str | None] = mapped_column(String(16), nullable=True)
    ogrn: Mapped[str | None] = mapped_column(String(20), nullable=True)
    raw_name: Mapped[str] = mapped_column(String(500), nullable=False)
    canonical_name: Mapped[str] = mapped_column(String(500), nullable=False)
    match_status: Mapped[str] = mapped_column(String(16), default="unmatched", nullable=False)
    occurrences: Mapped[int] = mapped_column(Integer, default=1, nullable=False)


class CounterpartyAlias(Base, TimestampMixin):
    """Раздел G5C/3: разные написания названия под ОДНИМ и тем же ИНН+КПП —
    'ООО Ромашка' / 'ООО «Ромашка»' / 'РОМАШКА, ООО' — это варианты
    названия ОДНОЙ сущности (name_alias), НЕ юридический конфликт по
    умолчанию (пересмотр raw-логики: одна историческая опечатка не должна
    навсегда помечать контрагента как conflict — см. docs/ARCHITECTURE.md,
    запись "2026-08-25 — пересмотр conflict logic"). review_status:
    auto_detected (по умолчанию, действие не требуется) | confirmed_alias
    (проверяющий подтвердил) | flagged_conflict (проверяющий счёл
    подозрительным — эскалирует родительский Counterparty.match_status)."""

    __tablename__ = "counterparty_aliases"
    __table_args__ = (
        UniqueConstraint("counterparty_id", "normalized_name", name="uq_counterparty_alias_name"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    counterparty_id: Mapped[int] = mapped_column(
        ForeignKey("counterparties.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_name: Mapped[str] = mapped_column(String(500), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(500), nullable=False)
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="SET NULL"), nullable=True
    )
    task_id: Mapped[int | None] = mapped_column(
        ForeignKey("pyrus_tasks.id", ondelete="SET NULL"), nullable=True
    )
    first_seen_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    occurrences: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    review_status: Mapped[str] = mapped_column(String(24), default="auto_detected", nullable=False)


class Department(Base, TimestampMixin):
    __tablename__ = "departments"
    __table_args__ = (UniqueConstraint("raw_name", name="uq_department_raw_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    raw_name: Mapped[str] = mapped_column(String(255), nullable=False)
    canonical_name: Mapped[str] = mapped_column(String(255), nullable=False)
    parent_department_id: Mapped[int | None] = mapped_column(
        ForeignKey("departments.id", ondelete="SET NULL"), nullable=True
    )


class CatalogFieldMapping(Base, TimestampMixin):
    """Раздел G5B/2: per-(source, field) профиль извлечения catalog-полей
    Pyrus (юр.лица/подразделения/контрагенты приходят как {item_id,
    item_ids, headers, values, rows} — раздел G5A, docs/ARCHITECTURE.md
    "2026-08-25"). Универсальный fallback ("первое непустое значение
    values") остаётся рабочим извлечением ДО ручной проверки, но только
    review_status=verified/probable допущены в подтверждённые управленческие
    и финансовые витрины (probable — с предупреждением, без юридически/
    финансово значимых объединений); ambiguous/incorrect/pending_review
    исключаются из витрин полностью (раздел G5B/2, пункты 4-6)."""

    __tablename__ = "catalog_field_mappings"
    __table_args__ = (
        UniqueConstraint("source_id", "pyrus_field_id", name="uq_catalog_mapping_source_field"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="CASCADE"), nullable=False, index=True
    )
    pyrus_field_id: Mapped[int] = mapped_column(Integer, nullable=False)
    field_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    canonical_entity: Mapped[str] = mapped_column(String(32), nullable=False)  # legal_entity|department|counterparty
    headers: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    canonical_value_column: Mapped[int | None] = mapped_column(Integer, nullable=True)
    additional_identifier_columns: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    sample_values: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    mapping_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    review_status: Mapped[str] = mapped_column(String(24), default="pending_review", nullable=False, index=True)
    review_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reviewed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    occurrences: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class CanonicalValueMapping(Base, TimestampMixin):
    """Раздел G5/5: generic raw->canonical crosswalk для полей, не требующих
    собственной таблицы-справочника (категория обращения, тип запроса и т.п.)."""

    __tablename__ = "canonical_value_mappings"
    __table_args__ = (
        UniqueConstraint("entity_type", "raw_value", name="uq_canonical_value_entity_raw"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    raw_value: Mapped[str] = mapped_column(String(500), nullable=False)
    canonical_value: Mapped[str] = mapped_column(String(500), nullable=False)
    occurrences: Mapped[int] = mapped_column(Integer, default=1, nullable=False)


class TaskFact(Base, TimestampMixin):
    """Раздел G5/9: одна строка на задачу. Фактический Pyrus-статус
    (pyrus_is_closed/is_archived/overdue/current_step) — приоритетнее
    AI-статуса (раздел G5/9: "Фактический Pyrus status имеет приоритет")."""

    __tablename__ = "task_facts"
    __table_args__ = (UniqueConstraint("task_id", name="uq_task_facts_task_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="SET NULL"), nullable=True, index=True
    )
    business_domain_id: Mapped[int | None] = mapped_column(
        ForeignKey("business_domains.id", ondelete="SET NULL"), nullable=True, index=True
    )
    legal_entity_id: Mapped[int | None] = mapped_column(
        ForeignKey("legal_entities.id", ondelete="SET NULL"), nullable=True
    )
    department_id: Mapped[int | None] = mapped_column(
        ForeignKey("departments.id", ondelete="SET NULL"), nullable=True
    )
    create_date: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_modified_date: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    due_date: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    close_date: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pyrus_is_closed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    pyrus_is_archived: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    pyrus_current_step: Mapped[int | None] = mapped_column(Integer, nullable=True)
    business_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    is_open: Mapped[bool | None] = mapped_column(Boolean, nullable=True, index=True)
    is_overdue: Mapped[bool | None] = mapped_column(Boolean, nullable=True, index=True)
    requester_raw: Mapped[str | None] = mapped_column(String(255), nullable=True)
    responsible_raw: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Раздел G5B/7 требует priority/request_type/canonical_category/
    # business_process/service/site_or_object_id/requester_role/
    # responsible_role — честный пробел: ни один из 28 источников (Этап
    # G5A field_mappings audit, 2026-08-24) не имеет canonical-полей для
    # этих сущностей. Колонки оставлены для forward-compat схемы, но
    # НИКОГДА не заполняются выдуманными значениями — см. docs/ARCHITECTURE.md.
    priority: Mapped[str | None] = mapped_column(String(32), nullable=True)
    request_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    canonical_category: Mapped[str | None] = mapped_column(String(255), nullable=True)
    business_process: Mapped[str | None] = mapped_column(String(255), nullable=True)
    service: Mapped[str | None] = mapped_column(String(255), nullable=True)
    site_or_object_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    requester_role: Mapped[str | None] = mapped_column(String(128), nullable=True)
    responsible_role: Mapped[str | None] = mapped_column(String(128), nullable=True)
    has_documents: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    document_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    comment_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    analysis_available: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    analysis_valid: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    data_quality_score: Mapped[decimal.Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    completeness: Mapped[decimal.Decimal | None] = mapped_column(Numeric(4, 3), nullable=True)
    freshness_status: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    computed_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class FinancialFact(Base, TimestampMixin):
    """Раздел G5/10: только из структурированных Pyrus-полей (field_mappings)
    или reconciled document cells — НЕ из свободного текста LLM. Суммы —
    Numeric(18,2), с исходным сырым значением и валютой отдельно (раздел 11:
    "не использовать float", "не конвертировать без курса")."""

    __tablename__ = "financial_facts"
    __table_args__ = (
        Index("ix_financial_facts_task_id", "task_id"),
        Index("ix_financial_facts_counterparty_id", "counterparty_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("pyrus_tasks.id", ondelete="CASCADE"), nullable=False)
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="SET NULL"), nullable=True
    )
    legal_entity_id: Mapped[int | None] = mapped_column(
        ForeignKey("legal_entities.id", ondelete="SET NULL"), nullable=True
    )
    # GATE D.3, бизнес-правило 3: юрлицо-плательщик — отдельная величина от
    # «нашего» юрлица, и по УЖЕ ОПЛАЧЕННЫМ задачам оно надёжнее, потому что
    # казначей корректирует его перед проведением платежа.
    payer_legal_entity_id: Mapped[int | None] = mapped_column(
        ForeignKey("legal_entities.id", ondelete="SET NULL"), nullable=True
    )
    counterparty_id: Mapped[int | None] = mapped_column(
        ForeignKey("counterparties.id", ondelete="SET NULL"), nullable=True
    )
    document_id: Mapped[int | None] = mapped_column(
        ForeignKey("documents.id", ondelete="SET NULL"), nullable=True
    )
    document_table_id: Mapped[int | None] = mapped_column(
        ForeignKey("document_tables.id", ondelete="SET NULL"), nullable=True
    )
    document_cell_id: Mapped[int | None] = mapped_column(
        ForeignKey("document_cells.id", ondelete="SET NULL"), nullable=True
    )
    # Text, не String(255): «Номер счета» — свободное текстовое поле формы,
    # и в реальных задачах туда вставляют целую строку счёта. Найдено живым
    # backfill формы 700001: 2 задачи из 12 047 несут в этом поле 400+
    # символов (текст счёта, продублированный трижды при вставке) и роняли
    # весь financial_fact задачи с StringDataRightTruncation. Тот же класс,
    # что уже исправлялся для field_mappings.pyrus_field_name (376 символов).
    # Обрезать номер счёта молча нельзя — это платёжный реквизит.
    document_number: Mapped[str | None] = mapped_column(Text, nullable=True)
    document_date: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    amount_raw: Mapped[str | None] = mapped_column(Text, nullable=True)
    amount_numeric: Mapped[decimal.Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    vat_raw: Mapped[str | None] = mapped_column(Text, nullable=True)
    vat_numeric: Mapped[decimal.Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    # paid_amount/outstanding_amount/cost_center/contract_reference — раздел
    # G5C/8 требует эти поля, но живой аудит (2026-08-24) подтвердил: 0 из
    # 28 источников имеют canonical field_mappings для них (см.
    # docs/ARCHITECTURE.md, "Этап G5 — канонический слой"). Колонки существуют
    # для forward-compat, но не заполняются без реального маппинга.
    paid_amount: Mapped[decimal.Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    outstanding_amount: Mapped[decimal.Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    cost_center: Mapped[str | None] = mapped_column(String(255), nullable=True)
    contract_reference: Mapped[str | None] = mapped_column(String(255), nullable=True)
    budget_item: Mapped[str | None] = mapped_column(String(255), nullable=True)
    payment_due_date: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    payment_date: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # GATE D.3, бизнес-правило 14: «номер ПП + дата ПП» — надёжный ключ
    # подтверждения оплаты внутри Pyrus. Номер платёжного поручения
    # появляется только после того, как платёж реально сформирован
    # казначеем, поэтому это более сильный признак, чем закрытие задачи
    # (правило 11: closed/archived НЕ означает paid).
    payment_order_number: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Сверка с tenant field reference переданного проекта external reporting system: роли
    # naznachenie/objekt использовались его витриной плана платежей, но в
    # текущем Hub канонических полей для них не было.
    payment_purpose: Mapped[str | None] = mapped_column(Text, nullable=True)
    site_object: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Плановая дата, которую проставляет казначей (напр. форма 700002,
    # поле «ПЛАНОВАЯ ДАТА ОПЛАТЫ СТАВИТ КАЗНАЧЕЙ») — это НЕ факт оплаты и
    # не срок из счёта, а третья, отдельная величина.
    planned_payment_date: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    pyrus_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    business_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)  # "pyrus_field" | "document_cell"
    source_reference: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Раздел G5C/9-10: source precedence + reconciliation. G5 реализует
    # reconciliation ТОЛЬКО для pyrus_field-фактов (единственный реально
    # построенный источник — см. docs/ARCHITECTURE.md "financial reconciliation
    # scope"); сверка с document_cell НЕ построена (нет проверенного
    # маппинга "какая колонка таблицы — это сумма"), поэтому
    # reconciliation_status="not_applicable" честно, а не "reconciled".
    reconciliation_status: Mapped[str] = mapped_column(String(32), default="not_applicable", nullable=False)
    validation_status: Mapped[str] = mapped_column(String(32), default="unvalidated", nullable=False)
    provenance_link_id: Mapped[int | None] = mapped_column(
        ForeignKey("provenance_links.id", ondelete="SET NULL"), nullable=True
    )
    computed_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DataQualityFact(Base, TimestampMixin):
    __tablename__ = "data_quality_facts"
    __table_args__ = (UniqueConstraint("task_id", name="uq_data_quality_facts_task_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("pyrus_tasks.id", ondelete="CASCADE"), nullable=False)
    score: Mapped[decimal.Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    quality_level: Mapped[str] = mapped_column(String(16), default="unknown", nullable=False)
    missing_fields: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    invalid_fields: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    conflicts: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    has_business_status: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    has_due_date: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    has_responsible: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    has_valid_amount: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    has_currency: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    has_counterparty: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    freshness_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    freshness_warning: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    reconciliation_warning: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    ruleset_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    computed_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ProvenanceLink(Base, TimestampMixin):
    """Раздел G5/30: dashboard number -> data mart -> canonical fact ->
    task/document -> Pyrus source -> field/page/sheet/cell. Одна строка —
    одна связь canonical-факта с его источником."""

    __tablename__ = "provenance_links"

    id: Mapped[int] = mapped_column(primary_key=True)
    canonical_entity_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # This generic key may contain an internal row id or an external Pyrus id.
    # External identifiers are not bounded by PostgreSQL INT4.
    canonical_entity_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)  # task_field|document_cell|document_fragment
    # Раздел G5-финал/13: живой EXPLAIN ANALYZE на metric lineage показал
    # 2.1с/261k buffer hits — EXISTS(...WHERE pl.task_id = tf.task_id) делал
    # Seq Scan без индекса на task_id (был индекс только на canonical_entity_*).
    task_id: Mapped[int | None] = mapped_column(
        ForeignKey("pyrus_tasks.id", ondelete="CASCADE"), nullable=True, index=True
    )
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"), nullable=True)
    pyrus_field_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    page: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sheet: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cell_address: Mapped[str | None] = mapped_column(String(16), nullable=True)


class FinancialTableMapping(Base, TimestampMixin):
    """Этап G5-финал, раздел 7: per-source/per-document-table маппинг колонок
    финансовых таблиц (document_cells). Живой аудит (2026-08-25) показал:
    Document.detected_headers пуст для ВСЕХ 109 обработанных таблиц G4, а
    row_index=0 не всегда содержит реальные заголовки (пример: table_id=31
    — это трудовой договор с объединённой строкой заголовка документа, не
    финансовая таблица вовсе). table_signature группирует похожие таблицы
    (source_id + нормализованное имя листа + число колонок) — НЕ по каждому
    document_table_id отдельно (было бы 109 маппингов почти без переиспользования).

    review_status: verified (можно строить confirmed financial facts) |
    probable (только preview, НЕ в подтверждённом итоге) | ambiguous |
    not_applicable (таблица — не финансовый реестр вовсе, например договор)
    | rejected | pending_review (по умолчанию)."""

    __tablename__ = "financial_table_mappings"
    __table_args__ = (
        UniqueConstraint("source_id", "table_signature", name="uq_financial_table_mapping_signature"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="SET NULL"), nullable=True, index=True
    )
    document_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    table_signature: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    header_row: Mapped[int | None] = mapped_column(Integer, nullable=True)
    counterparty_column: Mapped[int | None] = mapped_column(Integer, nullable=True)
    legal_entity_column: Mapped[int | None] = mapped_column(Integer, nullable=True)
    amount_column: Mapped[int | None] = mapped_column(Integer, nullable=True)
    currency_column: Mapped[int | None] = mapped_column(Integer, nullable=True)
    vat_column: Mapped[int | None] = mapped_column(Integer, nullable=True)
    document_number_column: Mapped[int | None] = mapped_column(Integer, nullable=True)
    document_date_column: Mapped[int | None] = mapped_column(Integer, nullable=True)
    payment_date_column: Mapped[int | None] = mapped_column(Integer, nullable=True)
    due_date_column: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status_column: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mapping_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    review_status: Mapped[str] = mapped_column(String(24), default="pending_review", nullable=False, index=True)
    review_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reviewed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # evidence — заголовки/структура для проверки (НЕ финансовые значения,
    # раздел 8: "не выводи финансовые значения в отчёт" — то же правило и для БД).
    evidence: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    sample_table_ids: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    table_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class PaymentFact(Base, TimestampMixin):
    """GATE E.1: ОДНА ЗАДАЧА = ОДИН ПЛАТЁЖ.

    financial_facts остаётся как есть — это таблица фактов НА ПОЛЕ, и она
    нужна для lineage, сырых компонентов и аудита маппинга. Но считать по
    ней платежи нельзя: у формы с двумя денежными полями одна задача даёт
    два факта, и потребители складывали сумму с НДС, штраф с «к оплате»,
    ставку с новой ставкой. Объёмы зависят от подключённого tenant и не
    являются частью схемы.

    Действующее правило казначейства: одна задача Pyrus = один платёж,
    поэтому payment_sequence по умолчанию 1. Уникальность всё равно задана
    парой (task_id, payment_sequence) — если найдётся форма с доказанно
    несколькими платежами в одной задаче, модель это выдержит без миграции
    структуры.

    amount_total намеренно NULLABLE: когда несколько ненулевых денежных
    полей неразличимы, честнее не выдать сумму, чем выдать угаданную.
    Такая задача НЕ выпадает из выборок — у неё amount_resolution_status =
    AMBIGUOUS и полный список компонентов.
    """

    __tablename__ = "payment_facts"
    __table_args__ = (
        UniqueConstraint("task_id", "payment_sequence", name="uq_payment_facts_task_sequence"),
        Index("ix_payment_facts_task_id", "task_id"),
        Index("ix_payment_facts_source_id", "source_id"),
        Index("ix_payment_facts_payment_date", "payment_date"),
        Index("ix_payment_facts_status", "payment_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_tasks.id", ondelete="CASCADE"), nullable=False
    )
    payment_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="SET NULL"), nullable=True
    )
    form_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    amount_total: Mapped[decimal.Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(8), nullable=True)

    vat_rate: Mapped[str | None] = mapped_column(String(32), nullable=True)
    vat_amount: Mapped[decimal.Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    paid_amount: Mapped[decimal.Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    outstanding_amount: Mapped[decimal.Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    advance_amount: Mapped[decimal.Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    refund_amount: Mapped[decimal.Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)

    payment_date: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    planned_payment_date: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    due_date: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    payment_order_number: Mapped[str | None] = mapped_column(Text, nullable=True)
    payment_order_date: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    counterparty_id: Mapped[int | None] = mapped_column(
        ForeignKey("counterparties.id", ondelete="SET NULL"), nullable=True
    )
    counterparty_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    counterparty_inn: Mapped[str | None] = mapped_column(String(32), nullable=True)
    counterparty_kpp: Mapped[str | None] = mapped_column(String(32), nullable=True)
    payer_legal_entity_id: Mapped[int | None] = mapped_column(
        ForeignKey("legal_entities.id", ondelete="SET NULL"), nullable=True
    )
    payer_legal_entity_name: Mapped[str | None] = mapped_column(Text, nullable=True)

    expense_category: Mapped[str | None] = mapped_column(Text, nullable=True)
    cost_center: Mapped[str | None] = mapped_column(Text, nullable=True)
    site_object: Mapped[str | None] = mapped_column(Text, nullable=True)
    payment_purpose: Mapped[str | None] = mapped_column(Text, nullable=True)
    contract_number: Mapped[str | None] = mapped_column(Text, nullable=True)

    payment_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    current_step: Mapped[int | None] = mapped_column(Integer, nullable=True)
    current_approver: Mapped[str | None] = mapped_column(Text, nullable=True)

    # RESOLVED / AMBIGUOUS / NO_PAYMENT_AMOUNT
    amount_resolution_status: Mapped[str] = mapped_column(String(32), nullable=False)
    # Имя применённого правила (SINGLE_PAYMENT_TOTAL, TAX_PLUS_PENALTY, ...)
    amount_resolution_rule: Mapped[str | None] = mapped_column(String(48), nullable=True)
    reason_code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    mapping_version: Mapped[str] = mapped_column(String(32), nullable=False)

    validation_status: Mapped[str] = mapped_column(String(32), nullable=False, default="valid")
    reconciliation_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    confidence: Mapped[decimal.Decimal | None] = mapped_column(Numeric(4, 3), nullable=True)
    provenance: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    computed_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PaymentFactComponent(Base, TimestampMixin):
    """Денежные поля, из которых собран (или не собран) платёж.

    Существует именно для того, чтобы неоднозначность была ВИДНА, а не
    спрятана: когда amount_total=NULL, здесь лежат все конкурирующие
    значения с их ролями и причиной исключения.
    """

    __tablename__ = "payment_fact_components"
    __table_args__ = (
        Index("ix_payment_fact_components_payment_fact_id", "payment_fact_id"),
        Index("ix_payment_fact_components_task_id", "task_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    payment_fact_id: Mapped[int] = mapped_column(
        ForeignKey("payment_facts.id", ondelete="CASCADE"), nullable=False
    )
    task_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_tasks.id", ondelete="CASCADE"), nullable=False
    )
    financial_fact_id: Mapped[int | None] = mapped_column(
        ForeignKey("financial_facts.id", ondelete="SET NULL"), nullable=True
    )
    source_reference: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pyrus_field_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    field_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    normalized_value: Mapped[decimal.Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    semantic_role: Mapped[str] = mapped_column(String(32), nullable=False)
    included_in_total: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    exclusion_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    mapping_method: Mapped[str | None] = mapped_column(String(32), nullable=True)
    confidence: Mapped[decimal.Decimal | None] = mapped_column(Numeric(4, 3), nullable=True)
    provenance: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
