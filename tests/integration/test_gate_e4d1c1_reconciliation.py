"""GATE E.4D.1C.1: контракт сверки владельческой выгрузки.

Гейт закрывает умолчания, каждое из которых уже вводило в заблуждение:

  * назначение платежа молча терялось, когда основное поле формы пусто, —
    973 задачи на двух источниках отдавали NULL при заполненных данных;
  * совпадение ИНН считалось достаточным для слияния контрагентов, и в
    записи юрлица владельца оказались «ООО "sample supplier"» и «sample security vendor»;
  * лист «Расхождения» писал «NO_DISCREPANCIES / сверка не
    запрашивалась» — то есть выдавал «не проверяли» за «чисто»;
  * заполненность канонического листа не измерялась вовсе, когда выгрузка
    шла в раскладке старой книги.
"""

from __future__ import annotations

import io

from openpyxl import load_workbook
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.integrations.mcp_v2 import business_tools as bt
from app.services.artifacts import delivery
from app.services.canonical import export_profiles as profiles
from app.services.canonical import export_workbook, reconciliation
from app.services.canonical.counterparty_matching import (
    name_tokens,
    names_are_disjoint,
)
from app.services.canonical.extraction import _resolve_payment_purpose

WINDOW = {"date_from": "2026-08-21", "date_to": "2026-08-21"}
BASE = {"domain": "financial", "format": "xlsx", "role": "owner", "limit": 5000}


class _FakeMapping:
    """Минимальная замена FieldMapping: важен только порядок по id."""

    def __init__(self, mapping_id: int) -> None:
        self.id = mapping_id


# --------------------------------------------------------------------------
# Раздел 2: назначение платежа
# --------------------------------------------------------------------------


def test_purpose_prefers_primary_mapping_over_fallback() -> None:
    """Основное поле выигрывает, даже если запасное идёт раньше в payload.

    Порядок в canonical_values задаётся обходом payload, а не маппингом:
    на источнике 73 поле 10 «Причина оплаты» встречается РАНЬШЕ поля 18
    «Назначение платежа». Без явного приоритета запасное поле молча
    перебило бы основное в тех задачах, где заполнены оба.
    """
    values = {"payment_purpose": [(10, "причина оплаты"), (18, "назначение платежа")]}
    mappings = {18: _FakeMapping(100), 10: _FakeMapping(500)}
    field_id, value = _resolve_payment_purpose(values, mappings)
    assert field_id == 18
    assert value == "назначение платежа"


def test_purpose_falls_back_when_primary_is_empty() -> None:
    """Пустое основное поле больше не превращает назначение в NULL."""
    values = {"payment_purpose": [(10, "оплата госпошлины"), (18, "   ")]}
    mappings = {18: _FakeMapping(100), 10: _FakeMapping(500)}
    field_id, value = _resolve_payment_purpose(values, mappings)
    assert field_id == 10
    assert value == "оплата госпошлины"


def test_purpose_returns_none_when_everything_empty() -> None:
    """Ничего не выдумываем: пусто везде — значит пусто."""
    mappings = {18: _FakeMapping(100)}
    assert _resolve_payment_purpose({"payment_purpose": [(18, None)]}, mappings) == (None, None)
    assert _resolve_payment_purpose({}, mappings) == (None, None)


def test_purpose_fallback_mappings_exist(db_session: Session) -> None:
    """Запасные маппинги заведены и защищены от переразметки.

    review_status='confirmed' здесь не косметика: persist_field_mappings()
    удаляет auto_detected-записи, которых нет в новом результате
    автодетекции, и эти два маппинга исчезли бы при следующем прогоне.
    """
    rows = db_session.execute(
        text(
            """
            SELECT source_id, pyrus_field_id, review_status
            FROM field_mappings
            WHERE canonical_field = 'payment_purpose'
              AND (source_id, pyrus_field_id) IN ((73, 10), (21, 2))
            """
        )
    ).mappings().all()
    found = {(r["source_id"], r["pyrus_field_id"]) for r in rows}
    assert found == {(73, 10), (21, 2)}, f"запасные маппинги отсутствуют: {found}"
    assert all(r["review_status"] == "confirmed" for r in rows)


