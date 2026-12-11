"""Этап G3, раздел G3B-6/19: детерминированное определение канонических
финансовых полей — без OpenAI, только по реальному шаблону формы."""

from app.services.field_mapping import detect_field_mappings

# Форма-образец повторяет реальную структуру, найденную live-инспекцией
# формы 700007 "C|G Запросить услугу" на Этапе G2/G3 (раздел "Детали
# контрагента и предмет договора").
_REAL_SHAPED_TEMPLATE = {
    "fields": [
        {"id": 1, "type": "catalog", "name": "Юр. лицо наше"},
        {"id": 2, "type": "text", "name": "Контрагент"},
        {"id": 3, "type": "text", "name": "ИНН (Контрагент)"},
        {"id": 4, "type": "text", "name": "КПП (Контрагент)"},
        {"id": 5, "type": "text", "name": "ОГРН (Контрагент)"},
        {"id": 6, "type": "money", "name": "Стоимость работ/услуг по договору"},
        {"id": 7, "type": "catalog", "name": "Статья расходов"},
        {"id": 8, "type": "date", "name": "Дата создания"},
        {"id": 9, "type": "text", "name": "Описание услуги"},  # не должно сматчиться ни на что
        {"id": 10, "type": "person", "name": "Ответственный"},
        {
            "id": 11,
            "type": "form_link",
            "name": "Договор",
            "info": {"fields": [{"id": 111, "type": "text", "name": "Ссылка на задачу с основным договором"}]},
        },
    ]
}


def test_detects_counterparty_and_legal_entity_fields() -> None:
    mappings = detect_field_mappings(_REAL_SHAPED_TEMPLATE)
    by_id = {m.pyrus_field_id: m for m in mappings}
    assert by_id[1].canonical_field == "legal_entity"
    assert by_id[2].canonical_field == "counterparty"
    assert by_id[3].canonical_field == "counterparty_inn"
    assert by_id[4].canonical_field == "counterparty_kpp"
    assert by_id[5].canonical_field == "counterparty_ogrn"


def test_detects_money_field_as_amount() -> None:
    mappings = detect_field_mappings(_REAL_SHAPED_TEMPLATE)
    by_id = {m.pyrus_field_id: m for m in mappings}
    assert by_id[6].canonical_field == "amount"
    assert by_id[6].transformation == "money.amount"


def test_detects_budget_item_and_responsible() -> None:
    mappings = detect_field_mappings(_REAL_SHAPED_TEMPLATE)
    by_id = {m.pyrus_field_id: m for m in mappings}
    assert by_id[7].canonical_field == "budget_item"
    assert by_id[10].canonical_field == "responsible"


def test_unrelated_free_text_field_is_not_mapped() -> None:
    mappings = detect_field_mappings(_REAL_SHAPED_TEMPLATE)
    ids = {m.pyrus_field_id for m in mappings}
    assert 9 not in ids  # "Описание услуги" — не финансовое поле


def test_nested_form_link_fields_are_detected() -> None:
    mappings = detect_field_mappings(_REAL_SHAPED_TEMPLATE)
    by_id = {m.pyrus_field_id: m for m in mappings}
    assert by_id[111].canonical_field == "contract_reference"


def test_inn_validation_rule_is_set() -> None:
    mappings = detect_field_mappings(_REAL_SHAPED_TEMPLATE)
    by_id = {m.pyrus_field_id: m for m in mappings}
    assert by_id[3].validation_rule is not None
    assert "10, 12" in by_id[3].validation_rule


def test_empty_template_produces_no_mappings() -> None:
    assert detect_field_mappings({"fields": []}) == []
    assert detect_field_mappings({}) == []


def test_does_not_invent_fields_not_present_in_template() -> None:
    # Раздел G3B-6: "не выдумывай отсутствующие значения" — сумма
    # результатов не должна превышать число реально описанных полей формы
    # (включая вложенные).
    mappings = detect_field_mappings(_REAL_SHAPED_TEMPLATE)
    total_real_fields = 11 + 1  # 11 верхнего уровня + 1 вложенное в form_link
    assert len(mappings) <= total_real_fields


