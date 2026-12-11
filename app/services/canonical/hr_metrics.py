"""GATE E.4D.1C.3A.1: одно имя — одно определение для кадровых счётчиков.

ЧТО БЫЛО СЛОМАНО. Поле unique_employee_entity_count означало РАЗНОЕ в двух
инструментах: в контракте численности — 476 (сущности, у которых есть
карточка сотрудника), в реестре — 862 (все строки реестра). Оба числа
верны по-своему, и именно поэтому противоречие опасно: владелец, читающий
два ответа подряд, получает два «количества сотрудников», и ни одно из них
не является численностью.

ПОЧЕМУ ЭТО НЕ ЛЕЧИТСЯ ВЫБОРОМ ЧИСЛА. Сущности разной природы: 476 — люди,
опознанные по person_id или СНИЛС; 386 — наблюдения, склеенные только по
ФИО, где однофамильцы и повторный приём неразличимы; 1364 — исходные
задачи. Назвать любое из них «сотрудниками» значит выдать за факт то, что
фактом не является.

РЕШЕНИЕ. Каждая величина получает собственное имя, определение, основание
дедупликации и класс доказательности. unique_employee_entity_count
сохранено ровно с ОДНИМ смыслом — подтверждённые дедуплицированные люди,
то есть то же число, что и в графе подтверждённых личностей.
"""

from __future__ import annotations

import datetime
from typing import Any

CONTRACT_VERSION = "gate_e4d1c3a1_hr_metrics_v1"

# --- классы доказательности ------------------------------------------------

CONFIRMED = "CONFIRMED"
PROBABLE = "PROBABLE"
UNRESOLVED = "UNRESOLVED"
NOT_DERIVABLE = "NOT_DERIVABLE_FROM_PYRUS"
USER_ESTIMATE = "USER_DEFINED_ARITHMETIC_ESTIMATE"

# --- семантика строки реестра ----------------------------------------------

ROW_CONFIRMED = "CONFIRMED_EMPLOYEE_ENTITY"
ROW_PROBABLE = "PROBABLE_IDENTITY_OBSERVATION"
ROW_UNRESOLVED = "UNRESOLVED_OBSERVATION"

ROW_SEMANTICS_VALUES = (ROW_CONFIRMED, ROW_PROBABLE, ROW_UNRESOLVED)

#: Числа, которые НИКОГДА не являются численностью. Список существует не
#: ради красоты: каждое из них уже звучало в отчёте рядом со словом
#: «сотрудников».
FORBIDDEN_AS_HEADCOUNT = (
    "employee_register_row_count",
    "employee_observation_count",
    "employee_card_task_count",
    "user_defined_arithmetic_estimate",
)


def row_semantics(confidence: str) -> str:
    """Чем является строка реестра — человеком или наблюдением."""
    if confidence == CONFIRMED:
        return ROW_CONFIRMED
    if confidence == PROBABLE:
        return ROW_PROBABLE
    return ROW_UNRESOLVED


