"""Classify source activity from observed task changes.

Names such as "archive" or "do not use" are only warning signals. A source
is considered active from its recent task activity, while approval remains an
explicit operator decision.
"""

import dataclasses
import datetime
import re

from sqlalchemy import text
from sqlalchemy.orm import Session

# Названия, которые ЗАЯВЛЯЮТ неактуальность. Совпадение не является
# доказательством — оно лишь повод проверить активность.
DEPRECATION_NAME_RE = re.compile(r"НЕ\s*ИСПОЛЬЗОВАТЬ|\[?Архив\]?|устарел", re.IGNORECASE)

# Порог «живой» формы. Сознательно консервативный: одна-две задачи за
# квартал — это остаточное движение по старой форме (закрытие хвостов), а
# не рабочий процесс. Сотни задач — это действующий процесс.
ACTIVE_TASKS_90D_THRESHOLD = 25


@dataclasses.dataclass
class SourceActivity:
    source_id: int
    pyrus_source_id: str
    name: str
    governance_status: str
    default_metrics_included: bool
    task_count: int
    active_90d: int
    last_activity: datetime.datetime | None

    @property
    def name_claims_deprecated(self) -> bool:
        return bool(DEPRECATION_NAME_RE.search(self.name or ""))

    @property
    def is_active_by_evidence(self) -> bool:
        return self.active_90d >= ACTIVE_TASKS_90D_THRESHOLD

    @property
    def governance_excludes(self) -> bool:
        """EXCLUDED_*/DISCOVERED/PENDING_* закрывают источник для области
        инструментов по умолчанию, независимо от флага метрик."""
        return self.governance_status.startswith("EXCLUDED") or self.governance_status in (
            "DISCOVERED", "PENDING_REVIEW", "PENDING_BUSINESS_REVIEW",
        )

    @property
    def is_misclassified(self) -> bool:
        """Источник фактически живой, но закрыт хотя бы одним из двух
        независимых механизмов.

        Проверять только default_metrics_included недостаточно: источник
        может уже входить в метрики и при этом иметь governance_status
        EXCLUDED_*, из-за чего он всё равно не попадает в область
        инструментов. Ровно это и произошло с формой 700001 — флаг метрик
        был выставлен раньше, и по прежнему определению форма «исправилась»,
        оставаясь EXCLUDED_DEPRECATED."""
        return self.is_active_by_evidence and (
            not self.default_metrics_included or self.governance_excludes
        )


def collect_source_activity(db: Session) -> list[SourceActivity]:
    rows = db.execute(
        text(
            """
            SELECT s.id, s.pyrus_source_id, s.name, s.governance_status,
                   s.default_metrics_included,
                   count(tf.id) AS task_count,
                   count(*) FILTER (
                       WHERE tf.last_modified_date > now() - interval '90 days'
                   ) AS active_90d,
                   max(tf.last_modified_date) AS last_activity
            FROM pyrus_sources s
            LEFT JOIN task_facts tf ON tf.source_id = s.id
            GROUP BY s.id, s.pyrus_source_id, s.name, s.governance_status,
                     s.default_metrics_included
            ORDER BY active_90d DESC
            """
        )
    ).mappings().all()
    return [
        SourceActivity(
            source_id=r["id"],
            pyrus_source_id=r["pyrus_source_id"],
            name=r["name"] or "",
            governance_status=str(r["governance_status"]),
            default_metrics_included=bool(r["default_metrics_included"]),
            task_count=int(r["task_count"] or 0),
            active_90d=int(r["active_90d"] or 0),
            last_activity=r["last_activity"],
        )
        for r in rows
    ]


def find_misclassified_sources(db: Session) -> list[SourceActivity]:
    """Источники, исключённые из KPI вопреки фактической активности."""
    return [a for a in collect_source_activity(db) if a.is_misclassified]


def apply_activity_based_inclusion(
    db: Session, *, dry_run: bool = True, only_source_ids: set[int] | None = None
) -> list[SourceActivity]:
    """Включает в метрики источники, доказавшие активность.

    Не трогает обратное направление: понижать живой-но-тихий источник по
    одному лишь отсутствию задач за 90 дней нельзя — сезонные процессы
    (годовая отчётность, разовые кампании) молчат месяцами и остаются
    актуальными. Понижение остаётся решением владельца."""
    misclassified = find_misclassified_sources(db)
    if only_source_ids is not None:
        # Точечное применение: включение источника меняет KPI всей компании,
        # поэтому массовое авто-включение по одной лишь активности —
        # решение владельца, а не скрипта. Финансовые формы правим по явному
        # указанию (раздел 6), остальные только показываем.
        misclassified = [a for a in misclassified if a.source_id in only_source_ids]
    if not dry_run and misclassified:
        # Раздел 8: если форма доказанно действующая, её governance-статус
        # тоже должен это отражать — EXCLUDED_* закрывает её не только для
        # KPI, но и для области инструментов по умолчанию. Понижающие
        # статусы (EXCLUDED_*/DISCOVERED/PENDING_*) переводим в
        # APPROVED_ACTIVE; уже одобренные статусы не трогаем, чтобы не
        # затереть осознанное решение владельца (напр. APPROVED_LOW_ACTIVITY).
        db.execute(
            text(
                """
                UPDATE pyrus_sources
                   SET default_metrics_included = TRUE,
                       governance_status = CASE
                           WHEN governance_status LIKE 'EXCLUDED%'
                             OR governance_status IN ('DISCOVERED', 'PENDING_REVIEW',
                                                      'PENDING_BUSINESS_REVIEW')
                           THEN 'APPROVED_ACTIVE'
                           ELSE governance_status
                       END
                 WHERE id = ANY(:ids)
                """
            ),
            {"ids": [a.source_id for a in misclassified]},
        )
        db.commit()
    return misclassified
