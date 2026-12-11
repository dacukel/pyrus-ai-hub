"""GATE E.4D.1C, разделы 2/6/11/12/13: профили выгрузки.

DATA SCOPE И LAYOUT — РАЗНЫЕ ВЕЩИ. Владелец вправе попросить «все платежи
в привычном виде старой книги»: набор СТРОК при этом определяется
областью данных, а набор КОЛОНОК — раскладкой. Раньше это было связано, и
просьба про удобный вид молча сужала данные до того, что нашёл старый
макрос. Здесь параметры независимы: layout не влияет на состав строк,
data_scope не переименовывает колонки.

LEGACY-КОЛОНКИ НЕ СКРЫВАЮТ СЕМАНТИКУ. Сверка с XLSM показала, что две
колонки старой книги перегружены:

  «В бюджете?..»  — в одной колонке И статус бюджета (В бюджете / Вне
                    бюджета / Не выбрано), И регулярность платежа
                    (Регулярные / Регулярные(автоматические) /
                    Нерегулярные). Это разные бизнес-поля;
  «Этап»          — номер шага СКЛЕЕН с ролью или фамилией
                    («5 Бухгалтер по затратам общепит», «4 Иванов»).

Совместимая раскладка их воспроизводит — иначе она несовместима, — но
каждая такая колонка объявляет свою перегруженность в LEGACY_SEMANTICS,
и рядом всегда есть канонические поля, где значения разделены.
"""

from __future__ import annotations

from typing import Any

# --- области данных (раздел 2) --------------------------------------------

SCOPE_CANONICAL_OWNER_ALL = "canonical_owner_all"
SCOPE_XLSM_CONFIGURED_FORMS = "xlsm_configured_forms"
SCOPE_EXPLICIT_SOURCE_IDS = "explicit_source_ids"
SCOPE_EXPLICIT_FORM_IDS = "explicit_form_ids"

SUPPORTED_DATA_SCOPES = (
    SCOPE_CANONICAL_OWNER_ALL,
    SCOPE_XLSM_CONFIGURED_FORMS,
    SCOPE_EXPLICIT_SOURCE_IDS,
    SCOPE_EXPLICIT_FORM_IDS,
)

# --- раскладки -------------------------------------------------------------

LAYOUT_CANONICAL = "canonical"
LAYOUT_XLSM = "xlsm_v2_1_compatible"
SUPPORTED_LAYOUTS = (LAYOUT_CANONICAL, LAYOUT_XLSM)

#: Tenant-specific export scopes must be supplied through explicit source IDs
#: or a reviewed tenant configuration. The public distribution intentionally
#: ships no real form IDs.
XLSM_CONFIGURED_FORM_IDS: tuple[int, ...] = ()

# --- листы книги (раздел 5) ------------------------------------------------

SHEET_PAYMENTS = "Платежи"
SHEET_CANONICAL = "Канонические данные"
SHEET_PROVENANCE = "Провенанс"
SHEET_FILTERS = "Фильтры"
SHEET_COVERAGE = "Покрытие"
SHEET_DISCREPANCIES = "Расхождения"

SHEET_ORDER = (
    SHEET_PAYMENTS, SHEET_CANONICAL, SHEET_PROVENANCE,
    SHEET_FILTERS, SHEET_COVERAGE, SHEET_DISCREPANCIES,
)

# --- раскладка старой книги (раздел 6) ------------------------------------
#
# (колонка книги, каноническое поле, ограничение семантики)

LEGACY_SEMANTICS_OVERLOADED_BUDGET = (
    "Колонка объединяет ДВА разных поля: статус бюджета и регулярность "
    "платежа — в зависимости от формы. Канонически они разделены на "
    "budget_status и payment_regularity."
)
LEGACY_SEMANTICS_STAGE = (
    "Значение склеивает номер шага с ролью или фамилией. Канонически "
    "разделено на current_step_number и current_step_name."
)
LEGACY_SEMANTICS_APPROVER = (
    "Колонка старой книги не гарантирует, что это ТЕКУЩИЙ согласующий: "
    "она может содержать роль из шаблона маршрута. Канонические поля — "
    "current_approver, last_approved_by, legacy_approver_raw."
)

