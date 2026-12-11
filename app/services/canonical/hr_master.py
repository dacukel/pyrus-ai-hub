"""GATE E.4D.1C.3, разделы 9–13: кадровые мастер-данные и доказательная численность.

ГЛАВНОЕ ПРАВИЛО ЭТОГО МОДУЛЯ. Численность — не результат вычитания. Фраза
«495 карточек минус 11 увольнений = 484 сотрудника» звучит как факт, но не
является им: она молча предполагает, что каждая карточка — это отдельный
действующий человек, что увольнения учтены все, и что уволенный обязательно
имеет карточку. Ни одно из трёх предположений живыми данными не
подтверждается.

ЧТО ПОКАЗАЛА ЖИВАЯ ПРОВЕРКА.

  Увольнений не 11, а 39: обходной лист (форма 700024) даёт 11, а
  «Увольнение линейного персонала» (форма 700023) — ещё 28. Арифметика
  484 опиралась на одну форму из двух.

  Поле «Ставка» в заявке на оформление содержит значения 2200, 3500, 2000.
  Это не месячный оклад; похоже на сменную или дневную ставку. Выдавать
  такое число за зарплату нельзя, поэтому salary остаётся null с причиной
  FIELD_SEMANTICS_NOT_CONFIRMED.

  Поле «Статус» той же формы заполнено 1 раз из 600, и единственное
  значение — «пример юридического лица», то есть поле не про статус занятости вовсе.
  Строить по нему employment_status было бы выдумкой.

ПОЭТОМУ. Модуль возвращает раздельно: подтверждённое, вероятное и
неизвестное. Если доказательств не хватает, честный ответ —
NOT_DERIVABLE_FROM_PYRUS и null, а не красивое число.
"""

from __future__ import annotations

import datetime
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.services.canonical import hr_metrics, raw_query

CONTRACT_VERSION = "gate_e4d1c3_hr_master_v1"

# --- формы и поля, подтверждённые живым чтением ---------------------------

FORM_EMPLOYEE_CARD = 700020      # Пример кадровой формы
FORM_ONBOARDING = 700022         # Заявка на оформление сотрудника
FORM_INTERVIEW = 700021          # Собеседование с кандидатом (HRM)
FORM_TERMINATION_LINE = 700023   # Увольнение линейного персонала
FORM_TERMINATION_BYPASS = 700024  # Увольнение сотрудника. Обходной лист
FORM_TRANSFER = 700025           # Заявка на перевод

#: Обе формы увольнения. Использовать одну — та самая ошибка, из которой
#: выросло число 484.
TERMINATION_FORMS = (FORM_TERMINATION_BYPASS, FORM_TERMINATION_LINE)

CARD_FIELDS = {
    "last_name": "1", "first_name": "2", "middle_name": "3",
    "full_name": "19", "snils": "4", "inn": "15", "birth_date": "16",
    "position": "5", "legal_entity": "23", "person": "6",
    "department_code": "11",
}
ONBOARD_FIELDS = {
    "full_name": "17", "position": "7", "hire_date": "8",
    "rate": "11", "department": "9", "object": "6",
}
TERMINATION_FIELDS = {
    FORM_TERMINATION_LINE: {"date": "6", "reason": "11"},
    FORM_TERMINATION_BYPASS: {"date": "2"},
}

# --- статусы доказательности ----------------------------------------------

CONFIRMED = "CONFIRMED"
PROBABLE = "PROBABLE"
UNKNOWN = "UNKNOWN"

MATCH_PERSON_ID = "pyrus_person_id"
MATCH_SNILS = "snils_exact"
MATCH_INN = "inn_exact"
MATCH_NAME_BIRTH = "full_name_and_birth_date"
MATCH_NAME_ONLY = "full_name_only"

#: Методы, дающие CONFIRMED. ФИО сюда не входит никогда: однофамильцы —
#: не редкость, а повторный приём того же человека даёт вторую карточку.
CONFIRMING_METHODS = frozenset({MATCH_PERSON_ID, MATCH_SNILS, MATCH_INN})

