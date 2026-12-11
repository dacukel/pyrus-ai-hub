"""GATE E.4D: доказательный контракт вывода.

Каждый тест закреплён за конкретным ложным выводом, который система уже
делала или могла сделать. Ключевой — раздел 16.2: задачи 7000000001 и
7000000001 объявлялись дублем по трём совпавшим полям, тогда как это
арендная плата по одному договору за РАЗНЫЕ кварталы.
"""

from __future__ import annotations

import datetime

from sqlalchemy.orm import Session

from app.services.canonical import payment_duplicates as dup
from app.services.canonical.analysis_scope import (
    CLAIM_ESTABLISHED,
    CLAIM_INSUFFICIENT,
    CLAIM_PRELIMINARY,
    FULL_SET,
    PARTIAL_SAMPLE,
    RISK_HIGH,
    RISK_MEDIUM,
    AnalysisScope,
    EvidenceUsage,
    QueryEvidenceManifest,
)
from app.services.canonical.task_evidence import (
    TaskEvidenceBundle,
    build_task_evidence_bundle,
)

# Задачи живого инцидента.
TASK_Q2 = 7000000001
TASK_Q3 = 7000000001


# --------------------------------------------------------------------------
# Раздел 2: evidence bundle
# --------------------------------------------------------------------------


def test_bundle_contains_fields_missing_from_payment_facts(db_session: Session) -> None:
    """Bundle обязан видеть то, чего нет в витрине.

    Именно это и было корнем ложного дубля: «Период», «Требование» и
    договор существуют в Pyrus, но в payment_facts не попадают.
    """
    bundle = build_task_evidence_bundle(db_session, TASK_Q2)
    assert bundle is not None, "задача инцидента отсутствует в Hub"

    period = bundle.field_by_name("период")
    assert period == "2 квартал 2026", f"период не извлечён: {period!r}"

    payment = bundle.canonical.get("payment") or {}
    assert payment.get("payment_purpose") in (None, ""), (
        "тест исходит из того, что назначение платежа в витрину не попадает; "
        "если это изменилось — пересмотреть обоснование дубль-классификатора"
    )


def test_bundle_reports_what_is_missing(db_session: Session) -> None:
    """Bundle сообщает о нехватке доказательств, а не умалчивает."""
    bundle = build_task_evidence_bundle(db_session, TASK_Q3)
    assert bundle is not None
    completeness = bundle.evidence_completeness
    assert "comments_available" in completeness
    assert "attachments_unprocessed" in completeness
    assert isinstance(completeness["missing_evidence"], list)


def test_bundle_content_hash_is_stable(db_session: Session) -> None:
    a = build_task_evidence_bundle(db_session, TASK_Q2)
    b = build_task_evidence_bundle(db_session, TASK_Q2)
    assert a is not None and b is not None
    assert a.content_hash() == b.content_hash()


# --------------------------------------------------------------------------
# Раздел 16.1-16.4: платёжные дубли
# --------------------------------------------------------------------------


def test_incident_tasks_are_not_duplicates(db_session: Session) -> None:
    """ГЛАВНЫЙ тест гейта (раздел 16.2).

    7000000001 и 7000000001: одна сумма 110 036,14, одна дата платежа
    21.08.2026, один плательщик — и разные кварталы (2-й и 3-й) при
    разных номерах платёжных поручений (104 и 103). Это повторяющийся
    платёж по договору TEST-CONTRACT-001, а не дубль.
    """
    result = dup.compare_task_pair(db_session, TASK_Q2, TASK_Q3)
    assert not isinstance(result, dict), f"задачи не найдены: {result}"
    data = result.as_dict()

    assert data["is_duplicate"] is False, f"признано дублем: {data['reason']}"
    assert data["decision"] in dup.NOT_DUPLICATE_DECISIONS, data["decision"]

    distinguishing = data["distinguishing_fields"]
    assert "period" in distinguishing, "период не назван различающим полем"
    assert "payment_order_number" in distinguishing, "номер ПП не назван"
    assert {"2 квартал 2026", "3 квартал 2026"} == {
        distinguishing["period"]["left"], distinguishing["period"]["right"]
    }
    assert {"104", "103"} == {
        str(distinguishing["payment_order_number"]["left"]),
        str(distinguishing["payment_order_number"]["right"]),
    }
    # Решение должно НАЗЫВАТЬ причину, а не просто отрицать дубль.
    assert "квартал" in data["reason"].lower()


