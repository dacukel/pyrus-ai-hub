import datetime
import json
import re
from pathlib import Path
from urllib.parse import urlencode

from fastapi.templating import Jinja2Templates
from markupsafe import Markup

_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
# autoescape=True по умолчанию для .html — сырой текст задач Pyrus никогда не
# должен помечаться |safe (см. docs/SECURITY.md, раздел Этапа E).


def _fmt_dt(value: object) -> str:
    if isinstance(value, datetime.datetime | datetime.date):
        return value.strftime("%d.%m.%Y %H:%M")
    if value is None:
        return "—"
    return str(value)


def _fmt_pct(value: object) -> str:
    if not isinstance(value, int | float):
        return "—"
    return f"{value * 100:.0f}%"


def merge_query(params: dict, **overrides: object) -> str:
    merged = {k: v for k, v in dict(params).items() if v not in (None, "")}
    merged.update({k: v for k, v in overrides.items() if v is not None})
    return urlencode(merged)


def _anchor_id(value: object) -> str:
    """Стабильный HTML id из произвольного текста (имя поля/ID комментария) —
    используется, чтобы evidence-ссылки в карточке задачи вели на конкретное
    поле/комментарий (раздел X мастер-промпта Этапа E)."""
    slug = re.sub(r"[^0-9a-zA-Zа-яА-ЯёЁ]+", "-", str(value)).strip("-")
    return f"src-{slug}"


def _tojson(value: object) -> Markup:
    """Этап G6.6A: безопасная сериализация Python-объекта для встраивания в
    <script> (чекбокс-форма выдачи доступа — presets/role descriptions).
    Экранирует </script>|<|&|' так же, как Flask's tojson — иначе
    значение из БД (например description роли), случайно содержащее
    "</script>", разорвало бы тег."""
    dumped = json.dumps(value, ensure_ascii=False)
    dumped = dumped.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026").replace("'", "\\u0027")
    return Markup(dumped)  # noqa: S704 — экранирование выполнено вручную выше, не сырой |safe


templates.env.filters["fmt_dt"] = _fmt_dt
templates.env.filters["fmt_pct"] = _fmt_pct
templates.env.filters["anchor_id"] = _anchor_id
templates.env.filters["tojson"] = _tojson
templates.env.globals["merge_query"] = merge_query