XLSM_LAYOUT: tuple[tuple[str, str, str | None], ...] = (
    ("Тип перевода", "source_name", None),
    ("Дата платежки", "payment_date", None),
    ("№ платежки", "payment_order_number", None),
    ("Сумма", "amount", None),
    ("Назначение", "payment_purpose", None),
    ("Объект", "site_object", None),
    ("Инициатор платежа", "initiator_display", None),
    ("Этап", "legacy_stage_raw", LEGACY_SEMANTICS_STAGE),
    ("Получатель", "counterparty_display_name", None),
    ("Плательщик/счет", "payer_legal_entity_display_name", None),
    ("Банк", "bank", None),
    ("Подписант", "signer", None),
    ("Ссылка", "pyrus_url", None),
    ("В бюджете?..", "legacy_budget_raw", LEGACY_SEMANTICS_OVERLOADED_BUDGET),
    ("Согласующий", "legacy_approver_raw", LEGACY_SEMANTICS_APPROVER),
)

#: Канонический лист. Порядок осмысленный: идентификация, деньги, даты,
#: затем блоки с разделённой семантикой.
CANONICAL_COLUMNS: tuple[str, ...] = (
    "task_id", "form_id", "source_id", "source_name",
    "payment_date", "payment_due_date", "payment_order_number",
    "document_number", "amount", "currency", "payment_purpose", "site_object",
    "initiator_raw", "initiator_person", "initiator_person_id",
    "initiator_role", "initiator_source", "initiator_confidence",
    "counterparty_raw", "counterparty_display_name", "counterparty_id",
    "counterparty_inn", "counterparty_kpp", "counterparty_match_method",
    "counterparty_confidence", "counterparty_reason",
    "payer_legal_entity_raw", "payer_legal_entity_display_name",
    "payer_legal_entity_normalized_key", "payer_legal_entity_id",
    "payer_candidate_entity_ids", "payer_match_method", "payer_confidence",
    "payer_reason",
    "budget_status_raw", "budget_status",
    "payment_regularity_raw", "payment_regularity",
    "legacy_stage_raw", "current_step_number", "current_step_name",
    "current_step_name_source", "current_approver", "current_responsible",
    "last_approved_by", "legacy_approver_raw", "approver_reason",
    "approver_source", "approver_confidence",
    "bank", "bank_reason", "signer", "signer_reason",
    "payment_status", "validation_status", "reconciliation_status",
    "pyrus_url",
)

# --- поля, которых в Pyrus нет (раздел 10) --------------------------------

NOT_AVAILABLE = "NOT_AVAILABLE_IN_PYRUS_SCOPE"

#: Колонки старой книги, для которых в Pyrus нет источника данных вообще.
#: Они ОСТАЮТСЯ в файле: молча выкинуть запрошенную колонку хуже, чем
#: показать её пустой с указанием причины.
KNOWN_EMPTY_COLUMNS = {
    "bank": NOT_AVAILABLE,
    "signer": NOT_AVAILABLE,
}

# --- разбор перегруженных значений (раздел 11) ----------------------------

_BUDGET_VALUES = {
    "в бюджете": "В бюджете",
    "вне бюджета": "Вне бюджета",
    "не выбрано": "Не выбрано",
    "не выбрано.": "Не выбрано",
}
_REGULARITY_VALUES = {
    "регулярные": "Регулярные",
    "регулярные(автоматические)": "Регулярные (автоматические)",
    "регулярные (автоматические)": "Регулярные (автоматические)",
    "нерегулярные": "Нерегулярные",
}


