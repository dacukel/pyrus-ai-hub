"""Этап G2, раздел 14: тесты локальной детерминированной классификации
источников (domain/sensitivity classification, duplicate-candidate grouping,
governance transition) — без обращений к БД или Pyrus."""

import datetime

from app.db.enums import Sensitivity, SourceGovernanceStatus
from app.services.source_inventory import (
    FieldSignals,
    RegisterSignals,
    SourceAuditResult,
    _classify_fields,
    _classify_register,
    _recommend,
    find_duplicate_groups,
    normalize_name_for_grouping,
)

# --- normalize_name_for_grouping / find_duplicate_groups --------------------


def test_version_suffix_is_stripped() -> None:
    assert normalize_name_for_grouping("Оплата штрафов v2.0") == normalize_name_for_grouping(
        "Оплата штрафов v1.0"
    )


def test_department_suffix_is_not_treated_as_version() -> None:
    # Регрессия: раньше _BRACKETS_RE безусловно вырезал содержимое скобок,
    # из-за чего три РАЗНЫХ формы по подразделениям ошибочно считались
    # версиями одной формы (Группа 2 в первом прогоне STAGE_G2_SOURCE_INVENTORY.md).
    office = normalize_name_for_grouping("Табель учета рабочего времени (Офис)")
    cleaning = normalize_name_for_grouping("Табель учета рабочего времени (Клининг)")
    assert office != cleaning
    assert "офис" in office
    assert "клининг" in cleaning


def test_deprecated_marker_bracket_is_kept_as_grouping_signal() -> None:
    a = normalize_name_for_grouping("(НЕ ИСПОЛЬЗОВАТЬ) v 1.4 Согласование счетов на закупку ТМЦ")
    b = normalize_name_for_grouping("[НЕ ИСПОЛЬЗОВАТЬ] Согласование счетов на закупку ТМЦ v 1.2")
    assert a == b


def _result(source_id: int, name: str, task_count: int) -> SourceAuditResult:
    return SourceAuditResult(
        source_id=source_id, pyrus_source_id=str(1000 + source_id), name=name,
        fields=None, register=None, error=None,
        recommended_domain=None, recommended_sensitivity=Sensitivity.INTERNAL,
        recommended_status=SourceGovernanceStatus.PENDING_REVIEW, recommended_wave=None,
        reason="",
    )


def test_find_duplicate_groups_picks_active_by_task_count() -> None:
    results = [
        _result(1, "Бюджет", 0),
        _result(2, "Бюджет", 2),
        _result(3, "Бюджет", 0),
    ]
    groups = find_duplicate_groups(results, already_deprecated={}, task_counts={1: 0, 2: 2, 3: 0})
    assert len(groups) == 1
    group = groups[0]
    assert group.active_candidate_source_id == 2
    assert set(group.historical_source_ids) == {1, 3}


def test_find_duplicate_groups_all_deprecated_yields_no_active_candidate() -> None:
    results = [_result(1, "Старая форма", 0), _result(2, "Старая форма", 0)]
    groups = find_duplicate_groups(
        results, already_deprecated={1: True, 2: True}, task_counts={1: 0, 2: 0}
    )
    assert groups[0].active_candidate_source_id is None
    assert set(groups[0].historical_source_ids) == {1, 2}


def test_find_duplicate_groups_ignores_singletons() -> None:
    results = [_result(1, "Уникальная форма А", 5), _result(2, "Уникальная форма Б", 3)]
    groups = find_duplicate_groups(results, already_deprecated={}, task_counts={})
    assert groups == []


# --- _classify_fields ---------------------------------------------------


def test_classify_fields_counts_types_and_detects_highly_restricted_keyword() -> None:
    template = {
        "fields": [
            {"type": "money", "name": "Сумма"},
            {"type": "person", "name": "Ответственный"},
            {"type": "text", "name": "ИНН контрагента"},
            {"type": "email", "name": "Эл. почта"},
            {"type": "phone", "name": "Телефон"},
        ]
    }
    signals = _classify_fields(template)
    assert signals.money_fields == 1
    assert signals.person_fields == 1
    assert signals.contact_fields == 2
    assert signals.highly_restricted_hit is True


def test_classify_fields_no_pii_keyword_is_not_flagged() -> None:
    template = {"fields": [{"type": "text", "name": "Описание задачи"}, {"type": "catalog", "name": "Объект"}]}
    signals = _classify_fields(template)
    assert signals.highly_restricted_hit is False
    assert signals.catalog_fields == 1


def test_classify_fields_walks_nested_form_link_fields() -> None:
    template = {
        "fields": [
            {
                "type": "form_link",
                "name": "Договор",
                "info": {"fields": [{"type": "text", "name": "Банковский счет реквизиты"}]},
            }
        ]
    }
    signals = _classify_fields(template)
    assert signals.highly_restricted_hit is True
    assert signals.total_fields == 2


# --- _classify_register ---------------------------------------------------


