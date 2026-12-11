"""Этап G5, раздел 9/10: end-to-end извлечение canonical-фактов из
синтетической задачи + field_mappings — task_facts/financial_facts/
provenance_links, currency остаётся NULL (раздел 6 — честный пробел)."""

import datetime
import decimal
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.enums import SourceType
from app.db.models.canonical import FinancialFact, ProvenanceLink, TaskFact
from app.db.models.field_mapping import FieldMapping
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask
from app.services.canonical.dimensions import sync_business_domains
from app.services.canonical.extraction import extract_task_canonical_facts


def _settings() -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[arg-type]
        pyrus_auth_url="https://accounts.pyrus.test/api/v4/auth",
        pyrus_login="bot@example.com",
        pyrus_security_key="secret",
    )


def _make_source_with_mappings(db: Session) -> PyrusSource:
    source = PyrusSource(
        pyrus_source_id=str(uuid.uuid4().int % 90_000 + 1000),
        name="Тестовый финансовый источник",
        source_type=SourceType.FORM,
        business_domain="Финансы и платежи",
        enabled=True,
    )
    db.add(source)
    db.flush()

    mappings = [
        (1, "Контрагент", "text", "counterparty"),
        (2, "ИНН", "text", "counterparty_inn"),
        (3, "Сумма", "money", "amount"),
        (4, "Ответственный", "text", "responsible"),
    ]
    for field_id, name, ftype, canonical in mappings:
        db.add(
            FieldMapping(
                source_id=source.id, pyrus_field_id=field_id, pyrus_field_name=name,
                pyrus_field_type=ftype, canonical_field=canonical, transformation="direct",
                mapping_version=1, review_status="auto_detected",
            )
        )
    db.flush()
    return source


def _make_task(db: Session, *, amount_value: object) -> PyrusTask:
    task_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    now = datetime.datetime.now(datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=task_id,
        form_id=1,
        create_date=now,
        last_modified_date=now,
        current_step=1,
        first_seen_at=now,
        last_seen_at=now,
        is_archived=False,
        normalized_payload={
            "id": task_id,
            "fields": [
                {"id": 1, "name": "Контрагент", "type": "text", "value": 'ООО "Тестовый Контрагент"'},
                {"id": 2, "name": "ИНН", "type": "text", "value": "7000000001"},
                {"id": 3, "name": "Сумма", "type": "money", "value": amount_value},
                {"id": 4, "name": "Ответственный", "type": "text", "value": "Иванов И.И."},
            ],
            "comments": [],
        },
    )
    db.add(task)
    db.flush()
    return task


def test_extraction_creates_task_fact_with_factual_status(db_session: Session) -> None:
    source = _make_source_with_mappings(db_session)
    sync_business_domains(db_session)
    task = _make_task(db_session, amount_value=150000)

    task_fact = extract_task_canonical_facts(db_session, task, source, _settings())

    assert task_fact.task_id == task.id
    assert task_fact.business_status == "open"
    assert task_fact.pyrus_is_closed is False
    assert task_fact.responsible_raw == "Иванов И.И."
    assert task_fact.business_domain_id is not None


def test_extraction_creates_financial_fact_with_decimal_amount(db_session: Session) -> None:
    source = _make_source_with_mappings(db_session)
    task = _make_task(db_session, amount_value=150000)

    extract_task_canonical_facts(db_session, task, source, _settings())

    fact = db_session.execute(select(FinancialFact).where(FinancialFact.task_id == task.id)).scalar_one()
    assert fact.amount_numeric == decimal.Decimal(150000)
    assert isinstance(fact.amount_numeric, decimal.Decimal)
    assert fact.currency is None  # честный пробел — не выдумывается
    assert fact.counterparty_id is not None
    assert fact.validation_status == "valid"


def test_extraction_creates_provenance_links(db_session: Session) -> None:
    source = _make_source_with_mappings(db_session)
    task = _make_task(db_session, amount_value=99000)

    extract_task_canonical_facts(db_session, task, source, _settings())

    links = db_session.execute(
        select(ProvenanceLink).where(ProvenanceLink.task_id == task.id)
    ).scalars().all()
    entity_types = {link.canonical_entity_type for link in links}
    assert "counterparty" in entity_types
    assert "financial_fact" in entity_types
    for link in links:
        assert link.pyrus_field_id is not None


def test_extraction_handles_invalid_amount_gracefully(db_session: Session) -> None:
    source = _make_source_with_mappings(db_session)
    task = _make_task(db_session, amount_value="не число")

    extract_task_canonical_facts(db_session, task, source, _settings())

    fact = db_session.execute(select(FinancialFact).where(FinancialFact.task_id == task.id)).scalar_one()
    assert fact.amount_numeric is None
    assert fact.validation_status == "invalid_amount"