def test_author_type_falls_back_to_requester_without_matching_name() -> None:
    """GATE C, раздел 6: "Автор"/"Сотрудник" и т.п. без слов
    "инициатор"/"заявитель" в названии — Pyrus всё равно типизирует поле
    структурно как author, используем как fallback-сигнал."""
    template = {"fields": [{"id": 1, "type": "author", "name": "Автор"}]}
    mappings = detect_field_mappings(template)
    assert mappings[0].canonical_field == "requester"


def test_person_responsible_type_falls_back_to_responsible_without_matching_name() -> None:
    template = {"fields": [{"id": 1, "type": "person_responsible", "name": "Куратор"}]}
    mappings = detect_field_mappings(template)
    assert mappings[0].canonical_field == "responsible"


def test_vat_rate_and_vat_amount_are_distinct_by_field_type() -> None:
    """GATE D: живой найденный баг — форма 700006 имеет "Ставка НДС"
    (multiple_choice) И "Сумма НДС" (money), оба содержат "ндс" в названии.
    Единый паттерн "vat" раньше сваливал оба под один canonical_field,
    из-за чего extraction.py брал первое по порядку (ставку, не сумму) и
    молча терял реальную денежную сумму НДС."""
    template = {
        "fields": [
            {"id": 5, "type": "multiple_choice", "name": "Ставка НДС"},
            {"id": 27, "type": "money", "name": "Сумма НДС"},
        ]
    }
    mappings = detect_field_mappings(template)
    by_id = {m.pyrus_field_id: m for m in mappings}
    assert by_id[5].canonical_field == "vat_rate"
    assert by_id[27].canonical_field == "vat_amount"


def test_catalog_field_captures_pyrus_catalog_id() -> None:
    """GATE D: живым тестом подтверждено на форме 700006 (источник 81) —
    поле "Контрагент" типа catalog несёт info.catalog_id=700017, нужный для
    точного (не по названию) разрешения item_id в уже синхронизированный
    pyrus_catalog_items."""
    template = {
        "fields": [
            {"id": 32, "type": "catalog", "name": "Контрагент", "info": {"catalog_id": 700017}},
        ]
    }
    mappings = detect_field_mappings(template)
    assert mappings[0].canonical_field == "counterparty"
    assert mappings[0].catalog_ref_id == 700017


def test_money_field_captures_currency_metadata() -> None:
    """GATE D: живым тестом подтверждено на форме 700006 — money-поле
    "Сумма" несёт info.currency="Rub" (опровергает более раннее заявление
    "money-поля никогда не содержат метаданных валюты", проверенное только
    на источнике 16)."""
    template = {
        "fields": [
            {"id": 4, "type": "money", "name": "Сумма", "info": {"currency": "Rub"}},
        ]
    }
    mappings = detect_field_mappings(template)
    assert mappings[0].canonical_field == "amount"
    assert mappings[0].money_currency == "RUB"


def test_money_field_without_currency_metadata_leaves_it_none() -> None:
    template = {"fields": [{"id": 4, "type": "money", "name": "Сумма"}]}
    mappings = detect_field_mappings(template)
    assert mappings[0].money_currency is None


def test_long_instructional_text_is_not_matched_by_incidental_keyword() -> None:
    """GATE C: живой найденный баг — форма 700007 "C|G Запросить услугу",
    поле 125, "name" — не лейбл, а длинная инструкция-подсказка, случайно
    содержащая слово "контрагента" внутри примера. Настоящие field label
    — короткие фразы; текст длиннее _MAX_LABEL_LENGTH_FOR_NAME_MATCH не
    должен матчиться по regex-паттерну имени (только type-fallback)."""
    long_instruction = (
        "В поле \"Опишите ваш запрос\" добавьте Обоснование выбора контрагента. "
        "Ответьте на три вопроса: зачем компании нужен этот контрагент, какие "
        "преимущества данного контрагента важны, почему выбран именно этот контрагент."
    )
    template = {"fields": [{"id": 1, "type": "text", "name": long_instruction}]}
    mappings = detect_field_mappings(template)
    assert mappings == []


