"""Этап G5: извлечение значений полей из полного payload задачи (включая
вложенные form_link) по pyrus_field_id — общий обходчик для canonical
extraction, аналогичный по структуре app/services/documents/inventory.py
(_walk_fields_for_files), но возвращает значения, а не файлы."""

from typing import Any


def extract_field_values(full_task: dict[str, Any]) -> dict[int, Any]:
    """Возвращает {pyrus_field_id: raw_value} для всех полей задачи (верхний
    уровень + вложенные form_link). Значение — то, что реально лежит в
    payload (int/str/dict/list) — дальнейшая типизация/парсинг вызывающим
    кодом (раздел G5/6: "не выдумывай отсутствующие значения")."""
    values: dict[int, Any] = {}

    def _walk(fields: list) -> None:
        for f in fields or []:
            if not isinstance(f, dict):
                continue
            field_id = f.get("id")
            value = f.get("value")
            if field_id is not None and "value" in f:
                values[int(field_id)] = value
            info = f.get("info")
            children = info.get("fields") if isinstance(info, dict) else None
            if isinstance(children, list):
                _walk(children)
            # GATE D.3: в ЗАДАЧЕ (в отличие от шаблона формы) дочерние поля
            # секции type="title" лежат в value.fields, а не в info.fields —
            # подтверждено живым payload задачи 7000000001, поле 16 «Данные
            # оплаты»: {"value": {"checkmark": "...", "fields": [{"id": 17,
            # "name": "Дата платежа"}, {"id": 31, "name": "Номер платежного
            # поручения"}]}}. Обходчик спускался только в info.fields, из-за
            # чего КАЖДОЕ поле внутри ЛЮБОЙ title-секции было невидимо для
            # canonical extraction — не только платёжные.
            #
            # Найдено по резкому расхождению между формами: источники 38/92
            # (поля платежа на верхнем уровне) заполняли номер ПП в 76% и
            # 100% задач, а источники 69/51/21/45/59/73/82/81 (те же поля
            # внутри секции «Данные оплаты») — ровно в 0 из 11 620. Такой
            # разрыв не бывает поведенческим.
            nested = value.get("fields") if isinstance(value, dict) else None
            if isinstance(nested, list):
                _walk(nested)

    _walk(full_task.get("fields") or [])
    return values
