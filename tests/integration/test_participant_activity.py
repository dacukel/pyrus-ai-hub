"""Массовый поиск участия сотрудников.

Инварианты, которые здесь защищаются, найдены на живых данных:

1. Период считается по дате ДЕЙСТВИЯ. Задача, созданная в марте и
   согласованная в сентябре, обязана попасть в сентябрьскую выборку.
   Фильтр по created_at задачи давал бы ноль и читался как «не участвовал».

2. Несколько действий в одной задаче — это одна задача, но все действия.
   Схлопывание до одного действия теряло бы ответ на вопрос «что именно
   он там делал».

3. Агрегаты считаются по всему совпадению, а не по странице. Иначе
   «найдено 2» при limit=2 выглядело бы полным ответом, будучи обрезком.

4. Ненайденный сотрудник называется явно. Пустой результат без пометки
   неотличим от «не участвовал» — это разные утверждения.
"""

import datetime
import uuid

import pytest
from sqlalchemy.orm import Session

from app.db.models.task import PyrusComment, PyrusTask
from app.services import participants

MSK = datetime.timezone(datetime.timedelta(hours=3))

ANNA = {"id": 7000000001, "email": "anna@example.test",
        "first_name": "Анна", "last_name": "Тестова"}
BORIS = {"id": 7000000001, "email": "boris@example.test",
         "first_name": "Борис", "last_name": "Проверкин"}


def _task(db: Session, *, created: datetime.datetime, author_id: int | None = None,
          archived: bool = False, form_id: int = 999001) -> PyrusTask:
    now = datetime.datetime.now(datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=uuid.uuid4().int % 800_000_000 + 100_000_000,
        form_id=form_id,
        create_date=created,
        last_modified_date=created,
        normalized_payload={"id": 1, "text": "Тестовая задача участия"},
        first_seen_at=now,
        last_seen_at=now,
        is_archived=archived,
        author_id=author_id,
        author_name="Автор Тестовый" if author_id else None,
    )
    db.add(task)
    db.flush()
    return task


def _event(db: Session, task: PyrusTask, who: dict, event_type: str,
           at: datetime.datetime, detail: dict | None = None) -> None:
    db.add(
        PyrusComment(
            pyrus_comment_id=uuid.uuid4().int % 800_000_000 + 100_000_000,
            task_id=task.id,
            create_date=at,
            author_ref=who,
            event_type=event_type,
            event_detail=detail,
            created_at=datetime.datetime.now(datetime.UTC),
        )
    )
    db.flush()


def test_window_filters_by_event_date_not_task_creation(db_session: Session) -> None:
    """Главный инвариант: задача из марта с сентябрьским действием найдена."""
    task = _task(db_session, created=datetime.datetime(2026, 3, 1, tzinfo=MSK))
    _event(db_session, task, ANNA, "approval",
           datetime.datetime(2026, 9, 16, 11, 0, tzinfo=MSK),
           {"approval_choice": "approved"})

    res = participants.search_participant_activity(
        db_session, participants=["Тестова"],
        event_date_from="2026-09-14", event_date_to="2026-09-20",
    )
    ids = [t["task_id"] for t in res["tasks"]]
    assert task.pyrus_task_id in ids
    assert res["matched_unique_tasks"] >= 1
    assert "дата события" in res["date_axis_used"]


def test_event_outside_window_is_excluded(db_session: Session) -> None:
    task = _task(db_session, created=datetime.datetime(2026, 3, 1, tzinfo=MSK))
    _event(db_session, task, ANNA, "comment",
           datetime.datetime(2026, 9, 25, 10, 0, tzinfo=MSK))
    res = participants.search_participant_activity(
        db_session, participants=["Тестова"],
        event_date_from="2026-09-14", event_date_to="2026-09-20",
    )
    assert task.pyrus_task_id not in [t["task_id"] for t in res["tasks"]]


def test_window_boundaries_are_inclusive_in_moscow(db_session: Session) -> None:
    """23:59 последнего дня по Москве ещё внутри окна."""
    task = _task(db_session, created=datetime.datetime(2026, 9, 20, tzinfo=MSK))
    _event(db_session, task, ANNA, "comment",
           datetime.datetime(2026, 9, 20, 23, 59, 30, tzinfo=MSK))
    res = participants.search_participant_activity(
        db_session, participants=["Тестова"],
        event_date_from="2026-09-14", event_date_to="2026-09-20",
    )
    assert task.pyrus_task_id in [t["task_id"] for t in res["tasks"]]


