"""GATE D.3: обход значений полей задачи.

Живой найденный баг: в ЗАДАЧЕ дочерние поля секции type="title" лежат в
value.fields, а в ШАБЛОНЕ формы — в info.fields. Обходчик спускался только
в info.fields, поэтому каждое поле внутри любой title-секции было невидимо
для canonical extraction.

Обнаружено по расхождению между источниками: там, где «Номер платежного
поручения» лежит на верхнем уровне формы (источники 38/92), он извлекался
в 76% и 100% задач; там, где то же поле вложено в секцию «Данные оплаты»
(источники 69/51/21/45/59/73/82/81) — в 0 из 11 620.
"""

from app.services.canonical.payload_fields import extract_field_values

# Форма 700006, задача 7000000001 — реальная структура из живого payload.
_REAL_TITLE_SECTION_PAYLOAD = {
    "fields": [
        {"id": 4, "type": "money", "name": "Сумма", "value": 1000},
        {
            "id": 16,
            "type": "title",
            "name": "Данные оплаты",
            "value": {
                "checkmark": "unchecked",
                "fields": [
                    {"id": 17, "type": "date", "name": "Дата платежа", "parent_id": 16,
                     "value": "2025-07-15"},
                    {"id": 31, "type": "text", "name": "Номер платежного поручения",
                     "parent_id": 16, "value": "ПП-12345"},
                ],
            },
        },
    ]
}


def test_extracts_fields_nested_inside_title_section() -> None:
    values = extract_field_values(_REAL_TITLE_SECTION_PAYLOAD)
    assert values[17] == "2025-07-15"
    assert values[31] == "ПП-12345"


def test_still_extracts_top_level_fields() -> None:
    values = extract_field_values(_REAL_TITLE_SECTION_PAYLOAD)
    assert values[4] == 1000


def test_title_section_without_children_does_not_crash() -> None:
    payload = {"fields": [{"id": 19, "type": "title", "name": "Пусто", "value": {"checkmark": "unchecked"}}]}
    assert extract_field_values(payload) == {19: {"checkmark": "unchecked"}}


def test_form_link_nested_fields_still_walked() -> None:
    """info.fields (шаблонная форма вложенности) продолжает работать —
    исправление добавляет второй путь, а не заменяет первый."""
    payload = {
        "fields": [
            {
                "id": 11, "type": "form_link", "name": "Договор",
                "info": {"fields": [{"id": 111, "type": "text", "name": "Номер", "value": "Д-1"}]},
            }
        ]
    }
    assert extract_field_values(payload)[111] == "Д-1"


def test_deeply_nested_title_sections() -> None:
    payload = {
        "fields": [
            {
                "id": 1, "type": "title", "name": "Внешняя",
                "value": {"fields": [
                    {"id": 2, "type": "title", "name": "Внутренняя",
                     "value": {"fields": [{"id": 3, "type": "text", "name": "Глубокое", "value": "x"}]}},
                ]},
            }
        ]
    }
    assert extract_field_values(payload)[3] == "x"


def test_value_dict_without_fields_key_is_kept_as_value() -> None:
    """Обычное catalog-значение — dict без "fields": сохраняется как есть,
    рекурсия не срабатывает."""
    payload = {
        "fields": [
            {"id": 32, "type": "catalog", "name": "Контрагент",
             "value": {"item_id": 7000000001, "values": ["TEST-CODE-001", "sample supplier"]}},
        ]
    }
    values = extract_field_values(payload)
    assert values[32]["item_id"] == 7000000001
