"""Приблизительная оценка стоимости запроса и контроль дневного бюджета.

Цены — конфигурация (Settings), не зашиты в бизнес-логику. Всегда estimate,
не биллинг.
"""

import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.clients.openai_client import AnalysisUsage
from app.core.config import Settings
from app.db.models.analysis import AnalysisResult


def estimate_cost_usd(usage: AnalysisUsage, settings: Settings, *, escalation: bool) -> float | None:
    if escalation:
        input_price = settings.openai_escalation_input_price_per_1m_usd
        output_price = settings.openai_escalation_output_price_per_1m_usd
    else:
        input_price = settings.openai_bulk_input_price_per_1m_usd
        output_price = settings.openai_bulk_output_price_per_1m_usd

    if input_price <= 0 and output_price <= 0:
        return None

    cost = (usage.input_tokens / 1_000_000) * input_price + (
        usage.output_tokens / 1_000_000
    ) * output_price
    return round(cost, 6)


def today_spend_usd(db: Session) -> float:
    today_start = datetime.datetime.now(tz=datetime.UTC).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    total = db.execute(
        select(func.coalesce(func.sum(AnalysisResult.estimated_cost_usd), 0.0)).where(
            AnalysisResult.created_at >= today_start
        )
    ).scalar_one()
    return float(total or 0.0)


def is_daily_budget_exceeded(db: Session, settings: Settings) -> bool:
    if settings.openai_daily_budget_usd <= 0:
        return False
    return today_spend_usd(db) >= settings.openai_daily_budget_usd