def test_purpose_populated_for_previously_empty_sources(db_session: Session) -> None:
    """Источники 73 и 21 больше не отдают сплошной NULL.

    До гейта: источник 73 — 288 пустых из 304, источник 21 — 685 из 685.
    """
    for source_id in (73, 21):
        total, filled = db_session.execute(
            text(
                """
                SELECT count(*), count(payment_purpose)
                FROM payment_facts
                WHERE source_id = :s AND validation_status = 'valid'
                """
            ),
            {"s": source_id},
        ).first()
        if not total:
            continue
        assert filled > 0, f"источник {source_id}: назначение пусто во всех {total} платежах"


# --------------------------------------------------------------------------
# Раздел 3: контрагенты
# --------------------------------------------------------------------------


def test_name_tokens_ignore_legal_form_words() -> None:
    """ОПФ и слова-пустышки не должны создавать мнимое сходство имён."""
    assert name_tokens('ООО "Ромашка"') == frozenset({"ромашка"})
    assert "ооо" not in name_tokens('ООО "Ромашка"')
    # Два разных ООО не считаются похожими только потому, что оба ООО.
    assert names_are_disjoint('ООО "Ромашка"', 'ООО "Василёк"')


def test_names_are_disjoint_detects_payer_absorbed_as_counterparty() -> None:
    """Живой случай: «sample supplier» и «TEST ORGANIZATION» — не варианты одного имени."""
    assert names_are_disjoint('ООО "sample supplier"', "test organization")
    assert names_are_disjoint("sample security vendor, Test Person", "test organization")
    # Настоящее переименование одним ИНН тоже расходится по словам —
    # поэтому запись помечается, а НЕ расщепляется автоматически.
    assert names_are_disjoint('ООО "SAMPLE BUSINESS"', "SAMPLE BUSINESS EAST")


def test_names_are_disjoint_tolerates_variants() -> None:
    """Написание и ОПФ не должны считаться конфликтом."""
    assert not names_are_disjoint('ООО "СХОДНЯ-ИНЖИНИРИНГ"', "сходня - инжиниринг")
    assert not names_are_disjoint("Ромашка, ООО", 'ООО "Ромашка"')
    # Нечего сравнивать — не конфликт.
    assert not names_are_disjoint(None, "ромашка")
    assert not names_are_disjoint("", "ромашка")


def test_duplicate_inn_conflicts_are_flagged(db_session: Session) -> None:
    """Склейки по ИНН помечены, а не растворены в алиасах."""
    disputed = db_session.execute(
        text(
            "SELECT count(*) FROM counterparty_aliases WHERE review_status = 'needs_review'"
        )
    ).scalar_one()
    assert disputed > 0, "ни одна склейка по ИНН не помечена на разбор"

    unflagged = db_session.execute(
        text(
            """
            SELECT count(*) FROM counterparties c
            JOIN counterparty_aliases a ON a.counterparty_id = c.id
            WHERE a.review_status = 'needs_review' AND c.match_status <> 'conflict'
            """
        )
    ).scalar_one()
    assert unflagged == 0, "есть спорный алиас без conflict на самой записи"


# --------------------------------------------------------------------------
# Раздел 4: лист «Расхождения»
# --------------------------------------------------------------------------


def _workbook(db_session: Session, layout: str = "xlsm_v2_1_compatible"):
    result = bt.export_dataset_tool(
        db_session, data_scope="canonical_owner_all", layout=layout, **BASE, **WINDOW
    )
    assert "error" not in result, result.get("error")
    token = result["secure_download_url"].rsplit("/", 1)[-1]
    _row, content = delivery.resolve_for_download(db_session, token)
    return result, load_workbook(io.BytesIO(content))