def split_budget_and_regularity(raw: Any) -> tuple[str | None, str | None]:
    """Разделяет перегруженную колонку «В бюджете?..».

    Одно значение может быть либо статусом бюджета, либо регулярностью —
    но не тем и другим сразу. Возвращает (budget_status, regularity), где
    ненужная половина остаётся None, а не заполняется догадкой.
    """
    if raw is None:
        return None, None
    key = " ".join(str(raw).split()).strip().lower()
    if not key:
        return None, None
    if key in _BUDGET_VALUES:
        return _BUDGET_VALUES[key], None
    if key in _REGULARITY_VALUES:
        return None, _REGULARITY_VALUES[key]
    return None, None


def split_stage(raw: Any) -> tuple[int | None, str | None]:
    """Разделяет «Этап» на номер и текстовую часть.

    «5 Бухгалтер по затратам общепит» -> (5, "Бухгалтер по затратам
    общепит"). Текстовая часть НЕ считается названием шага: это может
    быть роль или фамилия исполнителя, и выдавать её за название маршрута
    нельзя — поэтому она возвращается отдельно, а current_step_name
    заполняется только настоящим названием из провенанса.
    """
    if raw is None:
        return None, None
    text_value = " ".join(str(raw).split()).strip()
    if not text_value:
        return None, None
    head, _, tail = text_value.partition(" ")
    if head.isdigit():
        return int(head), (tail.strip() or None)
    return None, text_value


def resolve_data_scope(
    scope: str,
    *,
    explicit_source_ids: list[int] | None = None,
    explicit_form_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Что именно попадёт в выборку. Ошибка — явная, а не молчаливая."""
    if scope not in SUPPORTED_DATA_SCOPES:
        return {
            "error": f"data_scope должен быть одним из {list(SUPPORTED_DATA_SCOPES)}, "
                     f"получено {scope!r}",
        }
    result: dict[str, Any] = {
        "data_scope_used": scope,
        "form_ids": None,
        "source_ids": None,
        "explanation": "",
    }
    if scope == SCOPE_CANONICAL_OWNER_ALL:
        result["explanation"] = (
            "Все платёжные источники, доступные владельцу по canonical governance."
        )
    elif scope == SCOPE_XLSM_CONFIGURED_FORMS:
        result["form_ids"] = list(XLSM_CONFIGURED_FORM_IDS)
        result["explanation"] = (
            "Только формы из листа «Настройки» старой книги — 15 штук. "
            "Это НЕ то же самое, что нашёл макрос: он опрашивал их по дате "
            "СОЗДАНИЯ задачи и по части форм не вернул ничего."
        )
    elif scope == SCOPE_EXPLICIT_SOURCE_IDS:
        if not explicit_source_ids:
            return {"error": "data_scope=explicit_source_ids требует explicit_source_ids"}
        result["source_ids"] = [int(x) for x in explicit_source_ids]
        result["explanation"] = "Явно перечисленные источники Hub."
    else:
        if not explicit_form_ids:
            return {"error": "data_scope=explicit_form_ids требует explicit_form_ids"}
        result["form_ids"] = [int(x) for x in explicit_form_ids]
        result["explanation"] = "Явно перечисленные формы Pyrus."
    return result


def layout_columns(layout: str) -> list[str]:
    if layout == LAYOUT_XLSM:
        return [name for name, _field, _sem in XLSM_LAYOUT]
    return list(CANONICAL_COLUMNS)


def layout_field_map(layout: str) -> dict[str, str]:
    """Колонка листа -> каноническое поле строки."""
    if layout == LAYOUT_XLSM:
        return {name: field for name, field, _sem in XLSM_LAYOUT}
    return {name: name for name in CANONICAL_COLUMNS}


def layout_limitations(layout: str) -> dict[str, str]:
    if layout != LAYOUT_XLSM:
        return {}
    return {name: sem for name, _f, sem in XLSM_LAYOUT if sem}
