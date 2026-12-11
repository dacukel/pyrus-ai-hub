"""GATE E.4D.1C.1, раздел 4: содержимое листа «Расхождения».

ПОЧЕМУ ЗАГЛУШКА БЫЛА НЕДОПУСТИМА. Прежняя выгрузка писала на этом листе
одну строку «NO_DISCREPANCIES / сверка не запрашивалась». Две совершенно
разные вещи — «сверку не просили» и «сверили, расхождений нет» —
выглядели одинаково, причём формулировка утверждала второе. Файл, который
называется сверкой, обязан различать «не проверяли» и «проверили и
чисто».

ЧТО СЮДА ПОПАДАЕТ БЕЗ ВНЕШНЕГО ЭТАЛОНА. Часть расхождений Hub доказывает
сам, не имея на руках чужой книги: перекрытые источники, запрошенные
поля, которых в Pyrus нет, спорные сопоставления контрагентов, совпадение
контрагента с плательщиком, составные имена из нескольких юрлиц. Это и
есть содержимое листа в обычной выгрузке.

КЛАССИФИКАЦИЯ НИЧЕГО НЕ РЕШАЕТ ЗА ЧЕЛОВЕКА. Расхождение, для которого нет
доказательства, получает класс UNRESOLVED или DOCUMENT_EVIDENCE_REQUIRED
и уходит на разбор, а не «исправляется» догадкой.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.canonical import export_profiles as profiles
from app.services.canonical.counterparty_matching import names_are_disjoint

# --- классы расхождений ----------------------------------------------------

PRESENTATION_ONLY = "PRESENTATION_ONLY"
XLSM_RAW_HUB_CANONICAL = "XLSM_RAW_HUB_CANONICAL"
XLSM_REFERENCE_STALE = "XLSM_REFERENCE_STALE"
XLSM_CONSTANT_NOT_DATA = "XLSM_CONSTANT_NOT_DATA"
HUB_MAPPING_ERROR = "HUB_MAPPING_ERROR"
RAW_FIELD_NOT_SYNCED = "RAW_FIELD_NOT_SYNCED"
RAW_VALUE_EMPTY = "RAW_VALUE_EMPTY"
FIELD_NOT_APPLICABLE = "FIELD_NOT_APPLICABLE"
FIELD_NOT_AVAILABLE_IN_PYRUS = "FIELD_NOT_AVAILABLE_IN_PYRUS_SCOPE"
PAYER_MAPPED_AS_COUNTERPARTY = "PAYER_MAPPED_AS_COUNTERPARTY"
MALFORMED_COMPOSITE = "MALFORMED_COMPOSITE"
AMBIGUOUS_MULTIPLE_ENTITIES = "AMBIGUOUS_MULTIPLE_ENTITIES"
DUPLICATE_INN_ENTITY = "DUPLICATE_INN_ENTITY"
SOURCE_COVERAGE_GAP = "SOURCE_COVERAGE_GAP"
DOCUMENT_EVIDENCE_REQUIRED = "DOCUMENT_EVIDENCE_REQUIRED"
UNRESOLVED = "UNRESOLVED"

#: Классы, которые НЕ являются ошибкой Hub: значение верное, отличается
#: только представление или сам эталон.
NOT_A_HUB_DEFECT = frozenset({
    PRESENTATION_ONLY, XLSM_RAW_HUB_CANONICAL, XLSM_REFERENCE_STALE,
    XLSM_CONSTANT_NOT_DATA, FIELD_NOT_APPLICABLE, FIELD_NOT_AVAILABLE_IN_PYRUS,
    RAW_VALUE_EMPTY,
})

RECONCILIATION_NOT_REQUESTED = "RECONCILIATION_NOT_REQUESTED"
RECONCILIATION_INTERNAL_ONLY = "RECONCILIATION_INTERNAL_ONLY"

DISCREPANCY_COLUMNS = (
    "task_id", "form_id", "source_id", "source_name", "pyrus_url", "field",
    "reference_value", "hub_raw_value", "hub_canonical_value",
    "classification", "reason", "confidence", "evidence_summary",
    "provenance", "review_status", "fixed_by_rule_version",
)

RULE_VERSION = "gate_e4d1c1_reconciliation_v1"


def _row(**kw: Any) -> dict[str, Any]:
    base = dict.fromkeys(DISCREPANCY_COLUMNS)
    base["fixed_by_rule_version"] = RULE_VERSION
    base["review_status"] = "open"
    base.update(kw)
    return base


def unavailable_field_rows(layout: str, row_count: int) -> list[dict[str, Any]]:
    """Запрошенные колонки, для которых в Pyrus нет источника данных."""
    out: list[dict[str, Any]] = []
    field_map = profiles.layout_field_map(layout)
    for column in profiles.layout_columns(layout):
        canonical = field_map.get(column, column)
        if canonical not in profiles.KNOWN_EMPTY_COLUMNS:
            continue
        out.append(_row(
            field=column,
            reference_value=None,
            hub_canonical_value=None,
            classification=FIELD_NOT_AVAILABLE_IN_PYRUS,
            reason=("колонка запрошена раскладкой, но в Pyrus нет поля-источника; "
                    "оставлена пустой, а не удалена молча"),
            confidence=1.0,
            evidence_summary=f"пусто во всех {row_count} строках выгрузки",
            provenance="export_profiles.KNOWN_EMPTY_COLUMNS",
            review_status="accepted_limitation",
        ))
    return out


def source_gap_rows(source_coverage: list[dict[str, Any]],
                    blocked_count: int) -> list[dict[str, Any]]:
    """Источники, перекрытые доступом, и источники без платежей."""
    out: list[dict[str, Any]] = []
    if blocked_count:
        out.append(_row(
            field="source_coverage",
            classification=SOURCE_COVERAGE_GAP,
            reason=("источников с включённой синхронизацией, но без доступа "
                    f"владельца: {blocked_count} — их строки в выгрузку не попали"),
            confidence=1.0,
            evidence_summary="pyrus_sources.owner_access_enabled = false",
            provenance="pyrus_sources",
        ))
    for s in source_coverage:
        if s.get("access_status") == "available":
            continue
        out.append(_row(
            source_id=s.get("source_id"), form_id=s.get("form_id"),
            source_name=s.get("source_name"), field="source_access",
            classification=SOURCE_COVERAGE_GAP,
            reason="источник участвует в области данных, но доступ закрыт",
            confidence=1.0,
            evidence_summary=f"платёжных фактов: {s.get('payment_fact_count')}",
            provenance="pyrus_sources.owner_access_enabled",
        ))
    return out


def counterparty_rows(db: Session, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Спорные сопоставления контрагентов среди задач этой выгрузки."""
    ids = sorted({int(cid) for r in rows if (cid := r.get("counterparty_id"))})
    if not ids:
        return []
    records = db.execute(
        text(
            """
            SELECT c.id, c.inn, c.kpp, c.raw_name, c.canonical_name, c.match_status,
                   count(a.id) FILTER (WHERE a.review_status = 'needs_review')
                       AS disputed_aliases,
                   min(a.source_name) FILTER (WHERE a.review_status = 'needs_review')
                       AS disputed_example
            FROM counterparties c
            LEFT JOIN counterparty_aliases a ON a.counterparty_id = c.id
            WHERE c.id = ANY(:ids)
            GROUP BY c.id
            """
        ),
        {"ids": ids},
    ).mappings().all()
    by_id = {r["id"]: r for r in records}

    #: Один и тот же контрагент встречается в сотнях строк — расхождение
    #: описывается по сущности, а не по каждому платежу, иначе лист
    #: превращается в шум.
    seen: set[tuple[int, str]] = set()
    out: list[dict[str, Any]] = []
    for r in rows:
        cid = r.get("counterparty_id")
        rec = by_id.get(cid) if cid else None
        if rec is None:
            continue
        canonical = rec["canonical_name"]

        # Переменные цикла связываются параметрами по умолчанию: замыкание
        # над r/rec/cid/canonical читалось бы как отложенное, хотя вызовы
        # происходят внутри той же итерации.
        def add(
            kind: str, reason: str, conf: float, evidence: str,
            *, r: dict[str, Any] = r, rec: Any = rec,
            cid: Any = cid, canonical: Any = canonical,
        ) -> None:
            key = (cid, kind)
            if key in seen:
                return
            seen.add(key)
            out.append(_row(
                task_id=r.get("task_id"), form_id=r.get("form_id"),
                source_id=r.get("source_id"), source_name=r.get("source_name"),
                pyrus_url=r.get("pyrus_url"), field="counterparty",
                reference_value=None,
                hub_raw_value=rec["raw_name"],
                hub_canonical_value=canonical,
                classification=kind, reason=reason, confidence=conf,
                evidence_summary=evidence,
                provenance=f"counterparties#{cid} inn={rec['inn']}",
            ))

        payer = r.get("payer_legal_entity_display_name") or r.get("payer_legal_entity_raw")
        if canonical and payer and not names_are_disjoint(canonical, payer) \
                and str(canonical).strip().lower() == str(payer).strip().lower():
            add(PAYER_MAPPED_AS_COUNTERPARTY,
                "контрагент платежа совпал с плательщиком — получатель потерян",
                0.9,
                f"плательщик: {payer}")
        if canonical and "," in str(canonical):
            add(MALFORMED_COMPOSITE,
                "каноническое имя содержит несколько юрлиц в одной строке",
                1.0,
                f"имя: {str(canonical)[:120]}")
        if rec["match_status"] == "conflict" or rec["disputed_aliases"]:
            add(AMBIGUOUS_MULTIPLE_ENTITIES,
                ("на один ИНН пришли имена без общих значимых слов; "
                 "запись не расщеплена автоматически и ждёт разбора"),
                0.8,
                "спорный алиас: %s" % (rec["disputed_example"] or "—"))
        elif rec["match_status"] == "ambiguous":
            add(AMBIGUOUS_MULTIPLE_ENTITIES,
                "имя встречено повторно без ИНН — сущность не подтверждена",
                0.5,
                "match_status=ambiguous")
    return out


