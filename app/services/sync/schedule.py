"""Этап G3, раздел G3B-14: staggered-расписание incremental sync по волнам.

Источники группируются в tier по business_domain (та же классификация,
что и волны Этапов G2/G3 — app/services/source_inventory.py). tier-sync-*
(sources_for_tier/run_tier_sync) — только APPROVED_ACTIVE+enabled
(канонические текущие бизнес-источники, частое расписание, 5-60 минут).
Источник, для которого уже держится Redis-блокировка (текущий sync ещё
выполняется), в этом цикле молча пропускается — догонит на следующем.

Этап "Единый Hub 1.0", раздел 2: production scheduler для РАСШИРЕННОГО
множества источников (raw_sync_enabled=true, но НЕ входящих в
APPROVED_ACTIVE+enabled — архивные/дубли/пустые/pending_business_review,
56 из 107) — sources_for_raw_reconciliation/run_raw_reconciliation_sync,
отдельное низкочастотное расписание (раз в час, см. celery_app.py), не
подменяет и не расширяет tier-sync-* (та остаётся строго governance-
gated — раздел явно требует НЕ путать "что синхронизируется" с "что
входит в дефолтные метрики"). Раздел явно: "для пустых и архивных
источников — менее частая проверка, но автоматически обнаруживай
появление новых задач" — тот же incremental-механизм (watermark/
checkpoint), просто на менее частом расписании и на более широком
множестве источников.
"""

import dataclasses

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.logging import get_logger
from app.db.enums import SourceGovernanceStatus
from app.db.models.source import PyrusSource
from app.services.sync import incremental as incremental_service
from app.services.sync.forms import execute_run
from app.services.sync.lock import SourceLockedError

logger = get_logger(__name__)

# Раздел G3B-14: домены -> tier, интервалы см. celery_app.py beat_schedule.
TIER_DOMAINS: dict[str, frozenset[str]] = {
    "critical": frozenset(
        {"IT и сервис", "Аварийные задачи", "Пожарная безопасность"}
    ),
    "leadership": frozenset({"Руководство и поручения", "Секретариат"}),
    "wave3": frozenset({"Закупки и текущие затраты", "Основные средства", "Аренда и недвижимость"}),
    "wave4": frozenset({"Финансы и платежи", "Согласование счетов", "Бухгалтерия"}),
}
_ALL_TIERED_DOMAINS = frozenset().union(*TIER_DOMAINS.values())


@dataclasses.dataclass
class TierSyncPlan:
    tier: str
    source_ids: list[int]


def sources_for_tier(db: Session, tier: str) -> list[PyrusSource]:
    """low_activity — всё APPROVED_ACTIVE+enabled, не попавшее ни в один
    именованный tier (домен не классифицирован в TIER_DOMAINS, включая
    HRM/Договоры/Юридический и т.п., осознанно вне staggered-расписания на
    этом этапе — редкая активность, раздел G3B-14: "низкоактивные: 30-60 минут")."""
    query = select(PyrusSource).where(
        PyrusSource.governance_status == SourceGovernanceStatus.APPROVED_ACTIVE,
        PyrusSource.enabled.is_(True),
    )
    if tier == "low_activity":
        query = query.where(
            (PyrusSource.business_domain.is_(None))
            | (PyrusSource.business_domain.notin_(_ALL_TIERED_DOMAINS))
        )
    else:
        domains = TIER_DOMAINS.get(tier)
        if not domains:
            raise ValueError(f"Неизвестный tier расписания: {tier}")
        query = query.where(PyrusSource.business_domain.in_(domains))
    return list(db.execute(query.order_by(PyrusSource.id)).scalars().all())


def sources_for_raw_reconciliation(db: Session) -> list[PyrusSource]:
    """Раздел 2 Этапа "Единый Hub 1.0": все raw_sync_enabled=true источники,
    НЕ покрытые частым tier-sync-* расписанием (т.е. не
    APPROVED_ACTIVE+enabled) — архив/дубли/пустые/pending_business_review.
    excluded_no_access сюда намеренно не включён (raw_sync_enabled и так
    False там, но фильтр по флагу — не по governance_status — на случай
    будущих статусов)."""
    query = select(PyrusSource).where(
        PyrusSource.raw_sync_enabled.is_(True),
        ~(
            (PyrusSource.governance_status == SourceGovernanceStatus.APPROVED_ACTIVE)
            & PyrusSource.enabled.is_(True)
        ),
    )
    return list(db.execute(query.order_by(PyrusSource.id)).scalars().all())


async def run_raw_reconciliation_sync(
    db: Session, settings: Settings | None = None
) -> dict[str, int]:
    """Низкочастотный incremental sync/reconciliation для источников вне
    tier-sync-* (раздел 2). Та же логика, что run_tier_sync — источник с
    активной блокировкой пропускается, ошибка одного не останавливает
    батч — но на более широком, не governance-gated множестве."""
    synced = skipped = failed = 0
    for source in sources_for_raw_reconciliation(db):
        try:
            run = incremental_service.create_incremental_run(
                db, source.id, page_size=1000, include_archived=False, settings=settings
            )
            run = await execute_run(db, run.id, settings=settings, actor="celery-beat")
            incremental_service.update_watermark_if_complete(db, run)
            synced += 1
        except SourceLockedError:
            skipped += 1
            continue
        except Exception:
            failed += 1
            logger.exception("raw_reconciliation_source_failed", source_id=source.id)
            continue
    return {"synced": synced, "skipped": skipped, "failed": failed}


async def run_tier_sync(
    db: Session, tier: str, settings: Settings | None = None
) -> dict[str, int]:
    """Раздел G3B-14: выполняет incremental sync для всех источников tier.
    Источник, уже занятый другим sync, молча пропускается (freshness=delayed
    до следующего цикла); ошибка одного источника не останавливает
    остальные (тот же принцип, что и раздел 13 предыдущих этапов). settings
    пробрасывается в create_incremental_run/execute_run — без этого тесты
    неявно били бы в реальный Pyrus API вместо respx-мока (см.
    tests/integration/test_tier_sync_task.py)."""
    synced = skipped = failed = 0
    for source in sources_for_tier(db, tier):
        try:
            run = incremental_service.create_incremental_run(
                db, source.id, page_size=1000, include_archived=False, settings=settings
            )
            run = await execute_run(db, run.id, settings=settings, actor="celery-beat")
            incremental_service.update_watermark_if_complete(db, run)
            synced += 1
        except SourceLockedError:
            skipped += 1
            continue
        except Exception:
            failed += 1
            logger.exception("tier_sync_source_failed", tier=tier, source_id=source.id)
            continue
    return {"synced": synced, "skipped": skipped, "failed": failed}