def test_same_amount_date_payer_is_not_enough(db_session: Session) -> None:
    """Раздел 16.1: три совпавших поля дублем не являются."""
    result = dup.compare_task_pair(db_session, TASK_Q2, TASK_Q3)
    data = result.as_dict()
    matched = set(data["matching_fields"])
    assert {"amount", "payment_date", "payer"} <= matched, (
        "предпосылка теста нарушена: эти поля обязаны совпадать"
    )
    assert data["decision"] != dup.CONFIRMED_DUPLICATE


def _bundle(task_id: int, **fields) -> TaskEvidenceBundle:
    """Синтетический bundle для проверки правил без похода в Pyrus."""
    payment = {
        "amount_total": fields.pop("amount", "1000.00"),
        "currency": fields.pop("currency", "RUB"),
        "payment_date": fields.pop("payment_date", datetime.date(2026, 8, 21)),
        "payment_order_number": fields.pop("order", None),
        "payer_legal_entity_name": fields.pop("payer", "ооо ромашка"),
        "counterparty_name": fields.pop("counterparty", "депгосимущества"),
        "counterparty_inn": fields.pop("inn", "7000000001"),
        "payment_purpose": None, "site_object": None, "contract_number": None,
        "due_date": None, "planned_payment_date": None,
    }
    raw = []
    for name, value in fields.items():
        raw.append({"field_id": 1, "name": name, "type": "text", "value": value})
    bundle = TaskEvidenceBundle(task_id=task_id)
    bundle.identity = {"form_id": 700005, "pyrus_url": f"https://pyrus.com/t#id{task_id}"}
    bundle.canonical = {"payment": payment, "task_fact": None}
    bundle.raw_fields = raw
    return bundle


def test_different_contract_is_not_duplicate() -> None:
    """Раздел 16.3: одна сумма, разные договоры — не подтверждённый дубль."""
    left = _bundle(1, **{"Период": "2 квартал 2026", "Договор": "А-1"})
    right = _bundle(2, **{"Период": "2 квартал 2026", "Договор": "Б-2"})
    result = dup.compare_payments(left, right)
    assert result.decision == dup.DIFFERENT_CONTRACT
    assert result.decision in dup.NOT_DUPLICATE_DECISIONS


def test_recurring_quarterly_payment_is_recognised() -> None:
    """Раздел 16.4: один договор, разные периоды — повторяющийся платёж."""
    left = _bundle(1, **{"Период": "1 квартал 2026", "Договор": "TEST-CONTRACT-001"})
    right = _bundle(2, **{"Период": "2 квартал 2026", "Договор": "TEST-CONTRACT-001"})
    result = dup.compare_payments(left, right)
    assert result.decision == dup.RECURRING_PAYMENT


def test_true_duplicate_is_still_detected() -> None:
    """Осторожность не должна означать слепоту: настоящий дубль ловится."""
    left = _bundle(1, order="104", **{"Период": "2 квартал 2026", "Договор": "М-1"})
    right = _bundle(2, order="104", **{"Период": "2 квартал 2026", "Договор": "М-1"})
    result = dup.compare_payments(left, right)
    assert result.decision == dup.CONFIRMED_DUPLICATE
    assert result.confidence == "high"


def test_no_distinguishing_evidence_yields_insufficient() -> None:
    """Раздел 16.12: без периода, договора и номера ПП вывод не делается."""
    left = _bundle(1)
    right = _bundle(2)
    result = dup.compare_payments(left, right)
    assert result.decision == dup.INSUFFICIENT_EVIDENCE
    assert "не устанавливается" in result.reason or "неизвестны" in result.reason


def test_unprocessed_document_blocks_conclusion() -> None:
    """Раздел 5: необработанный документ — не «документа нет»."""
    left = _bundle(1, **{"Период": "2 квартал 2026", "Договор": "М-1"})
    right = _bundle(2, **{"Период": "2 квартал 2026", "Договор": "М-1"})
    right.attachments = [{
        "pyrus_file_id": 1, "document_id": 5, "extraction_status": "NOT_STARTED",
    }]
    result = dup.compare_payments(left, right)
    assert result.decision == dup.INSUFFICIENT_EVIDENCE
    assert result.unprocessed_documents == 1


def test_different_amounts_are_never_duplicates() -> None:
    left = _bundle(1, amount="100.00")
    right = _bundle(2, amount="200.00")
    assert dup.compare_payments(left, right).decision == dup.NOT_DUPLICATE


# --------------------------------------------------------------------------
# Раздел 12: полнота выборки
# --------------------------------------------------------------------------