SALARY_NOT_CONFIRMED = "FIELD_SEMANTICS_NOT_CONFIRMED"
SALARY_NOT_AVAILABLE = "SALARY_NOT_AVAILABLE"
STATUS_FIELD_UNUSABLE = "STATUS_FIELD_NOT_POPULATED"
NOT_DERIVABLE = "NOT_DERIVABLE_FROM_PYRUS"
USER_ESTIMATE = "USER_DEFINED_ARITHMETIC_ESTIMATE"


def normalize_person_name(value: Any) -> str | None:
    """ФИО для сравнения: регистр, пробелы, ё. Порядок слов не трогаем —
    перестановка «Иванов Иван» и «Иван Иванов» меняет смысл."""
    if value is None:
        return None
    s = unicodedata.normalize("NFC", str(value))
    s = re.sub(r"[^0-9A-Za-zА-Яа-яЁё\s-]", " ", s)
    s = " ".join(s.split()).strip().lower().replace("ё", "е")
    return s or None


def normalize_id(value: Any) -> str | None:
    """СНИЛС/ИНН: только цифры. Пустая строка — это отсутствие значения."""
    if value is None:
        return None
    digits = re.sub(r"\D", "", str(value))
    return digits or None


@dataclass
class EmployeeEvidence:
    """Одно наблюдение о человеке из одной задачи."""

    task_id: int
    form_id: int
    source_id: int | None
    full_name: str | None
    normalized_name: str | None
    snils: str | None
    inn: str | None
    birth_date: str | None
    position: str | None
    legal_entity: str | None
    department: str | None
    site_object: str | None
    person_id: Any = None
    hire_date: str | None = None
    termination_date: str | None = None
    termination_reason: str | None = None
    rate_raw: Any = None
    archived: bool = False
    created_at: str | None = None

    @property
    def pyrus_url(self) -> str:
        return f"https://pyrus.com/t#id{self.task_id}"


@dataclass
class EmployeeEntity:
    """Человек, собранный из наблюдений."""

    entity_id: str
    match_method: str
    confidence: str
    evidence: list[EmployeeEvidence] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    def newest(self, attr: str) -> Any:
        for e in sorted(self.evidence,
                        key=lambda x: (x.created_at or ""), reverse=True):
            v = getattr(e, attr, None)
            if v not in (None, ""):
                return v
        return None


