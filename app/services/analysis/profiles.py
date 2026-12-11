"""Создание/получение analysis profile. Prompt и schema хранятся в БД, не только в файле.

Этап "Единый Hub 1.0", раздел "AI-профили по доменам": единственный
профиль service_desk_v1 покрывал только IT/поддержку — формулировка
промпта ("служба поддержки", problem_statement/root_cause) плохо подходит
для HR/договоров/финансовых согласований/поручений руководства, которые
теперь тоже в scope AI-анализа (раздел "решение по категориям источников").
Схема TaskAnalysisResult (app/schemas/analysis.py) уже домен-нейтральна
(RequestType.APPROVAL, RiskFlag.PERSONAL_DATA/FINANCIAL_DATA/LEGAL_DATA) —
меняется только system_prompt (нарратив + акценты правил), не схема.

PyrusSource.analysis_profile_id существовал в модели, но не был
подключён ни в одном вызывающем коде (get_or_create_job принимает profile
параметром, CLI analyze всегда передавал service_desk) — реальный, ранее
не замеченный пробел. get_profile_for_source ниже — первое место, где
он используется."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.models.analysis import AnalysisProfile
from app.db.models.source import PyrusSource
from app.schemas.analysis import TaskAnalysisResult
from app.services.analysis.prompt_loader import load_prompt

SERVICE_DESK_PROFILE_CODE = "service_desk_v1"

# Раздел "AI-профили по доменам": сопоставление business_domain -> (code, name, prompt_name).
# Домены, не попавшие в эту карту, используют service_desk_v1 по умолчанию
# (безопасный, консервативный fallback, не блокирует анализ).
_DOMAIN_PROFILE_MAP: dict[str, tuple[str, str, str]] = {
    "Финансы и платежи": ("approval_workflow_v1", "Согласование платежей/затрат", "approval_workflow_v1"),
    "Закупки и текущие затраты": ("approval_workflow_v1", "Согласование платежей/затрат", "approval_workflow_v1"),
    "Основные средства": ("approval_workflow_v1", "Согласование платежей/затрат", "approval_workflow_v1"),
    "Аренда и недвижимость": ("approval_workflow_v1", "Согласование платежей/затрат", "approval_workflow_v1"),
    "Согласование счетов": ("approval_workflow_v1", "Согласование платежей/затрат", "approval_workflow_v1"),
    "Управление персоналом / Pyrus HRM": ("hr_case_v1", "Кадровые процессы", "hr_case_v1"),
    "Договоры": ("legal_contract_v1", "Договоры и юридические вопросы", "legal_contract_v1"),
    "Юридический отдел": ("legal_contract_v1", "Договоры и юридические вопросы", "legal_contract_v1"),
    "Безопасность": ("legal_contract_v1", "Договоры и юридические вопросы", "legal_contract_v1"),
    "Доверенности": ("legal_contract_v1", "Договоры и юридические вопросы", "legal_contract_v1"),
    "Руководство и поручения": ("leadership_directive_v1", "Поручения руководства", "leadership_directive_v1"),
    "Секретариат": ("leadership_directive_v1", "Поручения руководства", "leadership_directive_v1"),
}


def _get_or_create_profile(
    db: Session, *, code: str, name: str, prompt_name: str, settings: Settings
) -> AnalysisProfile:
    existing = db.execute(select(AnalysisProfile).where(AnalysisProfile.code == code)).scalar_one_or_none()
    if existing is not None:
        return existing
    profile = AnalysisProfile(
        code=code,
        name=name,
        version=1,
        system_prompt=load_prompt(prompt_name),
        schema_json=TaskAnalysisResult.model_json_schema(),
        bulk_model=settings.openai_bulk_model,
        escalation_model=settings.openai_escalation_model,
        confidence_threshold=settings.analysis_confidence_threshold,
        enabled=True,
    )
    db.add(profile)
    db.commit()
    db.refresh(profile)
    return profile


def get_or_create_service_desk_profile(
    db: Session, settings: Settings | None = None
) -> AnalysisProfile:
    settings = settings or get_settings()
    return _get_or_create_profile(
        db,
        code=SERVICE_DESK_PROFILE_CODE,
        name="Service Desk — базовый анализ обращений",
        prompt_name="service_desk_v1",
        settings=settings,
    )


def get_profile_for_source(
    db: Session, source: PyrusSource, settings: Settings | None = None
) -> AnalysisProfile:
    """Раздел "AI-профили по доменам": выбор профиля по business_domain
    источника. Неизвестный/пустой домен -> service_desk_v1 (безопасный
    дефолт, не блокирует анализ)."""
    settings = settings or get_settings()
    mapped = _DOMAIN_PROFILE_MAP.get(source.business_domain or "")
    if mapped is None:
        return get_or_create_service_desk_profile(db, settings=settings)
    code, name, prompt_name = mapped
    return _get_or_create_profile(db, code=code, name=name, prompt_name=prompt_name, settings=settings)
