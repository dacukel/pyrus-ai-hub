"""GATE E.4D.1D, раздел 13: на что владельцу смотреть — по категориям.

ПОЧЕМУ НЕТ ЕДИНОГО РЕЙТИНГА. Просроченная задача, недоступный источник,
неразмеченное поле и юридический риск несопоставимы. Общая оценка,
складывающая их в один список «по важности», выглядит удобно и врёт: она
заставляет сравнивать вещи, у которых нет общей шкалы, и первым делом
топит редкое важное под частым мелким. Категории здесь не соревнуются.

ПОЧЕМУ LEGACY ОТДЕЛЬНО. «Не использовать!», архивные и выведенные из
эксплуатации формы дают длинный хвост просрочек, которые никого не
волнуют. Смешанные с текущими процессами, они превращают операционную
сводку в шум и прячут настоящую проблему.

ПОЧЕМУ ФИНАНСЫ ТОЛЬКО КАНОНИЧЕСКИЕ. Сумма из произвольного money-поля —
это не платёж: там же лежат НДС, стоимость договора, размер долга и ставка
сотрудника. Заголовок, построенный на такой сумме, измеряет неизвестно
что.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from app.services.owner_analytics import evidence

CONTRACT_VERSION = "gate_e4d1d_attention_v1"

OPERATIONAL_ATTENTION = "OPERATIONAL_ATTENTION"
FINANCIAL_ATTENTION = "FINANCIAL_ATTENTION"
HR_ATTENTION = "HR_ATTENTION"
LEGAL_ATTENTION = "LEGAL_ATTENTION"
DATA_QUALITY_ATTENTION = "DATA_QUALITY_ATTENTION"
SOURCE_ACCESS_ATTENTION = "SOURCE_ACCESS_ATTENTION"
LEGACY_CLEANUP = "LEGACY_CLEANUP"

CATEGORIES = (
    OPERATIONAL_ATTENTION, FINANCIAL_ATTENTION, HR_ATTENTION, LEGAL_ATTENTION,
    DATA_QUALITY_ATTENTION, SOURCE_ACCESS_ATTENTION, LEGACY_CLEANUP,
)

#: Признаки формы, выведенной из эксплуатации. По ним операционная сводка
#: отделяется от исторического хвоста.
_LEGACY_GOVERNANCE = (
    "EXCLUDED_ARCHIVE", "EXCLUDED_DEPRECATED", "EXCLUDED_DUPLICATE",
    "EXCLUDED_EMPTY", "EXCLUDED_TEST",
)
_LEGACY_NAME_MARKERS = ("НЕ ИСПОЛЬЗОВАТЬ", "не использовать", "Копия ", "старая", "v 1.0")


@dataclass
class AttentionItem:
    """Один повод посмотреть. Со своим основанием и своей неопределённостью."""

    category: str
    title: str
    claim_status: str
    risk_level: str
    metric: str | None = None
    metric_version: str | None = None
    unit: str | None = None
    period: str | None = None
    comparison_period: str | None = None
    comparison_basis: str | None = None
    current_value: Any = None
    baseline_value: Any = None
    difference: Any = None
    denominator: Any = None
    affected_task_count: int = 0
    affected_task_ids: list[int] = field(default_factory=list)
    affected_source_ids: list[int] = field(default_factory=list)
    affected_form_ids: list[str] = field(default_factory=list)
    responsible_or_approver: str | None = None
    evidence_summary: str = ""
    coverage: float | None = None
    confidence: str | None = None
    freshness: str | None = None
    pyrus_urls: list[str] = field(default_factory=list)
    recommended_action: str = ""
    limitations: str | None = None
    manifest_id: str | None = None
    attention_id: str = ""

    def __post_init__(self) -> None:
        if self.category not in CATEGORIES:
            raise ValueError(f"неизвестная категория внимания: {self.category}")
        if self.claim_status not in evidence.CLAIM_STATUSES:
            raise ValueError(f"неизвестный класс утверждения: {self.claim_status}")
        if not self.attention_id:
            self.attention_id = f"at_{abs(hash((self.category, self.title))) % 10**12:012d}"

    def as_dict(self) -> dict[str, Any]:
        return {**self.__dict__, "contract_version": CONTRACT_VERSION}


def _legacy_param() -> Any:
    """Список выведенных из эксплуатации статусов как разворачиваемый параметр."""
    return bindparam("legacy", value=list(_LEGACY_GOVERNANCE), expanding=True)


def _urls(task_ids: list[int]) -> list[str]:
    return [f"https://pyrus.com/t#id{t}" for t in task_ids[:10]]


def _operational(db: Session, now: datetime.datetime) -> list[AttentionItem]:
    """Только действующие процессы: legacy идёт отдельной категорией."""
    rows = db.execute(text(
        """
        SELECT count(*) AS n,
               array_agg(t.pyrus_task_id ORDER BY t.due_date) FILTER (
                   WHERE t.pyrus_task_id IS NOT NULL) AS ids
        FROM pyrus_tasks t
        JOIN pyrus_task_sources ts ON ts.task_id = t.id
        JOIN pyrus_sources s ON s.id = ts.source_id
        WHERE coalesce(t.is_archived, false) = false
          AND t.close_date IS NULL
          AND t.due_date IS NOT NULL AND t.due_date < now()
          AND s.governance_status NOT IN :legacy
          AND s.name NOT ILIKE '%НЕ ИСПОЛЬЗОВАТЬ%'
        """
    ).bindparams(_legacy_param())).mappings().first()
    overdue = int(rows["n"] or 0) if rows else 0
    ids = list((rows["ids"] or [])[:10]) if rows else []

    stalled = db.execute(text(
        """
        SELECT count(*) FROM pyrus_tasks t
        JOIN pyrus_task_sources ts ON ts.task_id = t.id
        JOIN pyrus_sources s ON s.id = ts.source_id
        WHERE coalesce(t.is_archived, false) = false
          AND t.close_date IS NULL
          AND t.last_modified_date < now() - interval '30 days'
          AND s.governance_status NOT IN :legacy
        """
    ).bindparams(_legacy_param())).scalar_one()

    total_open = db.execute(text(
        """
        SELECT count(*) FROM pyrus_tasks t
        JOIN pyrus_task_sources ts ON ts.task_id = t.id
        JOIN pyrus_sources s ON s.id = ts.source_id
        WHERE coalesce(t.is_archived, false) = false AND t.close_date IS NULL
          AND s.governance_status NOT IN :legacy
        """
    ).bindparams(_legacy_param())).scalar_one()

    items: list[AttentionItem] = []
    if overdue:
        items.append(AttentionItem(
            category=OPERATIONAL_ATTENTION,
            title="Просроченные задачи в действующих процессах",
            claim_status=evidence.CONFIRMED_FACT, risk_level="MEDIUM",
            metric="overdue_open_tasks", metric_version=CONTRACT_VERSION,
            unit="задач", current_value=overdue, denominator=total_open,
            affected_task_count=overdue, affected_task_ids=ids,
            pyrus_urls=_urls(ids),
            evidence_summary=(
                f"{overdue} незакрытых задач с прошедшим сроком из {total_open} "
                "открытых; выведенные из эксплуатации формы исключены"),
            recommended_action="разобрать по ответственным и срокам",
            comparison_basis="доля от всех открытых задач действующих процессов",
        ))
    if stalled:
        items.append(AttentionItem(
            category=OPERATIONAL_ATTENTION,
            title="Задачи без движения больше 30 дней",
            claim_status=evidence.CONFIRMED_FACT, risk_level="LOW",
            metric="tasks_without_movement_30d", metric_version=CONTRACT_VERSION,
            unit="задач", current_value=stalled, denominator=total_open,
            affected_task_count=int(stalled),
            evidence_summary=f"{stalled} открытых задач не менялись месяц",
            recommended_action="закрыть или назначить владельца",
        ))
    return items


def _financial(db: Session, now: datetime.datetime) -> list[AttentionItem]:
    """Только canonical_payment_v2: произвольные money-поля не платежи."""
    row = db.execute(text(
        """
        SELECT count(*) AS n,
               count(*) FILTER (WHERE payment_purpose IS NULL) AS no_purpose,
               count(*) FILTER (WHERE counterparty_id IS NULL) AS no_counterparty
        FROM payment_facts WHERE validation_status = 'valid'
        """
    )).mappings().first()
    items: list[AttentionItem] = []
    if row and row["no_purpose"]:
        items.append(AttentionItem(
            category=FINANCIAL_ATTENTION,
            title="Платежи без назначения",
            claim_status=evidence.CONFIRMED_FACT, risk_level="MEDIUM",
            metric="payments_without_purpose", metric_version="canonical_payment_v2",
            unit="платежей", current_value=int(row["no_purpose"]),
            denominator=int(row["n"]),
            affected_task_count=int(row["no_purpose"]),
            evidence_summary=(
                f"{row['no_purpose']} из {row['n']} канонических платежей без "
                "назначения: проверить нечего, кроме суммы"),
            recommended_action="разметить поле назначения в этих формах",
            limitations="считается только по canonical_payment_v2",
        ))
    if row and row["no_counterparty"]:
        items.append(AttentionItem(
            category=FINANCIAL_ATTENTION,
            title="Платежи без контрагента",
            claim_status=evidence.CONFIRMED_FACT, risk_level="MEDIUM",
            metric="payments_without_counterparty",
            metric_version="canonical_payment_v2", unit="платежей",
            current_value=int(row["no_counterparty"]), denominator=int(row["n"]),
            affected_task_count=int(row["no_counterparty"]),
            evidence_summary=f"{row['no_counterparty']} платежей не сопоставлены "
                             "ни с одним контрагентом",
            recommended_action="проверить разметку поля контрагента",
        ))
    return items


def _hr(db: Session, now: datetime.datetime) -> list[AttentionItem]:
    """Задачи и люди разведены: число задач людьми не называется."""
    from app.services.canonical import hr_master

    items: list[AttentionItem] = []
    try:
        hc = hr_master.headcount_truth(db)
    except Exception:
        return items

    items.append(AttentionItem(
        category=HR_ATTENTION,
        title="Фактическая численность из Pyrus не выводится",
        claim_status=evidence.NOT_DERIVABLE_FROM_PYRUS, risk_level="HIGH",
        metric="confirmed_active_headcount", metric_version="hr_metrics_v1",
        unit="человек", current_value=None,
        evidence_summary=(
            f"карточек {hc['employee_card_task_count']}, различимых людей "
            f"{hc['confirmed_unique_employee_count']}, дублей "
            f"{hc['duplicate_employee_card_count']}; поля состояния занятости нет"),
        recommended_action=("завести в кадровой форме поле состояния занятости "
                            "либо использовать 1С/ЗУП как источник"),
        limitations="число задач количеством работающих людей не является",
    ))
    if hc["duplicate_employee_card_count"]:
        items.append(AttentionItem(
            category=HR_ATTENTION,
            title="Повторные карточки сотрудников",
            claim_status=evidence.CONFIRMED_FACT, risk_level="MEDIUM",
            metric="duplicate_employee_card_count", metric_version="hr_metrics_v1",
            unit="карточек", current_value=hc["duplicate_employee_card_count"],
            denominator=hc["employee_card_task_count"],
            evidence_summary="одна личность заведена несколькими карточками",
            recommended_action="объединить карточки или проставить СНИЛС",
        ))
    if hc["unmatched_termination_count"]:
        items.append(AttentionItem(
            category=HR_ATTENTION,
            title="Увольнения без карточки сотрудника",
            claim_status=evidence.CONFIRMED_FACT, risk_level="MEDIUM",
            metric="unmatched_termination_count", metric_version="hr_metrics_v1",
            unit="задач", current_value=hc["unmatched_termination_count"],
            denominator=hc["termination_task_count"],
            evidence_summary="задача увольнения не сопоставлена ни с одной карточкой",
            recommended_action="сверить кадровый учёт",
        ))
    return items


def _legal(db: Session, now: datetime.datetime) -> list[AttentionItem]:
    """Юридический вывод без документа не делается."""
    row = db.execute(text(
        """
        SELECT count(DISTINCT d.task_id) AS tasks,
               count(*) AS docs
        FROM documents d
        WHERE d.extraction_status IN ('NOT_STARTED', 'FAILED')
        """
    )).mappings().first()
    items: list[AttentionItem] = []
    if row and row["docs"]:
        items.append(AttentionItem(
            category=LEGAL_ATTENTION,
            title="Документы не обработаны — юридические выводы невозможны",
            claim_status=evidence.INSUFFICIENT_EVIDENCE, risk_level="MEDIUM",
            metric="documents_unprocessed", metric_version=CONTRACT_VERSION,
            unit="документов", current_value=int(row["docs"]),
            affected_task_count=int(row["tasks"] or 0),
            evidence_summary=(
                f"{row['docs']} документов не извлечены; по ним нельзя "
                "утверждать ничего о содержании"),
            recommended_action="дождаться обработки очереди документов",
            limitations="DOCUMENT_NOT_PROCESSED_YET",
        ))
    return items


def _data_quality(db: Session, now: datetime.datetime) -> list[AttentionItem]:
    items: list[AttentionItem] = []
    drift = db.execute(text(
        "SELECT drift_class, count(*) n FROM schema_drift_events "
        "WHERE review_status='open' GROUP BY 1"
    )).mappings().all()
    open_total = sum(int(r["n"]) for r in drift)
    if open_total:
        items.append(AttentionItem(
            category=DATA_QUALITY_ATTENTION,
            title="Неразобранные изменения шаблонов форм",
            claim_status=evidence.CONFIRMED_FACT, risk_level="LOW",
            metric="open_schema_drift_events", metric_version=CONTRACT_VERSION,
            unit="событий", current_value=open_total,
            evidence_summary=", ".join(f"{r['drift_class']}={r['n']}" for r in drift),
            recommended_action="разобрать события дрейфа и подтвердить маппинги",
        ))
    conflicts = db.execute(text(
        "SELECT count(*) FROM counterparties WHERE match_status='conflict'"
    )).scalar_one()
    if conflicts:
        items.append(AttentionItem(
            category=DATA_QUALITY_ATTENTION,
            title="Контрагенты со спорным сопоставлением по ИНН",
            claim_status=evidence.CONFLICTING_EVIDENCE, risk_level="MEDIUM",
            metric="counterparty_conflicts", metric_version=CONTRACT_VERSION,
            unit="записей", current_value=int(conflicts),
            evidence_summary="на один ИНН пришли имена без общих значимых слов",
            recommended_action="разобрать записи вручную; автоматически не сливаются",
        ))
    return items


def _source_access(db: Session, now: datetime.datetime) -> list[AttentionItem]:
    from app.services.canonical import source_access as sa

    report = sa.access_report(db)
    items: list[AttentionItem] = []
    by_reco = report.get("by_owner_recommendation") or {}
    for reco, count in by_reco.items():
        forms = [s["form_id"] for s in report["sources"]
                 if s["owner_recommendation"] == reco]
        items.append(AttentionItem(
            category=SOURCE_ACCESS_ATTENTION,
            title=f"Формы без доступа: {reco}",
            claim_status=evidence.PARTIAL_SOURCE_ACCESS, risk_level="HIGH",
            metric="access_lost_forms", metric_version=CONTRACT_VERSION,
            unit="форм", current_value=count,
            denominator=report.get("form_source_total"),
            affected_form_ids=[str(f) for f in forms[:20]],
            evidence_summary=(
                f"{count} форм не видны учётной записи Hub; исторические "
                "данные сохранены и помечены STALE_SOURCE_DATA"),
            recommended_action=(
                "вернуть доступ" if reco == "RESTORE_ACCESS_RECOMMENDED"
                else "подтвердить вывод из эксплуатации"
                if reco == "RETIRE_RECOMMENDED" else "разобрать с бизнесом"),
            limitations="пока есть недоступные источники, полнота — PARTIAL_SOURCE_ACCESS",
        ))
    return items


def _legacy(db: Session, now: datetime.datetime) -> list[AttentionItem]:
    """Исторический хвост — отдельно от операционной сводки."""
    row = db.execute(text(
        """
        SELECT count(*) AS n, count(DISTINCT s.id) AS sources
        FROM pyrus_tasks t
        JOIN pyrus_task_sources ts ON ts.task_id = t.id
        JOIN pyrus_sources s ON s.id = ts.source_id
        WHERE coalesce(t.is_archived, false) = false
          AND t.close_date IS NULL
          AND (s.governance_status IN :legacy OR s.name ILIKE '%НЕ ИСПОЛЬЗОВАТЬ%')
        """
    ).bindparams(_legacy_param())).mappings().first()
    if not row or not row["n"]:
        return []
    return [AttentionItem(
        category=LEGACY_CLEANUP,
        title="Открытые задачи в выведенных из эксплуатации формах",
        claim_status=evidence.CONFIRMED_FACT, risk_level="LOW",
        metric="legacy_open_tasks", metric_version=CONTRACT_VERSION,
        unit="задач", current_value=int(row["n"]),
        affected_task_count=int(row["n"]),
        evidence_summary=(
            f"{row['n']} открытых задач в {row['sources']} формах, помеченных "
            "архивными, дублирующими или «НЕ ИСПОЛЬЗОВАТЬ»"),
        recommended_action="закрыть хвост или подтвердить, что форма ещё нужна",
        limitations=("в операционную сводку не входит: это исторический хвост, "
                     "а не текущая проблема"),
    )]


_BUILDERS = {
    OPERATIONAL_ATTENTION: _operational,
    FINANCIAL_ATTENTION: _financial,
    HR_ATTENTION: _hr,
    LEGAL_ATTENTION: _legal,
    DATA_QUALITY_ATTENTION: _data_quality,
    SOURCE_ACCESS_ATTENTION: _source_access,
    LEGACY_CLEANUP: _legacy,
}


def build_attention(
    db: Session, *, categories: list[str] | None = None
) -> dict[str, Any]:
    """Собирает поводы посмотреть, не смешивая категории."""
    now = datetime.datetime.now(datetime.UTC)
    wanted = [c for c in (categories or CATEGORIES) if c in CATEGORIES]
    by_category: dict[str, list[dict[str, Any]]] = {}
    total = 0
    for category in wanted:
        items = _BUILDERS[category](db, now)
        by_category[category] = [i.as_dict() for i in items]
        total += len(items)
    return {
        "contract_version": CONTRACT_VERSION,
        "as_of": now.isoformat(),
        "categories": list(wanted),
        "item_count": total,
        "counts_by_category": {k: len(v) for k, v in by_category.items()},
        "items_by_category": by_category,
        "ranking_note": (
            "Единого рейтинга нет намеренно: просрочка, недоступный источник и "
            "юридический риск несопоставимы, и общая оценка топила бы редкое "
            "важное под частым мелким."
        ),
        "legacy_separated": True,
    }