def test_extraction_is_idempotent(db_session: Session) -> None:
    source = _make_source_with_mappings(db_session)
    task = _make_task(db_session, amount_value=50000)

    extract_task_canonical_facts(db_session, task, source, _settings())
    extract_task_canonical_facts(db_session, task, source, _settings())

    task_facts = db_session.execute(select(TaskFact).where(TaskFact.task_id == task.id)).scalars().all()
    financial_facts = db_session.execute(select(FinancialFact).where(FinancialFact.task_id == task.id)).scalars().all()
    assert len(task_facts) == 1
    assert len(financial_facts) == 1


def test_extraction_repeated_backfill_does_not_duplicate_provenance_links(db_session: Session) -> None:
    """Раздел G5C-финал: реальный баг найден при отладке metric lineage —
    повторный backfill плодил дубликаты ProvenanceLink (371 512 строк при
    60 481 уникальных на бою). _upsert_provenance_link() должен делать
    извлечение идемпотентным и по этой таблице тоже, не только по
    task_facts/financial_facts."""
    source = _make_source_with_mappings(db_session)
    task = _make_task(db_session, amount_value=75000)

    for _ in range(5):
        extract_task_canonical_facts(db_session, task, source, _settings())

    links = db_session.execute(
        select(ProvenanceLink).where(ProvenanceLink.task_id == task.id)
    ).scalars().all()
    # Уникальность по (entity_type, entity_id, task_id, field_id) —
    # 5 повторных запусков не должны создать 5 копий одной и той же связи.
    keys = {(link.canonical_entity_type, link.canonical_entity_id, link.task_id, link.pyrus_field_id) for link in links}
    assert len(links) == len(keys), "повторный backfill создал дубликаты ProvenanceLink"


def test_extraction_without_source_still_creates_task_fact(db_session: Session) -> None:
    task = _make_task(db_session, amount_value=1000)
    task_fact = extract_task_canonical_facts(db_session, task, None, _settings())
    assert task_fact.source_id is None
    assert task_fact.business_status == "open"


def test_currency_is_populated_from_field_mapping_money_currency(db_session: Session) -> None:
    """GATE D: живым тестом подтверждено на форме 700006 — money-поле
    несёт field.info.currency в шаблоне формы; field_mapping.py захватывает
    это в FieldMapping.money_currency, extraction.py теперь его читает
    вместо жёсткого None."""
    source = _make_source_with_mappings(db_session)
    amount_mapping = db_session.execute(
        select(FieldMapping).where(FieldMapping.source_id == source.id, FieldMapping.pyrus_field_id == 3)
    ).scalar_one()
    amount_mapping.money_currency = "RUB"
    db_session.flush()
    task = _make_task(db_session, amount_value=1000)

    extract_task_canonical_facts(db_session, task, source, _settings())

    fact = db_session.execute(select(FinancialFact).where(FinancialFact.task_id == task.id)).scalar_one()
    assert fact.currency == "RUB"


def test_requester_raw_falls_back_to_task_level_author(db_session: Session) -> None:
    """GATE D: приоритет 1 из мастер-промпта — многие формы (напр. 700006
    "Согласование платежа") не имеют отдельного поля-инициатора вообще;
    task["author"] (верхний уровень payload) заполнен всегда."""
    source = _make_source_with_mappings(db_session)
    task_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    now = datetime.datetime.now(datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=task_id, form_id=1, create_date=now, last_modified_date=now,
        current_step=1, first_seen_at=now, last_seen_at=now, is_archived=False,
        normalized_payload={
            "id": task_id,
            "author": {"first_name": "Елена", "last_name": "Петрова", "email": "user.one@example.test"},
            "fields": [{"id": 3, "name": "Сумма", "type": "money", "value": 1000}],
            "comments": [],
        },
    )
    db_session.add(task)
    db_session.flush()

    task_fact = extract_task_canonical_facts(db_session, task, source, _settings())
    assert task_fact.requester_raw == "Елена Петрова"


