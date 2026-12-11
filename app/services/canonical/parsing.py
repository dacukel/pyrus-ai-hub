"""Этап G5, раздел 11: детерминированный парсинг сумм/дат для canonical
слоя. Decimal, НЕ float (раздел 11: "не использовать float для денег").
Не конвертирует валюты, не вычисляет неизвестные суммы."""

import datetime
import decimal
import re

# GATE D.3: заголовки колонок справочника, по которым выбирается
# человекочитаемое значение. Составлены по реальным справочникам аккаунта:
# «Код»/«Id» — кодовые первые колонки, «Наименование»/«Name» — читаемые.
_NAME_HEADER_RE = re.compile(r"наименован|назван|^\s*name\s*$", re.IGNORECASE)
_CODE_HEADER_RE = re.compile(r"^\s*(?:код|id|№|номер)\s*$", re.IGNORECASE)

_NUMERIC_RE = re.compile(r"^-?[\d\s\xa0]+([.,]\d+)?$")


def parse_decimal(raw: object) -> decimal.Decimal | None:
    """Принимает int/float/str (str — из полей формы или ячеек документов).
    int/float из Pyrus API — уже надёжно числовые (это JSON, не текст),
    конвертируются напрямую через str() (не через float-арифметику) во
    избежание бинарной неточности float."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return decimal.Decimal(raw)
    if isinstance(raw, float):
        return decimal.Decimal(str(raw))
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if not _NUMERIC_RE.match(text):
        return None
    cleaned = text.replace(" ", "").replace("\xa0", "")
    if "," in cleaned and "." not in cleaned:
        cleaned = cleaned.replace(",", ".")
    else:
        cleaned = cleaned.replace(",", "")
    try:
        return decimal.Decimal(cleaned)
    except decimal.InvalidOperation:
        return None


def parse_datetime(raw: object) -> datetime.datetime | None:
    """Pyrus API отдаёт даты как ISO 8601 строки (раздел, подтверждено
    Этапами B/C) — 'YYYY-MM-DDTHH:MM:SSZ' или 'YYYY-MM-DD'."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d"):
        try:
            dt = datetime.datetime.strptime(text, fmt)
            return dt.replace(tzinfo=datetime.UTC)
        except ValueError:
            continue
    try:
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def value_to_text(raw: object) -> str | None:
    """Безопасное текстовое представление значения поля (для counterparty/
    department/document_number и т.п.) — рекурсивно разворачивает типичные
    Pyrus value-обёртки {"text": ...}/{"name": ...}, иначе str().

    Живой аудит (2026-08-25) показал, что catalog-поля (юр.лица, отделы)
    отдают ДРУГУЮ форму: {"item_id":.., "item_ids":[..], "headers":[..],
    "values":[..], "rows":[[..]]} — "values" это строка каталога, где
    колонки заданы в "headers" и различаются от источника к источнику
    (нет единой колонки "название"). Без per-источник конфигурации и без
    LLM берём первое непустое значение строки — детерминированно, не
    выдумывая, какая колонка "правильная".

    GATE C, раздел 6: person/author-поля (Pyrus типы person/author/
    person_responsible — "Ответственный"/"Автор"/"Инициатор") отдают ЕЩЁ
    одну форму: {"id":.., "first_name":.., "last_name":.., "email":..,
    ...} — ни "text"/"name"/"value", ни "values" не совпадают, из-за чего
    responsible_raw/requester_raw молча оставались пустыми для ЛЮБОГО
    источника с person-типом поля (найдено живой проверкой: 0/44166 задач
    имели responsible_raw, несмотря на реально обнаруженные field mappings
    — не отсутствие regex-совпадения, а эта функция теряла значение уже
    ПОСЛЕ того, как поле было верно найдено). Та же схема имени, что
    app/integrations/mcp_v2/task_tools.py::_actor()."""
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw.strip() or None
    if isinstance(raw, dict):
        if "first_name" in raw or "last_name" in raw:
            full_name = " ".join(
                p for p in (raw.get("first_name"), raw.get("last_name")) if isinstance(p, str) and p.strip()
            ).strip()
            if full_name:
                return full_name
            email = raw.get("email")
            if isinstance(email, str) and email.strip():
                return email.strip()
        for key in ("text", "name", "value"):
            if key in raw and isinstance(raw[key], str):
                return raw[key].strip() or None
        # GATE E.3: поля типа multiple_choice отдают ЕЩЁ одну форму —
        # {"choice_names": ["test organization_ОБЩИЕ"], "choice_ids": [...]}. Ни
        # text/name/value, ни values с ней не совпадают, поэтому ЛЮБОЕ
        # multiple_choice-поле, привязанное к каноническому понятию, молча
        # оставалось пустым.
        #
        # Найдено золотой сверкой: у формы 700001 (12 047 задач,
        # крупнейший источник платежей) объект лежит в поле id=35 «Выбор
        # Гурмании» типа multiple_choice. Маппинг на site_object был
        # добавлен и отработал, но значение всё равно не доезжало — теряла
        # его именно эта функция, уже ПОСЛЕ верного определения поля. Тот
        # же класс дефекта, что и с person-полями выше.
        #
        # Берём первое непустое имя выбора: для одиночного выбора это и
        # есть значение, для множественного — первый выбранный вариант, и
        # склеивать их в одну строку значило бы придумать новое значение.
        choice_names = raw.get("choice_names")
        if isinstance(choice_names, list):
            for choice in choice_names:
                if isinstance(choice, str) and choice.strip():
                    return choice.strip()
        values = raw.get("values")
        if isinstance(values, list):
            # GATE D.3: раньше бралась просто ПЕРВАЯ непустая колонка. Для
            # справочников, где первая колонка — код, это возвращало код
            # вместо человекочитаемого значения. Живая проверка:
            #   «Статьи платежей test organization 2026»
            #     headers=['Код','Наименование','ЦФО','Рук. ЦФО']
            #     values =['1.2.1.1','Закупка продуктов',...]   -> отдавалось "1.2.1.1"
            #   «Контрагент»
            #     headers=['Id','Name','INN']
            #     values =['TEST-CODE-001','sample supplier','7000000001'] -> отдавалось "TEST-CODE-001"
            # Значение поля само несёт headers, поэтому колонку выбираем ПО
            # СМЫСЛУ ЗАГОЛОВКА, а не угадываем по содержимому.
            #
            # Это только запасной путь: подтверждённый человеком выбор колонки
            # (CatalogFieldMapping.canonical_value_column) по-прежнему имеет
            # приоритет — см. catalog_mappings.extract_catalog_aware_text.
            headers = raw.get("headers")
            if isinstance(headers, list) and len(headers) == len(values):
                for header, item in zip(headers, values, strict=False):
                    if (
                        isinstance(header, str) and isinstance(item, str) and item.strip()
                        and _NAME_HEADER_RE.search(header)
                    ):
                        return item.strip()
                for header, item in zip(headers, values, strict=False):
                    if (
                        isinstance(header, str) and isinstance(item, str) and item.strip()
                        and not _CODE_HEADER_RE.match(header)
                    ):
                        return item.strip()
            for item in values:
                if isinstance(item, str) and item.strip():
                    return item.strip()
        return None
    if isinstance(raw, int | float):
        return str(raw)
    return None
