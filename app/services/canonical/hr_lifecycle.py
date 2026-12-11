"""GATE E.4D, разделы 8/9/10: воронка кандидатов, жизненный цикл, зарплата.

ЧТО БЫЛО СЛОМАНО В ОТВЕТАХ. Числа задач выдавались за факты о людях:

  383 собеседования        ->  «383 принято»
  40 заявок на оформление  ->  «40 новых сотрудников»
  493 карточки сотрудника  ->  «штат 493»

Ни одно из этих равенств не следует из данных. Собеседование — это
событие, а не наём; заявка на оформление — намерение, а не выход на
работу; карточка сотрудника не содержит признака «работает сейчас».
Здесь каждое число сопровождается тем, чем оно является, и отдельно —
тем, что из него НЕ следует.

ЛИЧНОСТЬ КАНДИДАТА. В формах нет ни идентификатора кандидата, ни email,
ни телефона (проверено осмотром полей форм 700021/700022/700020).
Единственный доступный ключ — нормализованное ФИО. Поэтому связь
«собеседование -> оформление -> карточка» помечается `probable`, а не
`confirmed`: однофамильцы существуют, и раздел 8 прямо запрещает считать
нечёткое совпадение подтверждённым.

ЗАРПЛАТА. Формы расчётных листков и табелей в Pyrus заведены, но ПУСТЫ
(0 задач; одна прямо названа «пока на паузе»). Значит факта выплаты
зарплаты в Pyrus нет, и суммировать вместо него прочие платежи нельзя.
"""

from __future__ import annotations

import datetime
import re
import unicodedata
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

# --- формы (найдены по каталогу источников, а не заданы наугад) -----------

FORM_INTERVIEW = 700021          # Собеседование с кандидатом (HRM)
FORM_VACANCY_REQUEST = 700026    # Заявка на поиск сотрудника (HRM)
FORM_ONBOARDING = 700022         # Заявка на оформление сотрудника
FORM_EMPLOYEE_CARD = 700020      # Пример кадровой формы
FORM_TERMINATION = 700023        # Увольнение линейного персонала
FORM_CLEARANCE = 700024           # Увольнение сотрудника. Обходной лист.

#: Формы, где ищется факт выплаты зарплаты. Если ни в одной нет задач —
#: источника нет, и это ответ, а не повод искать замену.
PAYROLL_FORM_PATTERNS = ("расчетн", "расчётн", "табель", "зарплат", "фот", "оклад")

# --- статусы воронки (раздел 8) -------------------------------------------

INTERVIEW_CREATED = "INTERVIEW_CREATED"
INTERVIEW_COMPLETED = "INTERVIEW_COMPLETED"
REJECTED = "REJECTED"
WAITING_DECISION = "WAITING_DECISION"
OFFERED = "OFFERED"
OFFER_ACCEPTED = "OFFER_ACCEPTED"
ONBOARDING_STARTED = "ONBOARDING_STARTED"
ONBOARDING_CANCELLED = "ONBOARDING_CANCELLED"
HIRED = "HIRED"
NO_SHOW = "NO_SHOW"
UNKNOWN = "UNKNOWN"

# --- состояния сотрудника (раздел 9) --------------------------------------

PLANNED = "PLANNED"
ONBOARDING = "ONBOARDING"
ACTIVE = "ACTIVE"
LEAVE = "LEAVE"
TERMINATION_IN_PROGRESS = "TERMINATION_IN_PROGRESS"
TERMINATED = "TERMINATED"
CANCELLED = "CANCELLED"

# --- уровни достоверности -------------------------------------------------

CONFIRMED = "confirmed"
PROBABLE = "probable"
UNKNOWN_LEVEL = "unknown"

DATA_NOT_AVAILABLE_IN_PYRUS = "DATA_NOT_AVAILABLE_IN_PYRUS"

_SPACES = re.compile(r"\s+")


def normalize_person(value: str | None) -> str | None:
    """Нормализованное ФИО: NFC, без лишних пробелов, нижний регистр.

    NFC, а не NFKC: последний разлагает типографские символы и уже
    портил данные в этом проекте (№ -> No).
    """
    if not value:
        return None
    text_value = unicodedata.normalize("NFC", str(value))
    text_value = _SPACES.sub(" ", text_value).strip().lower().replace("ё", "е")
    return text_value or None