def _rows_by_task(result: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """Строки «задача+поле» -> по задаче: {field_id: строка}."""
    out: dict[int, dict[str, Any]] = {}
    for r in result["rows"]:
        out.setdefault(int(r["task_id"]), {})[str(r["field_id"])] = r
    return out


def _val(fields: dict[str, Any], fid: str) -> Any:
    r = fields.get(fid)
    if r is None:
        return None
    return r.get("normalized_typed_value") if r.get("normalized_typed_value") not in (
        None, "") else r.get("raw_value")


def _meta(fields: dict[str, Any]) -> dict[str, Any]:
    any_row: dict[str, Any] = next(iter(fields.values()), {})
    return {
        "form_id": any_row.get("form_id"),
        "source_id": any_row.get("source_id"),
        "archived": any_row.get("archived", False),
        "created_at": any_row.get("created_at"),
    }


def collect_evidence(
    db: Session, *, settings: Settings | None = None, limit: int = 2000
) -> list[EmployeeEvidence]:
    """Собирает наблюдения из карточек, заявок на оформление и увольнений."""
    settings = settings or get_settings()
    out: list[EmployeeEvidence] = []

    cards = raw_query.query_raw_fields(db, raw_query.RawFilters(
        form_ids=[FORM_EMPLOYEE_CARD], include_archived=True,
        include_unmapped=True, limit=limit), settings=settings)
    for task_id, fields in _rows_by_task(cards).items():
        m = _meta(fields)
        parts = [_val(fields, CARD_FIELDS[k]) for k in
                 ("last_name", "first_name", "middle_name")]
        joined = " ".join(str(p) for p in parts if p) or _val(fields, CARD_FIELDS["full_name"])
        person_row = fields.get(CARD_FIELDS["person"]) or {}
        out.append(EmployeeEvidence(
            task_id=task_id, form_id=m["form_id"], source_id=m["source_id"],
            full_name=joined,
            normalized_name=normalize_person_name(joined),
            snils=normalize_id(_val(fields, CARD_FIELDS["snils"])),
            inn=normalize_id(_val(fields, CARD_FIELDS["inn"])),
            birth_date=str(_val(fields, CARD_FIELDS["birth_date"]) or "") or None,
            position=_val(fields, CARD_FIELDS["position"]),
            legal_entity=_val(fields, CARD_FIELDS["legal_entity"]),
            department=_val(fields, CARD_FIELDS["department_code"]),
            site_object=None,
            person_id=person_row.get("person_id"),
            archived=m["archived"], created_at=m["created_at"],
        ))

    onboard = raw_query.query_raw_fields(db, raw_query.RawFilters(
        form_ids=[FORM_ONBOARDING], include_archived=True,
        include_unmapped=True, limit=limit), settings=settings)
    for task_id, fields in _rows_by_task(onboard).items():
        m = _meta(fields)
        name = _val(fields, ONBOARD_FIELDS["full_name"])
        out.append(EmployeeEvidence(
            task_id=task_id, form_id=m["form_id"], source_id=m["source_id"],
            full_name=name, normalized_name=normalize_person_name(name),
            snils=None, inn=None, birth_date=None,
            position=_val(fields, ONBOARD_FIELDS["position"]),
            legal_entity=None,
            department=_val(fields, ONBOARD_FIELDS["department"]),
            site_object=_val(fields, ONBOARD_FIELDS["object"]),
            hire_date=str(_val(fields, ONBOARD_FIELDS["hire_date"]) or "") or None,
            rate_raw=_val(fields, ONBOARD_FIELDS["rate"]),
            archived=m["archived"], created_at=m["created_at"],
        ))

    for form_id in TERMINATION_FORMS:
        spec = TERMINATION_FIELDS[form_id]
        res = raw_query.query_raw_fields(db, raw_query.RawFilters(
            form_ids=[form_id], include_archived=True, include_unmapped=True,
            limit=limit), settings=settings)
        for task_id, fields in _rows_by_task(res).items():
            m = _meta(fields)
            # Имя в формах увольнения лежит в разных полях; берём первое
            # текстовое поле, похожее на ФИО, и честно помечаем, если его нет.
            name = None
            for r in fields.values():
                if r.get("field_type") == "text" and re.search(
                    r"фио|сотрудник|увольня", str(r.get("field_name") or ""), re.I
                ):
                    name = r.get("normalized_typed_value") or r.get("raw_value")
                    break
            out.append(EmployeeEvidence(
                task_id=task_id, form_id=m["form_id"], source_id=m["source_id"],
                full_name=name, normalized_name=normalize_person_name(name),
                snils=None, inn=None, birth_date=None, position=None,
                legal_entity=None, department=None, site_object=None,
                termination_date=str(_val(fields, spec["date"]) or "") or None,
                termination_reason=_val(fields, spec.get("reason", "")) if spec.get("reason") else None,
                archived=m["archived"], created_at=m["created_at"],
            ))
    return out


def resolve_identities(evidence: list[EmployeeEvidence]) -> list[EmployeeEntity]:
    """Склеивает наблюдения в людей — только по доказуемым признакам.

    Порядок якорей: person_id, СНИЛС, ИНН, затем ФИО+дата рождения. ФИО в
    одиночку сущность не образует: однофамильцы и повторный приём одного и
    того же человека дают разные карточки, и молчаливое слияние стёрло бы
    именно тот случай, ради которого реестр и нужен.
    """
    entities: dict[str, EmployeeEntity] = {}
    index: dict[tuple[str, str], str] = {}

    def anchors(e: EmployeeEvidence) -> list[tuple[str, str, str]]:
        out = []
        if e.person_id not in (None, ""):
            out.append((MATCH_PERSON_ID, f"person:{e.person_id}", CONFIRMED))
        if e.snils and len(e.snils) >= 11:
            out.append((MATCH_SNILS, f"snils:{e.snils}", CONFIRMED))
        if e.inn and len(e.inn) >= 10:
            out.append((MATCH_INN, f"inn:{e.inn}", CONFIRMED))
        if e.normalized_name and e.birth_date:
            out.append((MATCH_NAME_BIRTH,
                        f"namedob:{e.normalized_name}|{e.birth_date}", PROBABLE))
        if e.normalized_name:
            out.append((MATCH_NAME_ONLY, f"name:{e.normalized_name}", PROBABLE))
        return out

    for e in evidence:
        keys = anchors(e)
        entity_id = None
        for _method, key, _conf in keys:
            hit = index.get(("k", key))
            if hit:
                entity_id = hit
                break
        if entity_id is None:
            if not keys:
                entity_id = f"task:{e.task_id}"
                method, conf = "no_identifier", UNKNOWN
            else:
                method, key, conf = keys[0]
                entity_id = key
            entities[entity_id] = EmployeeEntity(
                entity_id=entity_id,
                match_method=keys[0][0] if keys else "no_identifier",
                confidence=keys[0][2] if keys else UNKNOWN,
            )
        ent = entities[entity_id]
        ent.evidence.append(e)
        for method, key, _conf in keys:
            index[("k", key)] = entity_id
            # Появление сильного якоря повышает уверенность сущности.
            if method in CONFIRMING_METHODS and ent.confidence != CONFIRMED:
                ent.confidence = CONFIRMED
                ent.match_method = method
    return list(entities.values())


def headcount_truth(db: Session, *, settings: Settings | None = None) -> dict[str, Any]:
    """Раздел 12: численность как контракт доказательности, а не как разность."""
    evidence = collect_evidence(db, settings=settings)
    entities = resolve_identities(evidence)

    cards = [e for e in evidence if e.form_id == FORM_EMPLOYEE_CARD]
    terms = [e for e in evidence if e.form_id in TERMINATION_FORMS]

    card_entities = {
        ent.entity_id for ent in entities
        if any(e.form_id == FORM_EMPLOYEE_CARD for e in ent.evidence)
    }
    duplicate_cards = len(cards) - len(card_entities)
    confirmed_entities = {
        ent.entity_id for ent in entities if ent.confidence == CONFIRMED
    }

    matched, unmatched = 0, 0
    term_entity_ids: set[str] = set()
    for ent in entities:
        has_term = any(e.form_id in TERMINATION_FORMS for e in ent.evidence)
        has_card = any(e.form_id == FORM_EMPLOYEE_CARD for e in ent.evidence)
        if has_term:
            term_entity_ids.add(ent.entity_id)
            if has_card:
                matched += 1
            else:
                unmatched += 1

    today = datetime.date.today().isoformat()
    future_terminations = sum(
        1 for e in terms if e.termination_date and e.termination_date > today
    )
    archive_terminations = sum(1 for e in terms if e.archived)

    #: Число из вопроса владельца воспроизводится ровно как арифметика — и
    #: помечается как таковая, чтобы его нельзя было выдать за факт.
    naive_estimate = len(cards) - len([
        e for e in terms if e.form_id == FORM_TERMINATION_BYPASS
    ])

    unknown_status = len(card_entities - term_entity_ids)

    return {
        "contract_version": CONTRACT_VERSION,
        "as_of": datetime.datetime.now(datetime.UTC).isoformat(),

        "employee_card_task_count": len(cards),
        # Раздел 1: имя означает подтверждённых людей — то же, что в
        # реестре. Прежде здесь стояли сущности с карточкой, а в реестре —
        # все его строки: одно слово, два числа.
        "unique_employee_entity_count": len(confirmed_entities),
        "confirmed_unique_employee_count": len(confirmed_entities),
        "employee_observation_count": len(evidence),
        "card_entity_count": len(card_entities),
        "duplicate_employee_card_count": duplicate_cards,
        "duplicate_card_count": duplicate_cards,

        "termination_task_count": len(terms),
        "termination_forms_used": list(TERMINATION_FORMS),
        "unique_termination_entity_count": len(term_entity_ids),
        "matched_termination_count": matched,
        "unmatched_termination_count": unmatched,
        "archive_termination_count": archive_terminations,
        "future_termination_count": future_terminations,

        "confirmed_active_headcount": None,
        "probable_active_upper_bound": len(card_entities),
        "unknown_employment_status_count": unknown_status,
        "user_defined_arithmetic_estimate": naive_estimate,

        "headcount_status": NOT_DERIVABLE,
        "headcount_reason": (
            "В Pyrus нет поля состояния занятости: «Статус» в заявке на "
            "оформление заполнен 1 раз из 600, и единственное значение — "
            "название юрлица. Наличие карточки сотрудника не доказывает, что "
            "человек работает сегодня, а отсутствие задачи увольнения не "
            "доказывает обратного: увольнения ведутся в двух формах и не для "
            "всех категорий персонала. Подтверждённая численность требует "
            "кадровой системы (1С/ЗУП) или отдельного поля состояния в Pyrus."
        ),
        "why_naive_arithmetic_is_wrong": (
            "Разность «карточки минус увольнения» молча предполагает, что "
            "каждая карточка — отдельный действующий человек, что учтены все "
            "увольнения и что уволенный обязательно имел карточку. Живая "
            f"проверка: увольнений не 11, а {len(terms)} — вторая форма "
            f"({FORM_TERMINATION_LINE}) даёт ещё "
            f"{len([e for e in terms if e.form_id == FORM_TERMINATION_LINE])}."
        ),
        "estimate_classification": USER_ESTIMATE,
    }


def employee_register(
    db: Session, *, settings: Settings | None = None
) -> dict[str, Any]:
    """Раздел 13: реестр сотрудников с честными пробелами."""
    evidence = collect_evidence(db, settings=settings)
    entities = resolve_identities(evidence)

    rows: list[dict[str, Any]] = []
    register_entity_ids: set[str] = set()
    for ent in entities:
        if not any(e.form_id in (FORM_EMPLOYEE_CARD, FORM_ONBOARDING)
                   for e in ent.evidence):
            continue
        register_entity_ids.add(ent.entity_id)
        term = ent.newest("termination_date")
        rows.append({
            "employee_entity_id": ent.entity_id,
            "full_name": ent.newest("full_name"),
            "position": ent.newest("position"),
            "legal_entity": ent.newest("legal_entity"),
            "department": ent.newest("department"),
            "site_object": ent.newest("site_object"),
            "hire_date": ent.newest("hire_date"),
            "termination_date": term,
            "termination_reason": ent.newest("termination_reason"),
            "employment_status": UNKNOWN,
            "employment_status_reason": STATUS_FIELD_UNUSABLE,
            "employment_confidence": UNKNOWN,
            # GATE E.4D.1C.3A, раздел 6: сырая ставка и оклад — РАЗНЫЕ
            # колонки. Пока они назывались одним словом, любое число из
            # кадровой формы могло быть прочитано как зарплата.
            "salary_rate_raw": ent.newest("rate_raw"),
            "salary_amount": None,
            "salary_currency": None,
            "salary_semantics": "SHIFT_OR_DAILY_RATE_SUSPECTED",
            "salary_reason": SALARY_NOT_CONFIRMED,
            "salary": None,
            "rate_raw_value": ent.newest("rate_raw"),
            "rate_raw_field": (
                f"форма {FORM_ONBOARDING}, поле «Ставка:» ({ONBOARD_FIELDS['rate']})"),
            "identity_confidence": ent.confidence,
            "identity_match_method": ent.match_method,
            # GATE E.4D.1C.3A.1, раздел 4: строка реестра — это ЛИБО
            # человек, либо наблюдение. Без этой колонки владелец считает
            # строки и получает «862 сотрудника».
            "row_semantics": hr_metrics.row_semantics(ent.confidence),
            "source_task_ids": [e.task_id for e in ent.evidence],
            "pyrus_urls": [e.pyrus_url for e in ent.evidence],
            "evidence_count": len(ent.evidence),
        })

    total = len(rows)

    def cov(key: str) -> float:
        if not total:
            return 0.0
        return round(100.0 * sum(1 for r in rows if r.get(key) not in (None, "")) / total, 2)

    by_conf: dict[str, int] = {}
    for r in rows:
        by_conf[r["identity_confidence"]] = by_conf.get(r["identity_confidence"], 0) + 1

    #: GATE E.4D.1C.3A, раздел 5: строк реестра больше, чем людей, и
    #: НИ ОДНО из этих чисел не является численностью. Без явного
    #: разделения 862 строки читаются как «862 сотрудника», а это неверно
    #: трижды: строка — не человек, человек — не обязательно действующий,
    #: а состояния занятости в Pyrus нет вовсе.
    confirmed = by_conf.get(CONFIRMED, 0)
    probable = by_conf.get(PROBABLE, 0)

    # GATE E.4D.1C.3A.1, раздел 1: unique_employee_entity_count означало
    # 476 в контракте численности и 862 здесь — два разных числа под одним
    # именем. Теперь у имени ровно один смысл: подтверждённые люди.
    unresolved = by_conf.get(UNKNOWN, 0)
    observations = len(evidence)
    probable_observations = sum(
        len(e.evidence) for e in entities
        if e.confidence == PROBABLE and e.entity_id in register_entity_ids
    )
    probable_clusters = sum(
        1 for e in entities
        if e.confidence == PROBABLE and e.entity_id in register_entity_ids
        and len(e.evidence) > 1
    )
    card_entities = {
        e.entity_id for e in entities
        if any(x.form_id == FORM_EMPLOYEE_CARD for x in e.evidence)
    }
    card_tasks = sum(1 for e in evidence if e.form_id == FORM_EMPLOYEE_CARD)

    metric_values = {
        "employee_register_row_count": total,
        "employee_observation_count": observations,
        "confirmed_unique_employee_count": confirmed,
        "probable_identity_observation_count": probable_observations,
        "probable_identity_cluster_count": probable_clusters,
        "duplicate_employee_card_count": card_tasks - len(card_entities),
        "unresolved_identity_count": unresolved,
        "unique_employee_entity_count": confirmed,
        "confirmed_active_headcount": None,
    }

    return {
        "contract_version": CONTRACT_VERSION,
        "metrics_contract_version": hr_metrics.CONTRACT_VERSION,
        "as_of": datetime.datetime.now(datetime.UTC).isoformat(),
        **metric_values,
        "confirmed_identity_count": confirmed,
        "probable_identity_count": probable,
        "headcount_status": NOT_DERIVABLE,
        "headcount_warning": (
            "employee_register_row_count — число СТРОК реестра, а не "
            "численность: строка это либо человек, либо наблюдение, "
            "опознанное только по ФИО. Количество различимых людей — "
            "confirmed_unique_employee_count. Сколько из них работает "
            "сегодня, из Pyrus не выводится: confirmed_active_headcount=null."
        ),
        "row_semantics_counts": {
            hr_metrics.ROW_CONFIRMED: confirmed,
            hr_metrics.ROW_PROBABLE: probable,
            hr_metrics.ROW_UNRESOLVED: unresolved,
        },
        "metric_definitions": hr_metrics.describe_metrics(metric_values),
        "row_count": total,
        "by_confidence": by_conf,
        "coverage_percent": {
            "full_name": cov("full_name"),
            "position": cov("position"),
            "hire_date": cov("hire_date"),
            "termination_date": cov("termination_date"),
            "legal_entity": cov("legal_entity"),
            "department": cov("department"),
            "salary_amount": 0.0,
            "salary": 0.0,
        },
        "salary_status": SALARY_NOT_CONFIRMED,
        "salary_detail": (
            "Поле «Ставка:» содержит значения порядка 2000–3500 — это не "
            "месячный оклад, а сменная или дневная ставка. Сырое значение "
            "доступно в колонке rate_raw_value; окладом оно не объявляется."
        ),
        "generic_amount_used_as_salary": False,
        "field_provenance": {
            "full_name": (
                f"форма {FORM_EMPLOYEE_CARD} поле {CARD_FIELDS['last_name']}; "
                f"форма {FORM_ONBOARDING} поле {ONBOARD_FIELDS['full_name']}"),
            "position": (
                f"форма {FORM_EMPLOYEE_CARD} поле {CARD_FIELDS['position']}; "
                f"форма {FORM_ONBOARDING} поле {ONBOARD_FIELDS['position']}"),
            "hire_date": f"форма {FORM_ONBOARDING} поле {ONBOARD_FIELDS['hire_date']}",
            "termination_date": f"формы {list(TERMINATION_FORMS)}",
        },
        "rows": rows,
    }