def test_several_actions_in_one_task_count_task_once_but_keep_all_actions(
    db_session: Session
) -> None:
    task = _task(db_session, created=datetime.datetime(2026, 9, 15, tzinfo=MSK))
    for et, hour in (("comment", 10), ("approval", 11), ("field_update", 12)):
        _event(db_session, task, ANNA, et,
               datetime.datetime(2026, 9, 15, hour, tzinfo=MSK))

    res = participants.search_participant_activity(
        db_session, participants=["Тестова"],
        event_date_from="2026-09-15", event_date_to="2026-09-15",
    )
    mine = [t for t in res["tasks"] if t["task_id"] == task.pyrus_task_id]
    assert len(mine) == 1, "задача обязана встретиться ровно один раз"
    assert len(mine[0]["actions"]) == 3, "все три действия обязаны остаться"
    assert {a["event_type"] for a in mine[0]["actions"]} == {
        "comment", "approval", "field_update"
    }


def test_task_creation_counts_as_participation(db_session: Session) -> None:
    task = _task(
        db_session,
        created=datetime.datetime(2026, 9, 16, 9, tzinfo=MSK),
        author_id=ANNA["id"],
    )
    _event(db_session, task, BORIS, "comment",
           datetime.datetime(2026, 9, 16, 10, tzinfo=MSK))
    res = participants.search_participant_activity(
        db_session, participants=[str(ANNA["id"])],
        event_date_from="2026-09-16", event_date_to="2026-09-16",
    )
    mine = [t for t in res["tasks"] if t["task_id"] == task.pyrus_task_id]
    assert mine, "создание задачи — тоже участие"
    assert any(a["event_type"] == "task_created" for a in mine[0]["actions"])


def test_intersection_lists_tasks_touched_by_both(db_session: Session) -> None:
    shared = _task(db_session, created=datetime.datetime(2026, 9, 17, tzinfo=MSK))
    _event(db_session, shared, ANNA, "comment",
           datetime.datetime(2026, 9, 17, 10, tzinfo=MSK))
    _event(db_session, shared, BORIS, "approval",
           datetime.datetime(2026, 9, 17, 11, tzinfo=MSK),
           {"approval_choice": "approved"})
    only_anna = _task(db_session, created=datetime.datetime(2026, 9, 17, tzinfo=MSK))
    _event(db_session, only_anna, ANNA, "comment",
           datetime.datetime(2026, 9, 17, 12, tzinfo=MSK))

    res = participants.search_participant_activity(
        db_session, participants=["Тестова", "Проверкин"],
        event_date_from="2026-09-17", event_date_to="2026-09-17",
    )
    inter = {r["task_id"] for r in res["intersection_tasks"]}
    assert shared.pyrus_task_id in inter
    assert only_anna.pyrus_task_id not in inter
    names = set(res["by_participant"])
    assert any("Тестова" in n for n in names)
    assert any("Проверкин" in n for n in names)


def test_unresolved_participant_is_named_not_silently_empty(
    db_session: Session
) -> None:
    res = participants.search_participant_activity(
        db_session, participants=["Такогочеловеканетвообще"],
        event_date_from="2026-09-14", event_date_to="2026-09-20",
    )
    assert res["participants_unresolved"] == ["Такогочеловеканетвообще"]
    assert res["matched_unique_tasks"] == 0
    assert "не значит" in res["note"]


def test_aggregates_count_whole_match_not_just_the_page(
    db_session: Session
) -> None:
    day = datetime.datetime(2026, 9, 18, tzinfo=MSK)
    for i in range(5):
        t = _task(db_session, created=day)
        _event(db_session, t, ANNA, "comment", day + datetime.timedelta(minutes=i))

    res = participants.search_participant_activity(
        db_session, participants=["Тестова"],
        event_date_from="2026-09-18", event_date_to="2026-09-18",
        limit=2,
    )
    assert res["matched_unique_tasks"] >= 5, "агрегат обрезан страницей"
    assert len(res["tasks"]) == 2
    assert res["pagination"]["complete"] is False
    assert res["pagination"]["total_tasks"] == res["matched_unique_tasks"]