#: Определение каждой величины. Владелец должен читать не только число, но
#: и то, что оно считает, — иначе 862 и 476 неразличимы на слух.
METRIC_DEFINITIONS: dict[str, dict[str, Any]] = {
    "employee_register_row_count": {
        "definition": (
            "Строк в реестре. Строка — это либо подтверждённый человек, "
            "либо наблюдение, опознанное только по ФИО. Числом сотрудников "
            "НЕ является."
        ),
        "unit": "строк",
        "deduplication_basis": "смешанное: person_id/СНИЛС для подтверждённых, ФИО для вероятных",
        "confidence_class": "MIXED",
    },
    "employee_observation_count": {
        "definition": (
            "Исходных задач, из которых собран реестр: карточки сотрудников, "
            "заявки на оформление и увольнения. Один человек порождает "
            "несколько наблюдений."
        ),
        "unit": "задач",
        "deduplication_basis": "нет — это исходные записи",
        "confidence_class": "RAW",
    },
    "confirmed_unique_employee_count": {
        "definition": (
            "Люди, опознанные по надёжному идентификатору — Pyrus person_id "
            "или СНИЛС. Единственная величина, которую можно называть "
            "количеством различимых людей."
        ),
        "unit": "человек",
        "deduplication_basis": "pyrus_person_id или СНИЛС",
        "confidence_class": CONFIRMED,
    },
    "probable_identity_observation_count": {
        "definition": (
            "Наблюдения, для которых надёжного идентификатора нет и личность "
            "опознана только по ФИО. Однофамильцы и повторный приём здесь "
            "неразличимы, поэтому это НЕ количество людей."
        ),
        "unit": "наблюдений",
        "deduplication_basis": "ФИО (ненадёжно)",
        "confidence_class": PROBABLE,
    },
    "probable_identity_cluster_count": {
        "definition": (
            "Случаи, когда сопоставление по ФИО реально склеило больше "
            "одного наблюдения. Именно здесь возможна ошибка слияния "
            "однофамильцев; остальные вероятные строки — одиночные "
            "наблюдения, ничего не склеившие."
        ),
        "unit": "кластеров",
        "deduplication_basis": "ФИО (ненадёжно)",
        "confidence_class": PROBABLE,
    },
    "duplicate_employee_card_count": {
        "definition": (
            "Насколько карточек сотрудников больше, чем опознанных по ним "
            "людей: одна и та же личность заведена повторно."
        ),
        "unit": "карточек",
        "deduplication_basis": "person_id или СНИЛС внутри формы карточки",
        "confidence_class": CONFIRMED,
    },
    "unresolved_identity_count": {
        "definition": (
            "Наблюдения, в которых не нашлось ни идентификатора, ни ФИО — "
            "личность не устанавливается вовсе."
        ),
        "unit": "наблюдений",
        "deduplication_basis": "нет",
        "confidence_class": UNRESOLVED,
    },
    "unique_employee_entity_count": {
        "definition": (
            "СИНОНИМ confirmed_unique_employee_count и только он. Раньше это "
            "имя означало 476 в контракте численности и 862 в реестре — два "
            "разных числа под одним словом; теперь значение одно."
        ),
        "unit": "человек",
        "deduplication_basis": "pyrus_person_id или СНИЛС",
        "confidence_class": CONFIRMED,
    },
    "confirmed_active_headcount": {
        "definition": (
            "Сколько человек работает СЕГОДНЯ. Из Pyrus не выводится: поля "
            "состояния занятости в кадровых формах нет, наличие карточки не "
            "доказывает занятость, а отсутствие задачи увольнения не "
            "доказывает обратного."
        ),
        "unit": "человек",
        "deduplication_basis": "неприменимо",
        "confidence_class": NOT_DERIVABLE,
    },
    "probable_active_upper_bound": {
        "definition": (
            "Верхняя граница: людей с карточкой, у которых не найдено "
            "задачи увольнения. Работающих не больше этого числа, но "
            "сколько именно — неизвестно."
        ),
        "unit": "человек",
        "deduplication_basis": "pyrus_person_id или СНИЛС",
        "confidence_class": PROBABLE,
    },
    "user_defined_arithmetic_estimate": {
        "definition": (
            "Арифметика владельца «карточки минус увольнения», "
            "воспроизведённая как есть. Не является численностью: опирается "
            "на одну форму увольнения из двух и считает каждую карточку "
            "отдельным действующим человеком."
        ),
        "unit": "условных единиц",
        "deduplication_basis": "нет",
        "confidence_class": USER_ESTIMATE,
    },
}


def describe_metrics(
    values: dict[str, Any], *, coverage: dict[str, Any] | None = None,
    as_of: str | None = None,
) -> list[dict[str, Any]]:
    """Раздел 3: каждый счётчик выдаётся вместе со своим определением."""
    stamp = as_of or datetime.datetime.now(datetime.UTC).isoformat()
    out: list[dict[str, Any]] = []
    for name, spec in METRIC_DEFINITIONS.items():
        if name not in values:
            continue
        out.append({
            "metric_name": name,
            "value": values[name],
            "definition": spec["definition"],
            "unit": spec["unit"],
            "deduplication_basis": spec["deduplication_basis"],
            "confidence_class": spec["confidence_class"],
            "coverage": (coverage or {}).get(name),
            "limitations": (
                "Не является численностью работающих."
                if name in FORBIDDEN_AS_HEADCOUNT else None
            ),
            "as_of": stamp,
        })
    return out
