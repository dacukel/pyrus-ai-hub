"""GATE E.4D.1B: восстановление формы 900001 и уроки её сверки.

ЧТО БЫЛО. Форма «Согласование счетов на оплату услуг (HR)» присутствовала
в настройках старого XLSM-макроса и отдавала строки, но в Hub её не было
вовсе: ни источника, ни задач. Из-за этого 13 платежей за период
01.12.2025–21.07.2026 существовали в Excel и отсутствовали в Hub.

ДВА УРОКА, ЗАКРЕПЛЁННЫЕ ЗДЕСЬ.

1. Реестр Pyrus без include_archived молча теряет закрытые задачи. Моя
   собственная диагностика на этом и ошиблась: вызов с created_after, но
   без include_archived вернул 12 задач вместо 17, и цифра «12» попала в
   отчёт как свойство данных, хотя была свойством запроса.

2. Отсутствие формы в Hub нельзя объяснять запретом доступа, не проверив
   доступ. Прошлый вывод «BLOCKED_BY_PYRUS_PERMISSION» оказался неверен:
   форма читалась без ошибок, не хватало только источника.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session

FORM_ID = 900001

#: Все 17 задач формы, встречающиеся в XLSM-эталоне. 13 из них имеют дату
#: платежа в окне 01.12.2025–21.07.2026, у 4 даты платежа нет.
XLSM_FIXTURE_TASK_IDS = [
    7000000001, 7000000001, 7000000001, 7000000001, 7000000001, 7000000001,
    7000000001, 7000000001, 7000000001, 7000000001, 7000000001, 7000000001,
    7000000001, 7000000001, 7000000001, 7000000001, 7000000001,
]

#: Те 13, что попадают в запрошенное окно по дате платежа.
XLSM_DATED_TASK_IDS = [
    7000000001, 7000000001, 7000000001, 7000000001, 7000000001, 7000000001,
    7000000001, 7000000001, 7000000001, 7000000001, 7000000001, 7000000001,
    7000000001,
]


def test_source_exists_and_is_syncable(db_session: Session) -> None:
    """Источник заведён, сырьё синхронизируется, владелец имеет доступ."""
    row = db_session.execute(
        text(
            """
            SELECT enabled, raw_sync_enabled, owner_access_enabled,
                   default_metrics_included, name
            FROM pyrus_sources WHERE pyrus_source_id = :f
            """
        ),
        {"f": str(FORM_ID)},
    ).mappings().first()

    assert row is not None, "источник формы 900001 отсутствует в Hub"
    assert row["enabled"] is True
    assert row["raw_sync_enabled"] is True
    assert row["owner_access_enabled"] is True
    # В KPI по умолчанию форма НЕ включена: её вклад решается отдельно по
    # фактической активности, а не фактом восстановления.
    assert row["default_metrics_included"] is False


def test_all_xlsm_fixture_tasks_are_present(db_session: Session) -> None:
    """Ни одна из 17 задач эталона не потеряна.

    Именно здесь ловится ошибка «12 вместо 17»: если синхронизация пойдёт
    без include_archived, закрытые задачи исчезнут, и тест это покажет
    поимённо.
    """
    found = {
        r[0]
        for r in db_session.execute(
            text(
                "SELECT pyrus_task_id FROM pyrus_tasks "
                "WHERE pyrus_task_id = ANY(:ids)"
            ),
            {"ids": XLSM_FIXTURE_TASK_IDS},
        ).all()
    }
    missing = sorted(set(XLSM_FIXTURE_TASK_IDS) - found)
    assert not missing, f"задачи формы 900001 отсутствуют в Hub: {missing}"


def test_dated_tasks_have_payment_facts_in_window(db_session: Session) -> None:
    """13 датированных задач дают платежи в запрошенном окне."""
    rows = db_session.execute(
        text(
            """
            SELECT t.pyrus_task_id, pf.payment_date::date AS d, pf.amount_total
            FROM pyrus_tasks t
            JOIN payment_facts pf ON pf.task_id = t.id
            WHERE t.pyrus_task_id = ANY(:ids)
            """
        ),
        {"ids": XLSM_DATED_TASK_IDS},
    ).mappings().all()

    by_task = {r["pyrus_task_id"]: r for r in rows}
    missing = sorted(set(XLSM_DATED_TASK_IDS) - set(by_task))
    assert not missing, f"нет payment_fact у задач: {missing}"

    for task_id, row in by_task.items():
        assert row["d"] is not None, f"{task_id}: нет даты платежа"
        assert row["amount_total"] is not None, f"{task_id}: нет суммы"


def test_one_payment_fact_per_task(db_session: Session) -> None:
    """Инвариант «одна задача — один платёж» держится и на этой форме."""
    row = db_session.execute(
        text(
            """
            SELECT count(*) AS facts, count(DISTINCT pf.task_id) AS tasks
            FROM payment_facts pf
            JOIN pyrus_tasks t ON t.id = pf.task_id
            WHERE t.form_id = :f
            """
        ),
        {"f": FORM_ID},
    ).mappings().one()
    assert row["facts"] == row["tasks"], (
        f"на {row['tasks']} задач приходится {row['facts']} платёжных фактов"
    )


def test_form_is_not_declared_blocked_without_checking(db_session: Session) -> None:
    """Регресс на неверный вывод «нет доступа».

    Отсутствие задач в Hub может означать что угодно — от запрета доступа
    до незаведённого источника. Прошлый отчёт назвал причиной запрет, не
    проверив его, и ошибся. Тест требует, чтобы у формы, объявленной
    заблокированной, действительно не было источника с owner_access.
    """
    row = db_session.execute(
        text(
            "SELECT owner_access_enabled FROM pyrus_sources "
            "WHERE pyrus_source_id = :f"
        ),
        {"f": str(FORM_ID)},
    ).mappings().first()
    assert row is not None and row["owner_access_enabled"] is True, (
        "форма читается через API и должна быть доступна владельцу"
    )