def test_payment_order_number_is_detected() -> None:
    """GATE D.3, бизнес-правило 14: «номер ПП» — ключ подтверждения оплаты.
    Имя поля взято из реальных шаблонов: все 12 доступных финансовых форм
    используют ровно «Номер платежного поручения» в секции «Данные оплаты»."""
    template = {"fields": [{"id": 31, "type": "text", "name": "Номер платежного поручения"}]}
    mappings = detect_field_mappings(template)
    assert mappings[0].canonical_field == "payment_order_number"


def test_payment_order_number_detected_when_number_typed() -> None:
    """Форма 700005 объявляет это же поле как number, а не text."""
    template = {"fields": [{"id": 15, "type": "number", "name": "Номер платежного поручения"}]}
    assert detect_field_mappings(template)[0].canonical_field == "payment_order_number"


def test_data_platezha_maps_to_payment_date_not_due_date() -> None:
    """Раньше «Дата платежа» не матчилась ничем: паттерн требовал «дата
    оплаты». Именно поэтому payment_date был заполнен у 0 из 29891 фактов."""
    template = {"fields": [{"id": 17, "type": "date", "name": "Дата платежа"}]}
    assert detect_field_mappings(template)[0].canonical_field == "payment_date"


def test_repeated_payment_blocks_still_match() -> None:
    """Форма 700015 нумерует повторные блоки оплаты точками:
    «Дата платежа.», «Дата платежа..» и т.д."""
    template = {"fields": [{"id": 59, "type": "date", "name": "Дата платежа.."}]}
    assert detect_field_mappings(template)[0].canonical_field == "payment_date"


def test_planned_payment_date_is_not_treated_as_actual_payment() -> None:
    """Ключевая проверка правил 10-13: плановая дата казначея НЕ является
    фактом оплаты. Если бы она попала в payment_date, Hub заявил бы
    «оплачено» по неоплаченным задачам (форма 700002)."""
    template = {
        "fields": [{"id": 43, "type": "date", "name": "ПЛАНОВАЯ ДАТА ОПЛАТЫ СТАВИТ КАЗНАЧЕЙ"}]
    }
    assert detect_field_mappings(template)[0].canonical_field == "planned_payment_date"


def test_deadline_fields_map_to_due_date_not_payment_date() -> None:
    """Формы последовательно разделяют срок и факт — «Срок оплаты по ....»
    (700002) и «Дата до которой необходимо оплатить» (700008, 700013)."""
    template = {
        "fields": [
            {"id": 17, "type": "date", "name": "Срок оплаты по ...."},
            {"id": 38, "type": "due_date_time", "name": "Дата до которой необходимо оплатить"},
        ]
    }
    by_id = {m.pyrus_field_id: m for m in detect_field_mappings(template)}
    assert by_id[17].canonical_field == "payment_due_date"
    assert by_id[38].canonical_field == "payment_due_date"


def test_payer_legal_entity_distinguished_from_our_legal_entity() -> None:
    """GATE D.3, бизнес-правило 3: юрлицо-плательщик надёжнее «нашего» по
    оплаченным задачам, потому что казначей правит его перед оплатой —
    значит их нельзя складывать в одно поле. «Юр. лицо плательщик»
    содержит «юр. лицо», поэтому порядок паттернов критичен."""
    template = {
        "fields": [
            {"id": 1, "type": "catalog", "name": "Юр. лицо наше"},
            {"id": 9, "type": "catalog", "name": "Юр. лицо плательщик"},
        ]
    }
    by_id = {m.pyrus_field_id: m for m in detect_field_mappings(template)}
    assert by_id[1].canonical_field == "legal_entity"
    assert by_id[9].canonical_field == "payer_legal_entity"