def test_partial_sample_is_named_partial() -> None:
    """Раздел 16.11: 100 из 278 не могут быть полным анализом."""
    scope = AnalysisScope(total_records=278, records_aggregated=100,
                          records_returned=100, records_displayed=100)
    assert scope.analysis_scope == PARTIAL_SAMPLE
    assert scope.is_full_set is False
    assert "278" in scope.as_dict()["warning"]


def test_full_set_is_named_full() -> None:
    scope = AnalysisScope(total_records=278, records_aggregated=278,
                          records_returned=100, records_displayed=20)
    assert scope.analysis_scope == FULL_SET
    assert "warning" not in scope.as_dict()


def test_high_claim_requires_full_set() -> None:
    manifest = QueryEvidenceManifest(
        tasks_considered=[1, 2], tasks_fully_loaded=[1, 2],
        scope=AnalysisScope(total_records=278, records_aggregated=100),
    )
    status, reason = manifest.classify_claim(RISK_HIGH)
    assert status == CLAIM_INSUFFICIENT
    assert "278" in reason


def test_high_claim_requires_every_task_fully_loaded() -> None:
    """Раздел 4: HIGH без полного контекста каждой задачи — не факт."""
    manifest = QueryEvidenceManifest(
        tasks_considered=[1, 2, 3], tasks_fully_loaded=[1],
        scope=AnalysisScope(total_records=3, records_aggregated=3),
    )
    status, reason = manifest.classify_claim(RISK_HIGH)
    assert status == CLAIM_INSUFFICIENT
    assert "не хватает 2" in reason


def test_high_claim_blocked_by_unprocessed_documents() -> None:
    """Раздел 13: непрочитанные документы запрещают окончательный вывод."""
    manifest = QueryEvidenceManifest(
        tasks_considered=[1], tasks_fully_loaded=[1],
        scope=AnalysisScope(total_records=1, records_aggregated=1),
        usage=EvidenceUsage(documents_available=3, documents_processed=1,
                            unprocessed_documents=2),
    )
    status, reason = manifest.classify_claim(RISK_HIGH)
    assert status == CLAIM_INSUFFICIENT
    assert "документов" in reason


def test_medium_claim_on_sample_is_preliminary() -> None:
    manifest = QueryEvidenceManifest(
        scope=AnalysisScope(total_records=278, records_aggregated=100)
    )
    status, _ = manifest.classify_claim(RISK_MEDIUM)
    assert status == CLAIM_PRELIMINARY


def test_complete_high_claim_is_established() -> None:
    manifest = QueryEvidenceManifest(
        tasks_considered=[1], tasks_fully_loaded=[1],
        scope=AnalysisScope(total_records=1, records_aggregated=1),
        usage=EvidenceUsage(documents_available=1, documents_processed=1),
    )
    status, _ = manifest.classify_claim(RISK_HIGH)
    assert status == CLAIM_ESTABLISHED


# --------------------------------------------------------------------------
# Разделы 8/9/10: HR и зарплата
# --------------------------------------------------------------------------


def test_payroll_source_absence_is_stated_not_substituted(db_session: Session) -> None:
    """Раздел 16.8: нет источника зарплаты — так и сказать."""
    from app.services.canonical.hr_lifecycle import payroll_coverage

    result = payroll_coverage(db_session)
    assert result["answer_status"] == "DATA_NOT_AVAILABLE_IN_PYRUS", (
        f"появился источник зарплаты: {result['forms']}"
    )
    assert result["payroll_forms_found"] > 0, "формы зарплаты вообще не найдены"
    assert result["payroll_forms_with_data"] == 0
    assert result["required_external_source"]


def test_interviews_are_not_accepted_candidates(db_session: Session) -> None:
    """Раздел 16.5: 383 собеседования ≠ 383 принятых."""
    from app.services.canonical.hr_lifecycle import candidate_funnel

    funnel = candidate_funnel(db_session)
    interviews = funnel["events"]["interviews"]
    assert interviews["value"] > 0
    assert "не" in interviews["does_not_mean"] or "принято" in interviews["does_not_mean"]
    assert funnel["outcomes"]["accepted"]["value"] is None
    assert funnel["outcomes"]["accepted"]["status"] == "UNKNOWN"


