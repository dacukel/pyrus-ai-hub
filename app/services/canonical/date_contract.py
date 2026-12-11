"""Sprint 1, разделы 10–11: единый контракт дат для всех owner-инструментов.

ЖИВОЙ ДЕФЕКТ, РАДИ КОТОРОГО ЭТОТ МОДУЛЬ СУЩЕСТВУЕТ. search_tasks принимал
create_date_from строкой и подставлял её прямо в сравнение с колонкой
timestamptz. PostgreSQL такую операцию не выполняет:

    operator does not exist: timestamp with time zone >= character varying

Владелец увидел не «ничего не найдено», а падение инструмента, и выборку
пришлось добывать обходным raw-запросом. Строка, попавшая в сравнение с
датой, — не мелочь стиля: это отказ инструмента.

ПОЧЕМУ ГРАНИЦЫ В МОСКОВСКОМ ВРЕМЕНИ. «Заявки за август» владелец задаёт
календарём своей страны, а не UTC. Если день начинать в полночь UTC, три
часа московского первого августа попадут в июль, а три часа 1 сентября —
в август. Ошибка тихая: результат выглядит правдоподобно и просто содержит
не те задачи.

ПОЧЕМУ ВЕРХНЯЯ ГРАНИЦА — КОНЕЦ ДНЯ. `date_to='2026-08-31'`, понятая как
полночь, отбрасывает последние сутки диапазона целиком. На однодневном
запросе `date_from=date_to` это давало пустой ответ при существующих
данных — тот же класс дефекта, что уже ловили на экспорте платежей.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

CONTRACT_VERSION = "owner_sprint1_date_contract_v1"

#: Часовой пояс владельца. Москва не переводит часы с 2014 года, поэтому
#: смещение постоянное (+03:00) и границы суток не «плавают» летом.
OWNER_TZ = ZoneInfo("Europe/Moscow")
OWNER_TZ_NAME = "Europe/Moscow"

BOUNDARY_SEMANTICS = "inclusive/inclusive"

#: Оси дат, которые владелец различает. Имя оси — часть ответа: подменить
#: payment_date на created_at и промолчать значит ответить не на тот вопрос.
AXIS_CREATED = "created_at"
AXIS_MODIFIED = "modified_at"
AXIS_DUE = "due_date"
AXIS_PAYMENT_DUE = "payment_due_date"
AXIS_PAYMENT = "payment_date"
AXIS_CLOSED = "closed_at"
AXIS_EVENT = "event_at"
AXIS_DOCUMENT = "document_date"

DATE_AXES: tuple[str, ...] = (
    AXIS_CREATED, AXIS_MODIFIED, AXIS_DUE, AXIS_PAYMENT_DUE,
    AXIS_PAYMENT, AXIS_CLOSED, AXIS_EVENT, AXIS_DOCUMENT,
)

#: Синонимы, которыми ось приходит из разных инструментов. Нужны, чтобы
#: `date_axis_used` в ответе назывался одинаково везде.
_AXIS_ALIASES: dict[str, str] = {
    "create_date": AXIS_CREATED,
    "created": AXIS_CREATED,
    "task_created": AXIS_CREATED,
    "last_modified_date": AXIS_MODIFIED,
    "modified": AXIS_MODIFIED,
    "due": AXIS_DUE,
    "planned_payment_date": AXIS_PAYMENT_DUE,
    "close_date": AXIS_CLOSED,
    "closed": AXIS_CLOSED,
    "event": AXIS_EVENT,
    "document": AXIS_DOCUMENT,
}


class DateContractError(ValueError):
    """Границу нельзя разобрать. Молча игнорировать её нельзя."""


def normalize_axis(axis: str | None, *, default: str) -> str:
    if not axis:
        return default
    value = str(axis).strip().lower()
    value = _AXIS_ALIASES.get(value, value)
    if value not in DATE_AXES:
        raise DateContractError(
            f"неизвестная ось даты: {axis}. Доступны: {', '.join(DATE_AXES)}")
    return value


def _parse(value: Any, *, label: str) -> tuple[datetime.datetime | None, bool]:
    """Разбирает границу. Возвращает (значение, была_ли_она_только_датой)."""
    if value is None or value == "":
        return None, False
    if isinstance(value, datetime.datetime):
        return value, False
    if isinstance(value, datetime.date):
        return datetime.datetime(value.year, value.month, value.day), True
    text = str(value).strip()
    if not text:
        return None, False
    try:
        if len(text) == 10:
            d = datetime.date.fromisoformat(text)
            return datetime.datetime(d.year, d.month, d.day), True
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")), False
    except ValueError as exc:
        raise DateContractError(
            f"{label}: не разобрана как дата или момент: {value!r}") from exc


def _localize(moment: datetime.datetime) -> datetime.datetime:
    """Момент без зоны считается московским: владелец пишет в своём времени."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=OWNER_TZ)
    return moment