def test_payer_legal_entity_matches_real_name_variants() -> None:
    """Реальные написания из живых шаблонов: множественное число,
    аббревиатура ЮЛ, дефис и «Налогоплательщик»."""
    template = {
        "fields": [
            {"id": 38, "type": "catalog", "name": "Юр. лица плательщики"},          # 700013/700002
            {"id": 11, "type": "catalog", "name": "ЮЛ Плательщик"},                  # 700014
            {"id": 7, "type": "catalog", "name": "1.1 ЮЛ Плательщик"},               # 700015
            {"id": 1, "type": "catalog", "name": "1. Юр лицо -плательщик"},          # 700016
            {"id": 29, "type": "catalog", "name": "Налогоплательщик"},               # 700005
        ]
    }
    by_id = {m.pyrus_field_id: m for m in detect_field_mappings(template)}
    for field_id in (38, 11, 7, 1, 29):
        assert by_id[field_id].canonical_field == "payer_legal_entity", field_id


def test_budget_item_matches_statya_platezhey() -> None:
    """«Статьи платежей test organization 2026» (700005/700002) — та же роль, что
    «Статья расходов», но прежний паттерн требовал единственное число и
    слово «расход»."""
    template = {
        "fields": [
            {"id": 30, "type": "catalog", "name": "Статьи платежей test organization 2026"},
            {"id": 41, "type": "catalog", "name": "Статья расходов"},
        ]
    }
    by_id = {m.pyrus_field_id: m for m in detect_field_mappings(template)}
    assert by_id[30].canonical_field == "budget_item"
    assert by_id[41].canonical_field == "budget_item"


def test_legacy_ref_pyrus_plan_pole_aliases_are_covered() -> None:
    """Сверка с переданным справочником tenant field reference из проекта
    external reporting system (external_reference.sql). Старый контур
    держал соответствие «роль -> имя поля» вручную; текущий движок должен
    покрывать те же реальные имена автоматически.

    «Этап согласования» сознательно НЕ маппится в поле формы: этап задачи
    берётся с уровня задачи (task_facts.pyrus_current_step), дублировать
    его формальным полем не нужно."""
    cases = [
        ("Юр. лицо плательщик", "catalog", "payer_legal_entity"),
        ("Сумма", "money", "amount"),
        ("Дата до которой необходимо оплатить", "due_date_time", "payment_due_date"),
        ("Срок оплаты по ....", "date", "payment_due_date"),
        ("Дата счета", "date", "document_date"),
        ("ИНН (Контрагент)", "text", "counterparty_inn"),
        ("Контрагент", "catalog", "counterparty"),
        ("Статья расходов", "catalog", "budget_item"),
        ("Статья расхода", "catalog", "budget_item"),
        ('Выбор статьи расходов "test organization"', "catalog", "budget_item"),
        ("Статьи платежей test organization 2026", "catalog", "budget_item"),
        ("Назначение платежа", "text", "payment_purpose"),
        ("Номер счета", "text", "document_number"),
        ("Объекты", "catalog", "site_object"),
    ]
    for name, ftype, expected in cases:
        mappings = detect_field_mappings({"fields": [{"id": 1, "type": ftype, "name": name}]})
        assert mappings, f"не сматчилось вовсе: {name}"
        assert mappings[0].canonical_field == expected, f"{name} -> {mappings[0].canonical_field}"


def test_site_object_does_not_swallow_unrelated_object_words() -> None:
    """«Объекты» — это площадка. Паттерн не должен цеплять произвольный
    текст, где слово «объект» встречается внутри фразы."""
    template = {
        "fields": [
            {"id": 1, "type": "text", "name": "Опишите объект закупки и обоснование"},
        ]
    }
    assert detect_field_mappings(template) == []