def _task_counts(db: Session, form_id: int, date_from: str | None = None,
                 date_to: str | None = None) -> int:
    sql = "SELECT count(*) FROM pyrus_tasks WHERE form_id = :f"
    params: dict[str, Any] = {"f": form_id}
    if date_from:
        sql += " AND create_date >= CAST(:df AS timestamptz)"
        params["df"] = date_from
    if date_to:
        sql += " AND create_date < CAST(:dt AS timestamptz) + interval '1 day'"
        params["dt"] = date_to
    return int(db.execute(text(sql), params).scalar_one())


def payroll_coverage(db: Session) -> dict[str, Any]:
    """Есть ли в Pyrus факт ВЫПЛАТЫ зарплаты (раздел 10).

    Отвечает на вопрос честно: формы заведены, но пусты. Подменять их
    суммой прочих платежей нельзя — «заявка на перевод» и «оклад» это не
    выплаченная зарплата.
    """
    like = " OR ".join(f"s.name ILIKE '%{p}%'" for p in PAYROLL_FORM_PATTERNS)
    rows = db.execute(
        text(
            f"""
            SELECT s.pyrus_source_id, s.name, s.enabled,
                   (SELECT count(*) FROM pyrus_tasks t
                     WHERE t.form_id::text = s.pyrus_source_id) AS tasks
            FROM pyrus_sources s WHERE {like}
            ORDER BY tasks DESC
            """
        )
    ).mappings().all()

    candidates = [dict(r) for r in rows]
    with_data = [c for c in candidates if c["tasks"] > 0]

    return {
        "answer_status": (
            "AVAILABLE" if with_data else DATA_NOT_AVAILABLE_IN_PYRUS
        ),
        "payroll_forms_found": len(candidates),
        "payroll_forms_with_data": len(with_data),
        "forms": [
            {"form_id": c["pyrus_source_id"], "name": c["name"], "tasks": c["tasks"]}
            for c in candidates
        ],
        "required_external_source": None if with_data else ["1C", "payroll", "bank"],
        "explanation": (
            "Формы расчётных листков и табелей в Pyrus заведены, но не содержат "
            "ни одной задачи, поэтому факта выплаты зарплаты в Pyrus нет. "
            "Суммировать вместо него другие платежи нельзя: оклад в заявке на "
            "перевод — это условие, а не выплата. Сумма зарплаты определяется "
            "только по внешнему источнику (1С, банк, расчётная система)."
            if not with_data else
            "Найден источник с данными — см. forms."
        ),
    }


