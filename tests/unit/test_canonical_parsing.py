"""Этап G5, раздел 11: Decimal-парсинг сумм — не float."""

import decimal

from app.services.canonical.parsing import parse_datetime, parse_decimal, value_to_text


def test_parse_decimal_from_int() -> None:
    result = parse_decimal(150000)
    assert result == decimal.Decimal(150000)
    assert isinstance(result, decimal.Decimal)


def test_parse_decimal_from_float_uses_str_not_binary() -> None:
    # float(1000.10) в двоичном представлении не точно 1000.10 —
    # проверяем, что конвертация идёт через str(), а не арифметику float.
    result = parse_decimal(1000.10)
    assert result == decimal.Decimal("1000.1")


def test_parse_decimal_russian_comma() -> None:
    assert parse_decimal("1 000,50") == decimal.Decimal("1000.50")


def test_parse_decimal_invalid_returns_none() -> None:
    assert parse_decimal("не число") is None
    assert parse_decimal(None) is None
    assert parse_decimal(True) is None  # bool — не сумма


def test_parse_datetime_iso() -> None:
    dt = parse_datetime("2026-08-20T14:00:00Z")
    assert dt is not None
    assert dt.year == 2026
    assert dt.month == 8
    assert dt.day == 20


def test_parse_datetime_date_only() -> None:
    dt = parse_datetime("2026-08-20")
    assert dt is not None
    assert dt.day == 20


def test_parse_datetime_invalid_returns_none() -> None:
    assert parse_datetime("не дата") is None
    assert parse_datetime(None) is None


def test_value_to_text_from_dict() -> None:
    assert value_to_text({"text": "ООО Ромашка"}) == "ООО Ромашка"
    assert value_to_text({"name": "Иванов"}) == "Иванов"


def test_value_to_text_from_plain_types() -> None:
    assert value_to_text("прямой текст") == "прямой текст"
    assert value_to_text(150000) == "150000"
    assert value_to_text(None) is None


def test_value_to_text_from_catalog_field() -> None:
    # Реальная форма catalog-поля (юр.лица/отделы), живой аудит 2026-08-25:
    # нет единой колонки "название" — берём первое непустое значение values.
    raw = {
        "item_id": 81052686,
        "item_ids": [81052686],
        "headers": ["Юр. лица плательщики", "ФИО Руководителя"],
        "values": ['ООО "СЕВЕРНЫЙ ЦВЕТ"', "Казаченко С.А."],
        "rows": [['ООО "СЕВЕРНЫЙ ЦВЕТ"', "Казаченко С.А."]],
    }
    assert value_to_text(raw) == 'ООО "СЕВЕРНЫЙ ЦВЕТ"'


def test_value_to_text_from_catalog_field_leading_empty_columns() -> None:
    raw = {
        "item_id": 80899662,
        "item_ids": [80899662],
        "headers": ["New Department 4", "New Department 3", "Отдел"],
        "values": ["", "", "Бэк офис ГК test organization"],
        "rows": [["", "", "Бэк офис ГК test organization"]],
    }
    assert value_to_text(raw) == "Бэк офис ГК test organization"


def test_value_to_text_from_person_object() -> None:
    """GATE C, раздел 6: живой найденный баг — person/author-поля (тип
    Pyrus person/author/person_responsible, реальная форма author_ref из
    pyrus_comments) отдают {"first_name":.., "last_name":..} без ключей
    text/name/value/values — раньше молча падало в None, из-за чего
    responsible_raw/requester_raw были пустыми у 0/44166 задач, несмотря
    на реально найденные field mappings."""
    raw = {
        "id": 495988, "type": "user", "email": "user.two@example.test",
        "first_name": "Мария", "last_name": "Орлова", "position": "Бухгалтер",
    }
    assert value_to_text(raw) == "Мария Орлова"


def test_value_to_text_from_person_object_without_names_falls_back_to_email() -> None:
    raw = {"id": 1, "type": "user", "email": "user@example.com", "first_name": "", "last_name": ""}
    assert value_to_text(raw) == "user@example.com"


# --- GATE D.3: выбор колонки справочника по заголовку -----------------------
# Все пять случаев ниже — реальные значения из живых задач 7000000001 и
# 7000000001, а не выдуманные формы.


def test_catalog_prefers_name_column_over_code_column() -> None:
    """«Статьи платежей test organization 2026»: первая колонка — код. Раньше
    возвращалось "1.2.1.1" вместо названия статьи расходов."""
    raw = {
        "item_id": 1, "headers": ["Код", "Наименование", "ЦФО", "Рук. ЦФО"],
        "values": ["1.2.1.1", "Закупка продуктов", "Отдел закупок", "1287785"],
    }
    assert value_to_text(raw) == "Закупка продуктов"


def test_catalog_prefers_name_column_for_english_headers() -> None:
    """«Контрагент»: headers=['Id','Name','INN'] — раньше отдавался
    внутренний код "TEST-CODE-001" вместо наименования контрагента."""
    raw = {
        "item_id": 2, "headers": ["Id", "Name", "INN"],
        "values": ["TEST-CODE-001", "sample supplier", "7000000001"],
    }
    assert value_to_text(raw) == "sample supplier"


def test_catalog_keeps_first_column_when_it_is_already_meaningful() -> None:
    """«Юр. лица плательщики»: первая колонка и есть название — поведение
    не должно измениться."""
    raw = {
        "item_id": 3,
        "headers": ["Юр. лица Плательщики ОБЩЕПИТ", "ФИО и должность руководителя"],
        "values": ['ООО "Примерный сервисный поставщик"', "Сотрудник Б "],
    }
    assert value_to_text(raw) == 'ООО "Примерный сервисный поставщик"'


def test_catalog_single_column_unchanged() -> None:
    """«Статья расходов» формы 700006 — одна колонка."""
    raw = {"item_id": 4, "headers": ["Тип расхода"], "values": ["Коммунальные платежи"]}
    assert value_to_text(raw) == "Коммунальные платежи"


def test_catalog_falls_back_to_first_value_without_usable_headers() -> None:
    """Заголовков нет или их число не совпадает с числом значений —
    возвращаемся к прежнему поведению, а не роняем извлечение."""
    assert value_to_text({"item_id": 5, "values": ["Только значение"]}) == "Только значение"
    assert (
        value_to_text({"item_id": 6, "headers": ["Код"], "values": ["A", "B"]}) == "A"
    )
