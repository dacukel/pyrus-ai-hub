"""Тесты на самое критичное правило Этапа C: безопасная пагинация register.

Live-тест Этапа B подтвердил, что id=gt<value> инклюзивен (ведёт себя как >=).
"""

import pytest

from app.services.sync.pagination import PaginationNoProgressError, process_page


def _task(task_id: int) -> dict:
    return {"id": task_id}


def test_first_page_no_cursor_takes_all_tasks() -> None:
    tasks = [_task(1), _task(2), _task(3)]
    outcome = process_page(tasks, cursor_last_id=None, item_count=10)
    assert [t["id"] for t in outcome.new_tasks] == [1, 2, 3]
    assert outcome.next_cursor == 3
    assert outcome.is_last_page is True


def test_inclusive_boundary_duplicate_is_dropped() -> None:
    # id=gt100 вернул саму границу 100 (подтверждено live-тестом) + новые задачи.
    tasks = [_task(100), _task(105), _task(110)]
    outcome = process_page(tasks, cursor_last_id=100, item_count=10)
    assert [t["id"] for t in outcome.new_tasks] == [105, 110]
    assert outcome.next_cursor == 110


def test_full_page_with_only_boundary_duplicate_raises_no_progress() -> None:
    # Полная страница (item_count=1), но единственный элемент — сама граница.
    tasks = [_task(100)]
    with pytest.raises(PaginationNoProgressError):
        process_page(tasks, cursor_last_id=100, item_count=1)


def test_short_final_page_with_only_boundary_is_natural_end_not_error() -> None:
    # Страница короче item_count и содержит только границу — конец диапазона,
    # НЕ ошибка (регрессионный тест на баг, найденный при разработке).
    tasks = [_task(100)]
    outcome = process_page(tasks, cursor_last_id=100, item_count=5)
    assert outcome.new_tasks == []
    assert outcome.is_last_page is True
    assert outcome.next_cursor == 100


def test_empty_page_is_natural_end() -> None:
    outcome = process_page([], cursor_last_id=100, item_count=5)
    assert outcome.new_tasks == []
    assert outcome.is_last_page is True
    assert outcome.next_cursor == 100


def test_is_last_page_false_when_page_is_full() -> None:
    tasks = [_task(i) for i in range(1, 6)]
    outcome = process_page(tasks, cursor_last_id=None, item_count=5)
    assert outcome.is_last_page is False


def test_is_last_page_true_when_page_is_short() -> None:
    tasks = [_task(1), _task(2)]
    outcome = process_page(tasks, cursor_last_id=None, item_count=5)
    assert outcome.is_last_page is True


def test_full_page_entirely_below_cursor_raises_no_progress() -> None:
    # Аномалия: полная страница, но все id <= курсора (ничего не отфильтровано выше
    # границы) — подозрительно, останавливаемся вместо риска бесконечного цикла.
    tasks = [_task(50), _task(90)]
    with pytest.raises(PaginationNoProgressError):
        process_page(tasks, cursor_last_id=100, item_count=2)
