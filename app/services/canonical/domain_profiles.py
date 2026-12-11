"""Этап G6.1, раздел 17: domain AI profiles — ТОЛЬКО определения
(field allowlist, document allowlist, sensitivity, redaction, schema,
taxonomy, evidence, quality gate, cost limit, version, status). НЕ
запускает никакой live-анализ (finance/legal/HR/restricted/
highly_restricted) — это explicit-запрещено разделом 17. status='defined'
означает "структура готова для будущего запуска", НЕ "уже используется".
Ни один профиль не создаёт новых OpenAI-затрат сам по себе — эти данные
читаются, но не исполняются автоматически."""

from dataclasses import dataclass


@dataclass(frozen=True)
class DomainAIProfile:
    domain: str
    version: int
    status: str  # "defined" — раздел 17: реально ничего не запущено
    field_allowlist: tuple[str, ...]
    document_allowlist: tuple[str, ...]
    sensitivity: str  # internal/confidential/restricted/highly_restricted
    redaction: str  # "required" | "not_required"
    schema_name: str  # ожидаемая выходная JSON-схема (не JSON Schema тела здесь — раздел 17 просит имя/версию, не полное определение)
    taxonomy: tuple[str, ...]
    evidence: str  # "required_per_field" | "optional"
    quality_gate: str  # минимальный порог качества для допуска к анализу
    cost_limit_usd_per_run: float


DOMAIN_AI_PROFILES: dict[str, DomainAIProfile] = {
    p.domain: p
    for p in (
        DomainAIProfile(
            domain="management_instructions_v1",
            version=1,
            status="defined",
            field_allowlist=("subject", "responsible_raw", "due_date", "status"),
            document_allowlist=(),
            sensitivity="internal",
            redaction="not_required",
            schema_name="management_instruction_summary_v1",
            taxonomy=("instruction", "deadline", "responsible_party"),
            evidence="required_per_field",
            quality_gate="min_completeness_0_6",
            cost_limit_usd_per_run=0.0,
        ),
        DomainAIProfile(
            domain="it_support_v2",
            version=2,
            status="defined",
            field_allowlist=("subject", "description", "priority", "status"),
            document_allowlist=(),
            sensitivity="internal",
            redaction="not_required",
            schema_name="it_ticket_summary_v2",
            taxonomy=("incident", "request", "outage"),
            evidence="required_per_field",
            quality_gate="min_completeness_0_6",
            cost_limit_usd_per_run=0.0,
        ),
        DomainAIProfile(
            domain="technical_emergency_v1",
            version=1,
            status="defined",
            field_allowlist=("subject", "description", "site_or_object", "severity"),
            document_allowlist=(),
            sensitivity="restricted",
            redaction="required",
            schema_name="technical_emergency_summary_v1",
            taxonomy=("emergency", "outage", "safety"),
            evidence="required_per_field",
            quality_gate="min_completeness_0_8",
            cost_limit_usd_per_run=0.0,
        ),
        DomainAIProfile(
            domain="current_expenses_v1",
            version=1,
            status="defined",
            field_allowlist=("amount_raw", "currency", "budget_item", "cost_center"),
            document_allowlist=("financial_table_mapping:verified",),
            sensitivity="confidential",
            redaction="required",
            schema_name="current_expenses_summary_v1",
            taxonomy=("expense", "budget_line"),
            evidence="required_per_field",
            quality_gate="min_completeness_0_9",
            cost_limit_usd_per_run=0.0,
        ),
        DomainAIProfile(
            domain="finance_payments_v1",
            version=1,
            status="defined",
            field_allowlist=("amount_raw", "currency", "payment_date", "payment_due_date", "counterparty"),
            document_allowlist=("financial_table_mapping:verified",),
            sensitivity="confidential",
            redaction="required",
            schema_name="finance_payments_summary_v1",
            taxonomy=("payment", "invoice", "outstanding"),
            evidence="required_per_field",
            quality_gate="min_completeness_0_9",
            cost_limit_usd_per_run=0.0,
        ),
        DomainAIProfile(
            domain="counterparty_review_v1",
            version=1,
            status="defined",
            field_allowlist=("counterparty_raw_name", "inn", "kpp", "match_status"),
            document_allowlist=(),
            sensitivity="confidential",
            redaction="required",
            schema_name="counterparty_review_summary_v1",
            taxonomy=("counterparty", "legal_entity", "conflict"),
            evidence="required_per_field",
            quality_gate="min_completeness_0_8",
            cost_limit_usd_per_run=0.0,
        ),
        DomainAIProfile(
            domain="contracts_legal_v1",
            version=1,
            status="defined",
            field_allowlist=("document_number", "document_date", "counterparty", "legal_entity"),
            document_allowlist=("document_access_policy:explicit",),
            sensitivity="restricted",
            redaction="required",
            schema_name="contracts_legal_summary_v1",
            taxonomy=("contract", "amendment", "termination"),
            evidence="required_per_field",
            quality_gate="min_completeness_0_9",
            cost_limit_usd_per_run=0.0,
        ),
        DomainAIProfile(
            domain="hr_process_v1",
            version=1,
            status="defined",
            field_allowlist=("subject", "employee_raw", "process_type", "status"),
            document_allowlist=("document_access_policy:explicit",),
            sensitivity="highly_restricted",
            redaction="required",
            schema_name="hr_process_summary_v1",
            taxonomy=("hiring", "termination", "leave", "disciplinary"),
            evidence="required_per_field",
            quality_gate="min_completeness_0_9",
            cost_limit_usd_per_run=0.0,
        ),
        DomainAIProfile(
            domain="document_summary_v1",
            version=1,
            status="defined",
            field_allowlist=(),
            document_allowlist=("document_access_policy:explicit", "document_chat_visible:true"),
            sensitivity="internal",
            redaction="not_required",
            schema_name="document_summary_v1",
            taxonomy=("summary",),
            evidence="required_per_field",
            quality_gate="min_completeness_0_5",
            cost_limit_usd_per_run=0.0,
        ),
    )
}


def list_domain_ai_profiles() -> list[DomainAIProfile]:
    return list(DOMAIN_AI_PROFILES.values())


def mock_validate_profile(profile: DomainAIProfile, sample_row: dict) -> dict:
    """Раздел 17: 'разрешён максимум synthetic/mock validation' — проверяет
    ТОЛЬКО структуру (все поля allowlist присутствуют в примере), НЕ
    вызывает OpenAI, НЕ создаёт новых затрат."""
    missing = [f for f in profile.field_allowlist if f not in sample_row]
    return {
        "domain": profile.domain,
        "version": profile.version,
        "sample_fields_present": len(profile.field_allowlist) - len(missing),
        "sample_fields_total": len(profile.field_allowlist),
        "missing_fields": missing,
        "mock_only": True,
        "openai_called": False,
    }