def test_onboarding_requests_are_not_hires(db_session: Session) -> None:
    """Раздел 16.6: 40 заявок на оформление ≠ 40 новых сотрудников."""
    from app.services.canonical.hr_lifecycle import candidate_funnel

    funnel = candidate_funnel(db_session)
    assert funnel["events"]["onboarding_requests"]["does_not_mean"]
    assert funnel["outcomes"]["hired"]["value"] is None


def test_employee_cards_are_not_headcount(db_session: Session) -> None:
    """Раздел 16.7: 493 карточки ≠ подтверждённая численность."""
    from app.services.canonical.hr_lifecycle import headcount_as_of

    result = headcount_as_of(db_session)
    assert result["headcount"]["value"] is None
    assert result["headcount"]["status"] == "UNKNOWN"
    assert result["components"]["employee_cards_total"]["value"] > 0
    # Оценка сверху допустима, но обязана быть названа оценкой.
    assert result["upper_bound_estimate"]["confidence"] == "probable"
    assert result["required_for_confirmed_headcount"]


def test_person_normalization_uses_nfc() -> None:
    """NFC, а не NFKC: последний уже портил данные в этом проекте."""
    from app.services.canonical.hr_lifecycle import normalize_person

    assert normalize_person("  Иванов   Иван  ") == "иванов иван"
    assert normalize_person("Алёна") == normalize_person("Алена")
    assert normalize_person(None) is None


# --------------------------------------------------------------------------
# Регистрация инструментов в РАБОТАЮЩЕМ сервере
# --------------------------------------------------------------------------


def test_all_tools_declared_before_main_block() -> None:
    """@mcp.tool обязаны стоять ВЫШЕ блока `if __name__ == "__main__"`.

    Живой дефект: шесть инструментов GATE E.4D были дописаны в конец
    server.py, ПОСЛЕ блока запуска. Тесты их видели — они импортируют
    модуль, и декораторы отрабатывают. Работающий сервер не видел: там
    модуль запускается как скрипт, uvicorn.run() блокирует выполнение
    внутри блока, и всё, что ниже, не выполняется никогда. Наружу это
    выглядело как «Unknown tool: compare_payment_tasks» при 33
    инструментах вместо 39.

    Импорт модуля такую ошибку принципиально не ловит — нужна проверка
    порядка объявлений в исходнике.
    """
    import pathlib

    source = pathlib.Path(
        "/app/app/integrations/mcp_v2/server.py"
    )
    if not source.exists():
        source = (
            pathlib.Path(__file__).resolve().parents[2]
            / "app" / "integrations" / "mcp_v2" / "server.py"
        )
    text_content = source.read_text(encoding="utf-8")

    main_idx = text_content.index('if __name__ == "__main__":')
    after_main = text_content[main_idx:]
    assert "@mcp.tool" not in after_main, (
        "объявление @mcp.tool ниже блока запуска — в работающем сервере "
        "такой инструмент зарегистрирован не будет"
    )


def test_registered_tool_count_matches_names_registry() -> None:
    """TOOL_NAMES и фактический реестр FastMCP не должны расходиться.

    TOOL_NAMES используется для available_tool_count в get_connection_info:
    если он разойдётся с реальностью, диагностика начнёт врать о составе.
    """
    from app.integrations.mcp_v2 import server as mcp_v2_server

    registered = {t.name for t in mcp_v2_server.mcp._tool_manager.list_tools()}
    declared = set(mcp_v2_server.TOOL_NAMES)
    assert registered == declared, (
        f"только в реестре: {sorted(registered - declared)}; "
        f"только в TOOL_NAMES: {sorted(declared - registered)}"
    )


def test_declared_attachment_is_visible_even_if_not_ingested(db_session: Session) -> None:
    """Файл, приложенный к форме, обязан быть виден как доказательство.

    Живой дефект моей же реализации: вложения приходят СПИСКОМ объектов, а
    raw_value для списков обнулялся — объявленный «Скан требования»
    оказывался невидимым (attachments_declared=0 при реально приложенном
    файле). Раздел 13 требует различать «документов нет» и «документ есть,
    но не обработан»; без этого различие исчезало молча.
    """
    bundle = build_task_evidence_bundle(db_session, TASK_Q3)
    assert bundle is not None

    file_fields = [f for f in bundle.raw_fields if f.get("type") == "file"]
    if not file_fields:
        import pytest as _pytest

        _pytest.skip("у задачи фикстуры больше нет файловых полей")

    assert bundle.attachments, (
        "поле с файлом есть, но вложение не попало в bundle — "
        "документ стал бы невидим для вывода"
    )
    assert bundle.evidence_completeness["attachments_declared"] >= 1