@dataclass(frozen=True)
class DateWindow:
    """Разобранное окно: что просили, что применили и по какому правилу."""

    requested_date_axis: str
    date_axis_used: str
    date_from: datetime.datetime | None
    date_to: datetime.datetime | None
    date_from_input: str | None
    date_to_input: str | None
    from_was_date_only: bool
    to_was_date_only: bool

    @property
    def is_empty(self) -> bool:
        return self.date_from is None and self.date_to is None

    def as_dict(self, *, excluded_null_date_count: int | None = None
                ) -> dict[str, Any]:
        """Блок, который обязан присутствовать в ответе любого инструмента."""
        out: dict[str, Any] = {
            "requested_date_axis": self.requested_date_axis,
            "date_axis_used": self.date_axis_used,
            "date_from": self.date_from.isoformat() if self.date_from else None,
            "date_to": self.date_to.isoformat() if self.date_to else None,
            "date_from_requested": self.date_from_input,
            "date_to_requested": self.date_to_input,
            "timezone": OWNER_TZ_NAME,
            "boundary_semantics": BOUNDARY_SEMANTICS,
            "boundary_rule": (
                "дата без времени раскрывается в московские сутки целиком: "
                "начало 00:00:00.000000, конец 23:59:59.999999; момент со "
                "временем берётся как есть, обе границы включительно"
            ),
            "contract_version": CONTRACT_VERSION,
        }
        if excluded_null_date_count is not None:
            out["excluded_null_date_count"] = excluded_null_date_count
        return out


def resolve_window(
    *,
    date_from: Any = None,
    date_to: Any = None,
    axis: str | None = None,
    default_axis: str,
) -> DateWindow:
    """Приводит границы к timezone-aware datetime. Строк на выходе нет.

    Возврат именно datetime — не косметика: строка, дошедшая до SQL,
    сравнивается с timestamptz и роняет запрос.
    """
    used = normalize_axis(axis, default=default_axis)

    lo_raw, lo_date_only = _parse(date_from, label="date_from")
    hi_raw, hi_date_only = _parse(date_to, label="date_to")

    lo = hi = None
    if lo_raw is not None:
        lo = _localize(lo_raw)
        if lo_date_only:
            lo = lo.replace(hour=0, minute=0, second=0, microsecond=0)
    if hi_raw is not None:
        hi = _localize(hi_raw)
        if hi_date_only:
            # Конец суток, а не начало: иначе последний день диапазона
            # выпадает целиком, и запрос «за 31 августа» отвечает пустотой.
            hi = hi.replace(hour=23, minute=59, second=59, microsecond=999999)

    if lo is not None and hi is not None and lo > hi:
        raise DateContractError(
            f"date_from ({lo.isoformat()}) позже date_to ({hi.isoformat()})")

    return DateWindow(
        requested_date_axis=normalize_axis(axis, default=default_axis) if axis
        else default_axis,
        date_axis_used=used,
        date_from=lo.astimezone(datetime.UTC) if lo else None,
        date_to=hi.astimezone(datetime.UTC) if hi else None,
        date_from_input=str(date_from) if date_from not in (None, "") else None,
        date_to_input=str(date_to) if date_to not in (None, "") else None,
        from_was_date_only=lo_date_only,
        to_was_date_only=hi_date_only,
    )


def day_bounds(day: datetime.date) -> tuple[datetime.datetime, datetime.datetime]:
    """Московские сутки целиком, в UTC. Удобно для тестов границ."""
    window = resolve_window(date_from=day, date_to=day, default_axis=AXIS_CREATED)
    assert window.date_from is not None and window.date_to is not None
    return window.date_from, window.date_to