def candidate_funnel(
    db: Session, *, date_from: str | None = None, date_to: str | None = None
) -> dict[str, Any]:
    """Воронка кандидатов (раздел 8).

    Возвращает СОБЫТИЯ и связи между ними, а не выдуманные исходы. Ни одно
    число не называется «принято», пока связь не подтверждена.
    """
    interviews = _task_counts(db, FORM_INTERVIEW, date_from, date_to)
    onboarding = _task_counts(db, FORM_ONBOARDING, date_from, date_to)
    cards = _task_counts(db, FORM_EMPLOYEE_CARD, date_from, date_to)
    terminations = _task_counts(db, FORM_TERMINATION, date_from, date_to)
    clearance = _task_counts(db, FORM_CLEARANCE, date_from, date_to)

    # Связь «увольнение -> оформление» существует ЯВНО: в форме увольнения
    # есть поле со ссылкой на задачу оформления. Это единственная
    # подтверждённая связь в HR-контуре, остальные пришлось бы строить по
    # ФИО, что подтверждением не является.
    linked_terminations = db.execute(
        text(
            """
            SELECT count(*) FROM pyrus_tasks t
            WHERE t.form_id = :f AND t.normalized_payload::text ILIKE '%pyrus.com/t#id%'
            """
        ),
        {"f": FORM_TERMINATION},
    ).scalar_one()

    return {
        "period": {"date_from": date_from, "date_to": date_to},
        "events": {
            "interviews": {
                "value": interviews,
                "means": "создано задач собеседования",
                "does_not_mean": "принято кандидатов",
                "confidence": CONFIRMED,
            },
            "onboarding_requests": {
                "value": onboarding,
                "means": "создано заявок на оформление",
                "does_not_mean": "вышло новых сотрудников",
                "confidence": CONFIRMED,
            },
            "employee_cards": {
                "value": cards,
                "means": "заведено карточек сотрудника",
                "does_not_mean": "текущая численность",
                "confidence": CONFIRMED,
            },
            "terminations": {
                "value": terminations,
                "means": "создано задач увольнения",
                "confidence": CONFIRMED,
            },
            "clearance_sheets": {
                "value": clearance,
                "means": "обходных листов",
                "confidence": CONFIRMED,
            },
        },
        "outcomes": {
            "accepted": {
                "value": None,
                "status": UNKNOWN,
                "reason": (
                    "в форме собеседования нет поля с исходом, а связь с "
                    "оформлением строится только по ФИО — это probable, не факт"
                ),
            },
            "hired": {
                "value": None,
                "status": UNKNOWN,
                "reason": "факт выхода на работу отдельной формой не фиксируется",
            },
            "rejected": {"value": None, "status": UNKNOWN, "reason": "нет поля отказа"},
        },
        "linkage": {
            "termination_to_onboarding_links": int(linked_terminations),
            "link_type": "explicit_task_url_field",
            "confidence": CONFIRMED,
            "candidate_identity_keys_available": ["normalized_full_name"],
            "candidate_identity_keys_missing": ["candidate_id", "email", "phone"],
            "note": (
                "Идентификаторов кандидата, email и телефона в формах нет, "
                "поэтому связь собеседование->оформление->карточка возможна "
                "только по ФИО и подтверждённой не считается."
            ),
        },
        "conversion_rates": {
            "value": None,
            "status": UNKNOWN,
            "reason": "конверсия требует подтверждённой связи кандидата, её нет",
        },
        "coverage": {
            "forms_used": [FORM_INTERVIEW, FORM_ONBOARDING, FORM_EMPLOYEE_CARD,
                           FORM_TERMINATION, FORM_CLEARANCE],
            "identity_resolution": PROBABLE,
        },
    }


def headcount_as_of(db: Session, as_of: str | None = None) -> dict[str, Any]:
    """Численность на дату (раздел 9).

    493 карточки не равны 493 работающим. Карточка — это заведённая
    запись, а не признак занятости: в ней нет ни статуса, ни даты
    увольнения. Поэтому подтверждённой численности Hub НЕ выдаёт.
    """
    as_of_date = as_of or datetime.date.today().isoformat()
    cards = _task_counts(db, FORM_EMPLOYEE_CARD)
    terminations_total = _task_counts(db, FORM_TERMINATION)
    clearance_total = _task_counts(db, FORM_CLEARANCE)
    onboarding_total = _task_counts(db, FORM_ONBOARDING)

    return {
        "as_of": as_of_date,
        "headcount": {
            "value": None,
            "status": UNKNOWN,
            "reason": (
                "карточка сотрудника не содержит признака занятости, а связь "
                "карточки с увольнением по ФИО подтверждением не является"
            ),
        },
        "components": {
            "employee_cards_total": {"value": cards, "confidence": CONFIRMED,
                                     "means": "заведено карточек, не работающих людей"},
            "onboarding_requests_total": {"value": onboarding_total, "confidence": CONFIRMED},
            "termination_tasks_total": {"value": terminations_total, "confidence": CONFIRMED},
            "clearance_sheets_total": {"value": clearance_total, "confidence": CONFIRMED},
        },
        "upper_bound_estimate": {
            "value": max(cards - terminations_total, 0),
            "confidence": PROBABLE,
            "reason": (
                "карточки минус задачи увольнения; оценка сверху, потому что "
                "часть карточек может относиться к неработающим, а часть "
                "увольнений — к людям без карточки"
            ),
        },
        "required_for_confirmed_headcount": [
            "признак занятости в карточке сотрудника",
            "подтверждённая связь карточка<->увольнение (идентификатор, не ФИО)",
            "источник кадровых приказов или 1С:ЗУП",
        ],
        "coverage": {"identity_resolution": PROBABLE},
    }
