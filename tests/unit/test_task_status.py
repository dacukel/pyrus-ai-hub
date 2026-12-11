"""Этап G3, раздел G3B-7/19: канонический фактический статус — open/closed/
overdue/without_due_date/reopened/unknown. Источник — реальные поля Pyrus,
НЕ AI-анализ."""

import datetime

from app.services.task_status import BusinessStatus, compute_task_status

_NOW = datetime.datetime(2026, 8, 23, 12, 0, 0, tzinfo=datetime.UTC)


class _FakeTask:
    def __init__(
        self,
        is_archived: bool,
        due_date: datetime.datetime | None,
        close_date: datetime.datetime | None = None,
        current_step: int | None = 1,
    ) -> None:
        self.is_archived = is_archived
        self.due_date = due_date
        self.close_date = close_date
        self.current_step = current_step


def test_open_task_without_due_date() -> None:
    status = compute_task_status(_FakeTask(is_archived=False, due_date=None), now=_NOW)
    assert status.pyrus_is_closed is False
    assert status.pyrus_overdue is False
    assert status.business_status == "open"


def test_open_task_with_future_due_date_is_not_overdue() -> None:
    future = _NOW + datetime.timedelta(days=3)
    status = compute_task_status(_FakeTask(is_archived=False, due_date=future), now=_NOW)
    assert status.pyrus_overdue is False
    assert status.business_status == "open"


def test_open_task_with_past_due_date_is_overdue() -> None:
    past = _NOW - datetime.timedelta(days=1)
    status = compute_task_status(_FakeTask(is_archived=False, due_date=past), now=_NOW)
    assert status.pyrus_overdue is True
    assert status.business_status == "overdue"


def test_closed_task_is_never_overdue_even_with_past_due_date() -> None:
    past = _NOW - datetime.timedelta(days=10)
    close_date = _NOW - datetime.timedelta(days=1)
    status = compute_task_status(
        _FakeTask(is_archived=True, due_date=past, close_date=close_date), now=_NOW
    )
    assert status.pyrus_overdue is False
    assert status.business_status == "closed"
    assert status.pyrus_close_date == close_date


def test_pyrus_is_closed_and_is_archived_are_the_same_signal() -> None:
    # Pyrus API не предоставляет отдельный флаг is_archived на task detail —
    # раздел G3B-7 запрещает выдумывать отсутствующий сигнал.
    status = compute_task_status(_FakeTask(is_archived=True, due_date=None), now=_NOW)
    assert status.pyrus_is_closed == status.pyrus_is_archived is True


def test_business_status_is_one_of_known_values() -> None:
    known: set[BusinessStatus] = {"open", "overdue", "closed", "unknown"}
    for is_archived, due in ((False, None), (False, _NOW - datetime.timedelta(1)), (True, None)):
        status = compute_task_status(_FakeTask(is_archived=is_archived, due_date=due), now=_NOW)
        assert status.business_status in known


def test_current_step_is_passed_through() -> None:
    status = compute_task_status(_FakeTask(is_archived=False, due_date=None, current_step=3), now=_NOW)
    assert status.pyrus_current_step == 3
