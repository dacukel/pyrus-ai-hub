"""Автогенерация config/field_allowlist.yaml по типу поля Pyrus.

AI-анализ не запускается для формы без явной записи в allowlist. Это
намеренное безопасное поведение: новый tenant сначала обнаруживает формы,
после чего администратор генерирует и проверяет allowlist.

Правило генерации (подтверждено пользователем — автогенерация по типу
поля, live-проверкой реального набора типов Pyrus API этого tenant'а:
author, catalog, checkmark, creation_date, date, due_date, due_date_time,
email, file, form_link, money, multiple_choice, note, number, person,
phone, step, table, text, time, title):

- author/person -> transform=role_only (структурный person-объект,
  RedactionService — строковый regex-движок — не обработает вложенный
  JSON; та же логика, что в единственной ручной записи: "Автор" -> role_only).
- file/table -> ИСКЛЮЧЕНО из авто-генерации (file — бинарные вложения,
  обрабатываются отдельным document pipeline, не текстом задачи; table —
  вложенная сложная структура, может содержать file/person в колонках,
  консервативно исключается на этом шаге, не является "потому что поле
  есть" — осознанное решение по типу, не бездумное включение).
- всё остальное (catalog/checkmark/creation_date/date/due_date/
  due_date_time/email/money/multiple_choice/note/number/phone/step/text/
  time/title/form_link) -> default transform (RedactionService уже
  вычищает email/телефон/SNILS/карты/токены из ЛЮБОЙ строки независимо от
  заявленного типа поля — подтверждено чтением app/services/redaction.py).

  ВАЖНОЕ ИСКЛЮЧЕНИЕ: RedactionService
  — regex по ФОРМАТУ значения (СНИЛС "\\d{3}-\\d{3}-\\d{3} \\d{2}",
  паспорт "\\d{2} \\d{2} \\d{6}" и т.п.). Для полей, где ВСЁ значение
  поля целиком — сам идентификатор (не встроен в свободный текст), любое
  расхождение фактического формата хранения с ожидаемым regex означает
  100% нередактированную утечку в OpenAI, а не частичную — принципиально
  другой уровень риска, чем инцидентальный SNILS внутри текста
  комментария. Поэтому поля, чьё НАЗВАНИЕ (регистронезависимо) содержит
  один из маркеров ниже, ИСКЛЮЧАЮТСЯ из авто-генерации так же, как file —
  независимо от заявленного типа. Список — известные прямые идентификаторы
  личности/платёжные реквизиты; НЕ включает общие термины типа
  "сотрудник"/"договор", которые сами по себе не являются значением-
  идентификатором.

comment_event_types_included всегда только ["comment"] — системные события
(approval/reassignment/...) не содержат содержательного текста для AI
(см. app/services/normalization.py::classify_comment_event_type)."""

from typing import Any

_ROLE_ONLY_TYPES = frozenset({"author", "person"})
_EXCLUDED_TYPES = frozenset({"file", "table"})

# Регистронезависимые маркеры в НАЗВАНИИ поля -> поле исключается из
# авто-генерации целиком, независимо от типа (см. обоснование в module
# docstring выше). Каждый маркер — фрагмент, matched через "in" на
# lower-case названии поля.
_SENSITIVE_NAME_MARKERS = (
    "снилс",
    "инн",
    "паспорт",
    "огрн",
    "дата рождения",
    "адрес регистрации",
    "адрес проживания",
    "банковск",
    "реквизит",
    "номер карты",
    "номер счета",
    "номер счёта",
    "водительск",
    "загранпаспорт",
    "военный билет",
)


# Для составных идентификаторов не все части несут маркер в своём названии
# ("Серия и номер"/"Дата выдачи"/"Код подразделения" — части паспортных
# данных, но без слова "паспорт" в названии). info.code (стабильный
# семантический код Pyrus-формы, напр. "PassportNo"/"IssueAuthority"/
# "NationalId"/"RegistrationAddress") ловит эти случаи, где название поля
# не ловит — проверяется ДОПОЛНИТЕЛЬНО к названию, не вместо него.
_SENSITIVE_CODE_MARKERS = (
    "passport",
    "nationalid",
    "snils",
    "registrationaddress",
    "birthdate",
    "bankaccount",
    "cardnumber",
    "issueauthority",
    "issuedate",
    "drivinglicense",
)


def _is_sensitive_by_name(name: str) -> bool:
    lowered = name.lower()
    return any(marker in lowered for marker in _SENSITIVE_NAME_MARKERS)


def _is_sensitive_by_code(code: str) -> bool:
    lowered = code.lower()
    return any(marker in lowered for marker in _SENSITIVE_CODE_MARKERS)


def generate_entry(template: dict[str, Any]) -> dict[str, Any]:
    """template — сырой ответ PyrusClient.get_form(form_id). Возвращает
    одну запись field_allowlist.yaml (без ключа form_id — тот снаружи)."""
    allowed: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for field in template.get("fields", []):
        field_id = field.get("id")
        field_type = field.get("type")
        name = field.get("name") or ""
        code = ((field.get("info") or {}).get("code")) or ""
        if field_id is None:
            continue
        if field_type in _EXCLUDED_TYPES:
            excluded.append({"id": field_id, "name": name, "reason": f"type={field_type}, исключено автогенерацией"})
            continue
        if _is_sensitive_by_name(name) or _is_sensitive_by_code(code):
            excluded.append({"id": field_id, "name": name, "reason": "название/код поля указывает на прямой идентификатор личности/платёжные реквизиты, исключено автогенерацией"})
            continue
        entry: dict[str, Any] = {"id": field_id, "name": name}
        if field_type in _ROLE_ONLY_TYPES:
            entry["transform"] = "role_only"
        allowed.append(entry)

    return {
        "form_name": template.get("name") or "",
        "generated_by": "auto:field_type_v1",
        "allowed_form_fields": allowed,
        "excluded_form_fields": excluded,
        "include_comments": True,
        "comment_event_types_included": ["comment"],
    }