def build_discrepancies(
    db: Session,
    *,
    rows: list[dict[str, Any]],
    layout: str,
    source_coverage: list[dict[str, Any]],
    blocked_count: int,
    reference_requested: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Строки листа «Расхождения» и сводка для ответа инструмента."""
    found: list[dict[str, Any]] = []
    found.extend(source_gap_rows(source_coverage, blocked_count))
    found.extend(unavailable_field_rows(layout, len(rows)))
    found.extend(counterparty_rows(db, rows))

    counts: dict[str, int] = {}
    for r in found:
        k = str(r["classification"])
        counts[k] = counts.get(k, 0) + 1

    status = RECONCILIATION_INTERNAL_ONLY if not reference_requested else "RECONCILIATION_DONE"
    if not found:
        found = [_row(
            field=None,
            classification=RECONCILIATION_NOT_REQUESTED if not reference_requested
            else "NO_DISCREPANCIES",
            reason=("внешний эталон для сверки не передавался; проверки, "
                    "которые Hub делает сам, расхождений не нашли")
            if not reference_requested else "сверка выполнена, расхождений нет",
            confidence=1.0,
            evidence_summary=f"проверено строк: {len(rows)}",
            provenance=RULE_VERSION,
            review_status="not_applicable",
        )]

    summary = {
        "reconciliation_requested": reference_requested,
        "reconciliation_reference": None,
        "reconciliation_status": status,
        "discrepancy_count_total": sum(counts.values()),
        "discrepancy_counts_by_class": counts,
        "hub_defect_count": sum(
            v for k, v in counts.items() if k not in NOT_A_HUB_DEFECT
        ),
    }
    return found, summary