def test_vat_amount_extracted_from_money_field_not_rate_choice_field(db_session: Session) -> None:
    """GATE D acceptance case (форма 700006): "Ставка НДС" (choice) и
    "Сумма НДС" (money) должны давать РАЗНЫЕ canonical_field, иначе
    vat_numeric молча теряется (parse_decimal на choice-словаре -> None)."""
    source = _make_source_with_mappings(db_session)
    db_session.add(
        FieldMapping(
            source_id=source.id, pyrus_field_id=5, pyrus_field_name="Ставка НДС",
            pyrus_field_type="multiple_choice", canonical_field="vat_rate", transformation="direct",
            mapping_version=1, review_status="auto_detected",
        )
    )
    db_session.add(
        FieldMapping(
            source_id=source.id, pyrus_field_id=27, pyrus_field_name="Сумма НДС",
            pyrus_field_type="money", canonical_field="vat_amount", transformation="money.amount",
            mapping_version=1, review_status="auto_detected",
        )
    )
    db_session.flush()

    task_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    now = datetime.datetime.now(datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=task_id, form_id=1, create_date=now, last_modified_date=now,
        current_step=1, first_seen_at=now, last_seen_at=now, is_archived=False,
        normalized_payload={
            "id": task_id,
            "fields": [
                {"id": 1, "name": "Контрагент", "type": "text", "value": 'ООО "Тест"'},
                {"id": 3, "name": "Сумма", "type": "money", "value": 1000},
                {"id": 5, "name": "Ставка НДС", "type": "multiple_choice",
                 "value": {"choice_id": 6, "choice_names": ["Без НДС"]}},
                {"id": 27, "name": "Сумма НДС", "type": "money", "value": 0},
            ],
            "comments": [],
        },
    )
    db_session.add(task)
    db_session.flush()

    extract_task_canonical_facts(db_session, task, source, _settings())

    fact = db_session.execute(select(FinancialFact).where(FinancialFact.task_id == task.id)).scalar_one()
    assert fact.vat_numeric == decimal.Decimal(0)


def test_counterparty_catalog_item_resolves_inn_from_synced_catalog(db_session: Session) -> None:
    """GATE D acceptance case (форма 700006, задача 7000000001): поле
    "Контрагент" — catalog-значение без отдельного поля ИНН на форме; ИНН
    должен разрешаться из уже синхронизированной строки справочника по
    item_id (точное совпадение, не по названию)."""
    from app.db.models.canonical import Counterparty
    from app.db.models.catalog import PyrusCatalog, PyrusCatalogItem, PyrusCatalogLink

    source = PyrusSource(
        pyrus_source_id=str(uuid.uuid4().int % 90_000 + 1000),
        name="Согласование платежа (тест)", source_type=SourceType.FORM,
        business_domain="Финансы и платежи", enabled=True,
    )
    db_session.add(source)
    db_session.flush()
    # catalog_id/pyrus_item_id — синтетические (не реальные 700017/
    # 7000000001): db_session оборачивает РЕАЛЬНУЮ dev-БД в SAVEPOINT, а
    # реальный каталог 700017 уже синхронизирован live этой же сессией
    # (sync-catalogs) — совпадение с реальным catalog_id падает на
    # ix_pyrus_catalogs_catalog_id UniqueViolation.
    fake_catalog_id = uuid.uuid4().int % 900_000 + 1000
    fake_item_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    db_session.add(
        FieldMapping(
            source_id=source.id, pyrus_field_id=32, pyrus_field_name="Контрагент",
            pyrus_field_type="catalog", canonical_field="counterparty", transformation="direct",
            mapping_version=1, review_status="auto_detected", catalog_ref_id=fake_catalog_id,
        )
    )
    db_session.add(
        FieldMapping(
            source_id=source.id, pyrus_field_id=4, pyrus_field_name="Сумма",
            pyrus_field_type="money", canonical_field="amount", transformation="money.amount",
            mapping_version=1, review_status="auto_detected", money_currency="RUB",
        )
    )
    db_session.flush()

    catalog = PyrusCatalog(catalog_id=fake_catalog_id, name="Контрагенты")
    db_session.add(catalog)
    db_session.flush()
    now = datetime.datetime.now(datetime.UTC)
    item = PyrusCatalogItem(
        catalog_id=catalog.id, pyrus_item_id=fake_item_id,
        values=["TEST-CODE-001", "sample supplier", "7000000001"],
        content_hash="x", first_seen_at=now, last_seen_at=now,
    )
    db_session.add(item)
    db_session.flush()

    task_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    task = PyrusTask(
        pyrus_task_id=task_id, form_id=700006, create_date=now, last_modified_date=now,
        current_step=1, first_seen_at=now, last_seen_at=now, is_archived=False,
        normalized_payload={
            "id": task_id,
            "fields": [
                {
                    "id": 32, "name": "Контрагент", "type": "catalog",
                    "value": {
                        "item_id": fake_item_id, "item_ids": [fake_item_id],
                        "headers": ["Id", "Name", "INN"],
                        "values": ["TEST-CODE-001", "sample supplier", "7000000001"],
                    },
                },
                {"id": 4, "name": "Сумма", "type": "money", "value": 1000},
            ],
            "comments": [],
        },
    )
    db_session.add(task)
    db_session.flush()

    extract_task_canonical_facts(db_session, task, source, _settings())

    fact = db_session.execute(select(FinancialFact).where(FinancialFact.task_id == task.id)).scalar_one()
    counterparty = db_session.get(Counterparty, fact.counterparty_id)
    assert counterparty is not None
    assert counterparty.inn == "7000000001"

    link = db_session.execute(
        select(PyrusCatalogLink).where(PyrusCatalogLink.task_id == task.id)
    ).scalar_one()
    assert link.catalog_item_id == item.id
    assert link.mapping_method == "catalog_item_id"
    assert link.confidence == 1.0