def test_classify_register_computes_activity_window_and_comments_signal() -> None:
    active_page = {"tasks": [{"id": 1}]}
    all_page = {
        "tasks": [
            {"id": 1, "create_date": "2025-01-01T00:00:00Z", "last_modified_date": "2025-06-01T00:00:00Z", "last_note_id": 0},
            {"id": 2, "create_date": "2024-01-01T00:00:00Z", "last_modified_date": "2025-08-01T00:00:00Z", "last_note_id": 7},
        ]
    }
    signals = _classify_register(active_page, all_page)
    assert signals.task_count_active_sample == 1
    assert signals.task_count_all_sample == 2
    assert signals.has_comments_signal is True
    assert signals.earliest_task_at == datetime.datetime.fromisoformat("2024-01-01T00:00:00+00:00")
    assert signals.last_activity_at == datetime.datetime.fromisoformat("2025-08-01T00:00:00+00:00")


def test_classify_register_empty_page_has_no_dates() -> None:
    signals = _classify_register({"tasks": []}, {"tasks": []})
    assert signals.last_activity_at is None
    assert signals.earliest_task_at is None
    assert signals.has_comments_signal is False


# --- _recommend: governance transition rules -------------------------------


def _reg(task_count_all: int) -> RegisterSignals:
    return RegisterSignals(
        task_count_active_sample=task_count_all, task_count_all_sample=task_count_all,
        active_capped=False, all_capped=False,
        last_activity_at=None, earliest_task_at=None, has_comments_signal=False,
    )


def _fields(**overrides: int) -> FieldSignals:
    base = {
        "total_fields": 1, "money_fields": 0, "person_fields": 0, "file_fields": 0,
        "catalog_fields": 0, "contact_fields": 0, "highly_restricted_hit": False,
        "field_type_counts": {},
    }
    base.update(overrides)
    return FieldSignals(**base)  # type: ignore[arg-type]


def test_recommend_already_deprecated_stays_excluded() -> None:
    domain, sens, status, wave, reason = _recommend(
        "Старая форма", "Договоры", _fields(), _reg(5), is_already_deprecated=True
    )
    assert status == SourceGovernanceStatus.EXCLUDED_DEPRECATED


def test_recommend_no_tasks_stays_pending_review() -> None:
    domain, sens, status, wave, reason = _recommend(
        "Форма без задач", "Договоры", _fields(), _reg(0), is_already_deprecated=False
    )
    assert status == SourceGovernanceStatus.PENDING_REVIEW
    assert "нет задач" in reason


def test_recommend_undetermined_domain_stays_pending_review() -> None:
    domain, sens, status, wave, reason = _recommend(
        "Загадочная форма", None, _fields(), _reg(3), is_already_deprecated=False
    )
    assert domain is None
    assert status == SourceGovernanceStatus.PENDING_REVIEW


def test_recommend_money_fields_infer_finance_domain_and_restricted_sensitivity() -> None:
    domain, sens, status, wave, reason = _recommend(
        "Универсальная форма", None, _fields(money_fields=1), _reg(3), is_already_deprecated=False
    )
    assert domain == "Финансы и платежи"
    assert sens == Sensitivity.RESTRICTED
    # restricted/highly_restricted всегда требует ручного решения (раздел 8)
    assert status == SourceGovernanceStatus.PENDING_REVIEW


def test_recommend_hrm_domain_forces_highly_restricted_even_without_person_field_or_keyword() -> None:
    # Регрессия (Этап G3): реальная форма увольнения хранит ФИО в обычном
    # text-поле "ФИО Сотрудника" (не типа person, не совпадает с
    # _HIGHLY_RESTRICTED_NAME_RE) — раньше это давало CONFIDENTIAL/
    # approved_active для формы с реальными кадровыми данными (id=104).
    domain, sens, status, wave, reason = _recommend(
        "Увольнение линейного персонала", "Управление персоналом / Pyrus HRM",
        _fields(person_fields=0, highly_restricted_hit=False), _reg(200),
        is_already_deprecated=False,
    )
    assert sens == Sensitivity.HIGHLY_RESTRICTED
    assert status == SourceGovernanceStatus.PENDING_REVIEW


def test_recommend_highly_restricted_keyword_forces_pending_review_regardless_of_domain() -> None:
    domain, sens, status, wave, reason = _recommend(
        "Служебная записка", "Секретариат", _fields(highly_restricted_hit=True), _reg(3),
        is_already_deprecated=False,
    )
    assert sens == Sensitivity.HIGHLY_RESTRICTED
    assert status == SourceGovernanceStatus.PENDING_REVIEW


def test_recommend_internal_domain_with_tasks_becomes_approved_active() -> None:
    domain, sens, status, wave, reason = _recommend(
        "IT запрос", "IT и сервис", _fields(), _reg(10),
        is_already_deprecated=False,
    )
    assert sens == Sensitivity.INTERNAL
    assert status == SourceGovernanceStatus.APPROVED_ACTIVE
    assert wave == 2


def test_recommend_never_produces_chat_visible_true_for_restricted() -> None:
    # Раздел 8: chat_visible=true запрещён для confidential/restricted/highly_restricted
    # на G2 — здесь проверяем, что governance_status для этих уровней никогда
    # не становится APPROVED_ACTIVE напрямую в обход ручного решения владельца.
    for sensitivity_trigger in ({"money_fields": 1}, {"highly_restricted_hit": True}):
        _, sens, status, _, _ = _recommend(
            "Форма", "Договоры", _fields(**sensitivity_trigger), _reg(5), is_already_deprecated=False
        )
        assert sens in (Sensitivity.RESTRICTED, Sensitivity.HIGHLY_RESTRICTED)
        assert status == SourceGovernanceStatus.PENDING_REVIEW