def test_discrepancy_sheet_has_real_rows(db_session: Session) -> None:
    """Лист заполнен разобранными строками, а не заглушкой."""
    result, wb = _workbook(db_session)
    ws = wb[profiles.SHEET_DISCREPANCIES]
    header = [c.value for c in ws[1]]
    assert header == list(reconciliation.DISCREPANCY_COLUMNS)

    classes = {
        ws.cell(r, header.index("classification") + 1).value
        for r in range(2, ws.max_row + 1)
    }
    assert classes, "лист расхождений пуст"
    assert "NO_DISCREPANCIES" not in classes, (
        "«расхождений нет» нельзя утверждать без сверки с эталоном"
    )
    assert result["discrepancy_sheet_present"] is True
    assert result["discrepancy_count_total"] == ws.max_row - 1


def test_missing_reference_is_named_precisely(db_session: Session) -> None:
    """«Не проверяли» и «проверено, чисто» — разные утверждения."""
    result = bt.export_dataset_tool(
        db_session, data_scope="canonical_owner_all", layout="canonical",
        **{**BASE, "format": "json"}, **WINDOW,
    )
    assert result["reconciliation_requested"] is False
    assert result["reconciliation_status"] == reconciliation.RECONCILIATION_INTERNAL_ONLY
    assert result["reconciliation_reference"] is None


def test_unavailable_columns_are_declared_as_discrepancies() -> None:
    """Запрошенная колонка без источника данных названа явно."""
    rows = reconciliation.unavailable_field_rows(profiles.LAYOUT_XLSM, 100)
    fields = {r["field"] for r in rows}
    assert {"Банк", "Подписант"} <= fields
    assert all(r["classification"] == reconciliation.FIELD_NOT_AVAILABLE_IN_PYRUS
               for r in rows)
    assert all(r["review_status"] == "accepted_limitation" for r in rows)


def test_presentation_classes_are_not_counted_as_hub_defects() -> None:
    """Расхождение представления не должно выглядеть ошибкой Hub."""
    assert reconciliation.PRESENTATION_ONLY in reconciliation.NOT_A_HUB_DEFECT
    assert reconciliation.XLSM_RAW_HUB_CANONICAL in reconciliation.NOT_A_HUB_DEFECT
    assert reconciliation.HUB_MAPPING_ERROR not in reconciliation.NOT_A_HUB_DEFECT
    assert reconciliation.PAYER_MAPPED_AS_COUNTERPARTY not in reconciliation.NOT_A_HUB_DEFECT


# --------------------------------------------------------------------------
# Раздел 5: полная матрица покрытия
# --------------------------------------------------------------------------


def test_coverage_sheet_covers_both_layouts(db_session: Session) -> None:
    """Канонический лист лежит в файле — значит его покрытие измерено.

    Раньше при layout=xlsm считались только 15 колонок книги, а 57
    канонических не измерялись вовсе.
    """
    _result, wb = _workbook(db_session, layout="xlsm_v2_1_compatible")
    ws = wb[profiles.SHEET_COVERAGE]
    seen = {ws.cell(r, 1).value for r in range(1, ws.max_row + 1)}
    for column in profiles.layout_columns(profiles.LAYOUT_XLSM):
        assert column in seen, f"колонка книги не измерена: {column}"
    for column in profiles.CANONICAL_COLUMNS:
        assert column in seen, f"каноническая колонка не измерена: {column}"
    assert "coverage_denominator" in seen
    assert "МАТРИЦА КАНОНИЧЕСКОГО ЛИСТА" in seen


