"""Безопасная постраничная пагинация register по id.

Live-тест Этапа B подтвердил критическую особенность: фильтр `id=gt<value>`
Pyrus API v4 ведёт себя инклюзивно (как `>=`, а не строгое `>`) — граничная
задача повторяется на следующей странице. Наивный цикл без защиты может
зациклиться. См. docs/SYNC_DESIGN.md.
"""

from dataclasses import dataclass
from typing import Any

from app.core.exceptions import AppError


class PaginationNoProgressError(AppError):
    """Курсор пагинации не продвинулся вперёд — остановка вместо бесконечного цикла."""


@dataclass(frozen=True)
class PageOutcome:
    """Результат обработки одной страницы register."""

    new_tasks: list[dict[str, Any]]
    """Задачи страницы с id, строго большим, чем предыдущий курсор (дубликат границы отброшен)."""
    next_cursor: int | None
    """max(id) среди задач страницы (для следующего запроса id=gt<next_cursor>)."""
    is_last_page: bool
    """True, если страница вернула меньше tasks, чем запрошенный item_count."""


def process_page(
    tasks: list[dict[str, Any]], *, cursor_last_id: int | None, item_count: int
) -> PageOutcome:
    """Отбрасывает инклюзивную границу и проверяет реальный прогресс курсора.

    Поднимает PaginationNoProgressError, если после отбрасывания уже виденных id
    новых задач не осталось (курсор не продвинулся) — это самое важное правило
    Этапа C: система должна остановиться с понятным статусом, а не зациклиться.
    """
    if cursor_last_id is None:
        new_tasks = list(tasks)
    else:
        new_tasks = [t for t in tasks if int(t["id"]) > cursor_last_id]

    is_last_page = len(tasks) < item_count

    if not new_tasks:
        if not tasks or is_last_page:
            # Пустая страница, либо страница короче item_count и содержит только
            # инклюзивную границу (id=gt<cursor> вернул сам cursor и больше ничего) —
            # это естественный конец диапазона, а не ошибка пагинации.
            return PageOutcome(new_tasks=[], next_cursor=cursor_last_id, is_last_page=True)
        # Страница ПОЛНАЯ (item_count элементов), но прогресса нет — это подозрительно:
        # либо API вернул только дубликаты границы при наличии данных дальше (баг/аномалия),
        # либо наша фильтрация сломана. Останавливаемся, а не рискуем бесконечным циклом.
        raise PaginationNoProgressError(
            f"Курсор не продвинулся: полная страница ({len(tasks)} задач), "
            f"но все id <= {cursor_last_id}. Возможный бесконечный цикл, остановка."
        )

    new_max_id = max(int(t["id"]) for t in new_tasks)
    if cursor_last_id is not None and new_max_id <= cursor_last_id:
        raise PaginationNoProgressError(
            f"Курсор не продвинулся: new_last_id={new_max_id} <= last_id={cursor_last_id}"
        )

    return PageOutcome(new_tasks=new_tasks, next_cursor=new_max_id, is_last_page=is_last_page)