def test_pagination_walks_the_whole_set_without_repeats(
    db_session: Session
) -> None:
    day = datetime.datetime(2026, 9, 19, tzinfo=MSK)
    made = []
    for i in range(4):
        t = _task(db_session, created=day)
        _event(db_session, t, ANNA, "comment", day + datetime.timedelta(minutes=i))
        made.append(t.pyrus_task_id)

    seen: list[int] = []
    for off in (0, 2):
        res = participants.search_participant_activity(
            db_session, participants=["Тестова"],
            event_date_from="2026-09-19", event_date_to="2026-09-19",
            limit=2, offset=off,
        )
        seen.extend(t["task_id"] for t in res["tasks"])
    assert len(seen) == len(set(seen)), "страницы пересеклись"
    assert set(made) <= set(seen)


def test_event_type_filter_narrows_the_result(db_session: Session) -> None:
    task = _task(db_session, created=datetime.datetime(2026, 9, 21, tzinfo=MSK))
    _event(db_session, task, ANNA, "comment",
           datetime.datetime(2026, 9, 21, 10, tzinfo=MSK))
    _event(db_session, task, ANNA, "approval",
           datetime.datetime(2026, 9, 21, 11, tzinfo=MSK),
           {"approval_choice": "approved"})

    res = participants.search_participant_activity(
        db_session, participants=["Тестова"],
        event_date_from="2026-09-21", event_date_to="2026-09-21",
        event_types=["approval"],
    )
    mine = [t for t in res["tasks"] if t["task_id"] == task.pyrus_task_id]
    assert mine
    assert {a["event_type"] for a in mine[0]["actions"]} == {"approval"}
    assert mine[0]["actions"][0]["details"] == "решение: approved"


def test_archived_tasks_are_excluded_unless_asked(db_session: Session) -> None:
    task = _task(db_session, created=datetime.datetime(2026, 9, 22, tzinfo=MSK),
                 archived=True)
    _event(db_session, task, ANNA, "comment",
           datetime.datetime(2026, 9, 22, 10, tzinfo=MSK))

    closed = participants.search_participant_activity(
        db_session, participants=["Тестова"],
        event_date_from="2026-09-22", event_date_to="2026-09-22",
    )
    assert task.pyrus_task_id not in [t["task_id"] for t in closed["tasks"]]

    opened = participants.search_participant_activity(
        db_session, participants=["Тестова"],
        event_date_from="2026-09-22", event_date_to="2026-09-22",
        include_archived=True,
    )
    assert task.pyrus_task_id in [t["task_id"] for t in opened["tasks"]]


def test_form_filter_restricts_to_requested_forms(db_session: Session) -> None:
    day = datetime.datetime(2026, 9, 23, tzinfo=MSK)
    a = _task(db_session, created=day, form_id=999001)
    b = _task(db_session, created=day, form_id=999002)
    _event(db_session, a, ANNA, "comment", day)
    _event(db_session, b, ANNA, "comment", day)

    res = participants.search_participant_activity(
        db_session, participants=["Тестова"],
        event_date_from="2026-09-23", event_date_to="2026-09-23",
        form_ids=[999001],
    )
    ids = [t["task_id"] for t in res["tasks"]]
    assert a.pyrus_task_id in ids
    assert b.pyrus_task_id not in ids


def test_reversed_window_is_refused(db_session: Session) -> None:
    with pytest.raises(participants.ParticipantQueryError):
        participants.search_participant_activity(
            db_session, participants=["Тестова"],
            event_date_from="2026-09-20", event_date_to="2026-09-14",
        )


def test_empty_participants_is_refused(db_session: Session) -> None:
    with pytest.raises(participants.ParticipantQueryError):
        participants.search_participant_activity(db_session, participants=[])


def test_coverage_names_what_is_missing(db_session: Session) -> None:
    res = participants.search_participant_activity(
        db_session, participants=["Тестова"],
        event_date_from="2026-09-15", event_date_to="2026-09-15",
    )
    cov = res["coverage"]
    assert cov["forms_in_catalog"] > 0
    assert "forms_not_syncing_last_24h" in cov
    assert cov["limitations"], "ограничения обязаны быть названы"
    assert set(participants.ALL_EVENT_TYPES) == set(cov["event_types_covered"])