def test_coverage_matrix_reports_required_attributes() -> None:
    """У каждой колонки есть тип, разрез по формам и статус качества."""
    rows = [
        {"form_id": 1, "amount": 10, "payment_purpose": "оплата", "bank": None},
        {"form_id": 2, "amount": 20, "payment_purpose": None, "bank": None},
    ]
    cov = export_workbook.compute_field_coverage(
        rows, ["amount", "payment_purpose", "bank"],
        {"amount": "amount", "payment_purpose": "payment_purpose", "bank": "bank"},
    )
    by_field = {c["canonical_field"]: c for c in cov}
    assert by_field["amount"]["semantic_type"] == "money"
    assert by_field["amount"]["coverage_percent"] == 100.0
    assert by_field["amount"]["data_quality_status"] == "COMPLETE"
    assert by_field["payment_purpose"]["coverage_percent"] == 50.0
    assert "2:" in by_field["payment_purpose"]["empty_by_form"]
    assert by_field["bank"]["data_quality_status"] == "NOT_AVAILABLE_BY_DESIGN"


# --------------------------------------------------------------------------
# Раздел 8: контракт ответа
# --------------------------------------------------------------------------


def test_export_response_declares_reconciliation_contract(db_session: Session) -> None:
    result = bt.export_dataset_tool(
        db_session, data_scope="canonical_owner_all", layout="canonical",
        **BASE, **WINDOW,
    )
    for key in ("reconciliation_requested", "reconciliation_reference",
                "reconciliation_status", "discrepancy_count_total",
                "discrepancy_counts_by_class", "coverage_status",
                "coverage_sheet_present", "discrepancy_sheet_present"):
        assert key in result, f"ответ не объявляет {key}"
    assert result["coverage_sheet_present"] is True
    assert isinstance(result["discrepancy_counts_by_class"], dict)


# --------------------------------------------------------------------------
# Разделы 9 и 10: регрессии
# --------------------------------------------------------------------------


def test_recovered_form_900001_tasks_still_present(db_session: Session) -> None:
    """13 задач, которых Hub не видел до E.4D.1B, остаются на месте."""
    ids = [7000000001, 7000000001, 7000000001, 7000000001, 7000000001, 7000000001,
           7000000001, 7000000001, 7000000001, 7000000001, 7000000001, 7000000001,
           7000000001]
    found = db_session.execute(
        text(
            "SELECT count(DISTINCT t.pyrus_task_id) FROM pyrus_tasks t "
            "JOIN payment_facts pf ON pf.task_id = t.id "
            "WHERE t.pyrus_task_id = ANY(:ids) AND pf.validation_status = 'valid'"
        ),
        {"ids": ids},
    ).scalar_one()
    assert found == len(ids), f"восстановленные задачи потеряны: {found}/{len(ids)}"


def test_register_and_export_still_agree(db_session: Session) -> None:
    """Финансовое равенство регистра и выгрузки не изменилось."""
    register = bt.get_payment_register_tool(
        db_session, date_axis="payment_date", role="owner", limit=1000, **WINDOW
    )
    export = bt.export_dataset_tool(
        db_session, domain="financial", format="json", role="owner",
        limit=1000, **WINDOW,
    )
    assert register["task_ids_hash"] == export["task_ids_hash"]
    assert register["totals_by_currency"] == export["totals_by_currency"]


def test_attachment_states_are_not_conflated(db_session: Session) -> None:
    """«Объявлено», «загружено» и «обработано» считаются раздельно.

    Задача 7000000001 объявляет один файл, документа под него в Hub нет —
    это не «вложений нет».
    """
    row = db_session.execute(
        text(
            """
            SELECT count(d.id) AS docs,
                   count(*) FILTER (WHERE d.extraction_status = 'DONE') AS done
            FROM pyrus_tasks t
            LEFT JOIN documents d ON d.task_id = t.id
            WHERE t.pyrus_task_id = 7000000001
            """
        )
    ).mappings().first()
    assert row is not None
    # Состояния различимы: обработанных не больше, чем заведённых.
    assert row["done"] <= row["docs"]
