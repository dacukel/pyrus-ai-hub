"""GATE E.4D.1C.3: универсальный доступ к сырым данным и кадровая правда.

Гейт закрывает два класса умолчаний.

Первый: значение существует в Pyrus, но недоступно владельцу только потому,
что его каноническая роль не подтверждена. Это ставит телегу впереди
лошади — чтобы подтвердить семантику поля, на него сначала надо посмотреть.

Второй, опаснее: красивое число вместо честного «не выводится». Фраза
«495 карточек минус 11 увольнений = 484 сотрудника» выглядит как факт, но
живая проверка показала, что увольнений 39 (вторая форма даёт ещё 28),
карточек на 19 больше, чем людей, а поля состояния занятости в Pyrus нет
вовсе.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.integrations.mcp_v2 import not_found
from app.services.canonical import hr_master, hr_workbook, raw_query, source_access

# --------------------------------------------------------------------------
# Раздел 2: пустой ответ обязан называть причину
# --------------------------------------------------------------------------


def test_missing_task_and_missing_fact_are_different_answers() -> None:
    """«Нет такой задачи» и «факт ещё не собран» — разные утверждения.

    Голый null делал их неотличимыми и от отказа в доступе тоже.
    """
    a = not_found.task_not_in_hub(123)
    b = not_found.canonical_fact_not_built(123)
    assert a["reason_code"] == not_found.TASK_NOT_IN_HUB
    assert b["reason_code"] == not_found.CANONICAL_FACT_NOT_BUILT_YET
    assert a["reason_code"] != b["reason_code"]
    assert a["result"] is None and b["result"] is None
    # Отсутствие факта разрешится само; отсутствие задачи — нет.
    assert b["retryable"] is True
    assert a["retryable"] is False
    for r in (a, b):
        assert len(r["detail"]) > 40


def test_owner_full_context_allows_highly_restricted(db_session: Session) -> None:
    """Ключ владельца видит закрытые источники.

    Заявленная причина «chat_visible=false блокирует owner_full» живой
    проверкой не подтвердилась: при реальном контексте ключа проверки
    источника и чувствительности возвращают True.
    """
    from app.services.auth import api_keys, policy

    row = db_session.execute(text(
        "SELECT id FROM integration_api_keys WHERE role = 'owner_full' "
        "AND status = 'active' ORDER BY id DESC LIMIT 1"
    )).scalar_one_or_none()
    if row is None:
        return
    ctx = api_keys.build_context_from_api_key(api_keys.get_api_key(db_session, row))
    assert ctx.role == "owner_full"
    assert ctx.allow_highly_restricted is True
    assert policy.check_sensitivity_allowed(ctx, "highly_restricted") is True


# --------------------------------------------------------------------------
# Разделы 3/4/5: доступ к сырым и неразмеченным полям
# --------------------------------------------------------------------------


def test_unmapped_field_is_available_but_not_canonical(db_session: Session) -> None:
    """Неразмеченное поле доступно — и честно помечено как неразмеченное."""
    res = raw_query.query_raw_fields(db_session, raw_query.RawFilters(
        form_ids=[hr_master.FORM_EMPLOYEE_CARD], include_unmapped=True,
        include_archived=True, limit=30))
    assert res["row_count"] > 0, "карточки сотрудников не отдали ни одного поля"
    unmapped = [r for r in res["rows"] if r["mapping_status"] == raw_query.UNMAPPED]
    assert unmapped, "в карточке сотрудника обязаны быть неразмеченные поля"
    for r in unmapped[:5]:
        assert r["canonical_role"] is None
        assert r["reason_code"] == raw_query.SEMANTICS_NOT_CONFIRMED
        assert r["raw_value"] is not None
        assert r["field_id"] and r["field_type"]


def test_field_can_be_requested_by_id_and_by_name(db_session: Session) -> None:
    by_id = raw_query.query_raw_fields(db_session, raw_query.RawFilters(
        form_ids=[hr_master.FORM_EMPLOYEE_CARD],
        field_ids=[hr_master.CARD_FIELDS["last_name"]],
        include_archived=True, limit=20))
    by_name = raw_query.query_raw_fields(db_session, raw_query.RawFilters(
        form_ids=[hr_master.FORM_EMPLOYEE_CARD], field_names=["Фамилия"],
        include_archived=True, limit=20))
    assert by_id["row_count"] > 0
    assert by_id["row_count"] == by_name["row_count"]
    assert {r["field_id"] for r in by_id["rows"]} == {
        r["field_id"] for r in by_name["rows"]}


def test_same_field_name_across_forms_is_flagged(db_session: Session) -> None:
    """«Сумма» в разных формах — разные поля; молча объединять нельзя."""
    c = raw_query.find_name_collisions(db_session, "Сумма")
    if c["occurrences"] <= 1:
        return
    assert c["status"] == raw_query.SEMANTIC_NAME_COLLISION
    assert c["distinct_forms"] > 1
    keys = {m["field_key"] for m in c["matches"]}
    assert len(keys) == len(c["matches"]), "ключи полей обязаны быть различимы"


def test_stable_field_key_survives_name_reuse() -> None:
    a = raw_query.stable_field_key("Оплата счетов", 15, "Сумма")
    b = raw_query.stable_field_key("Оплата штрафов", 29, "Сумма")
    assert a != b
    assert "15" in a and "29" in b


def test_form_schema_lists_mapped_and_unmapped(db_session: Session) -> None:
    d = raw_query.describe_form(db_session, hr_master.FORM_EMPLOYEE_CARD)
    if d.get("status", "").startswith("FORM_SNAPSHOT"):
        return
    assert d["field_count"] > 0
    assert d["mapped_field_count"] + d["unmapped_field_count"] == d["field_count"]
    assert 0.0 <= d["mapping_coverage_percent"] <= 100.0
    names = {f["field_name"] for f in d["fields"]}
    assert "Фамилия" in names
    for f in d["fields"]:
        assert f["mapping_status"] in (raw_query.MAPPED, raw_query.UNMAPPED)
        if f["mapping_status"] == raw_query.UNMAPPED:
            assert f["canonical_role"] is None


# --------------------------------------------------------------------------
# Разделы 10–12: личность, жизненный цикл, численность
# --------------------------------------------------------------------------


def test_full_name_alone_never_confirms_identity() -> None:
    """Однофамильцы и повторный приём — не один человек."""
    assert hr_master.MATCH_NAME_ONLY not in hr_master.CONFIRMING_METHODS
    assert hr_master.MATCH_NAME_BIRTH not in hr_master.CONFIRMING_METHODS
    assert hr_master.MATCH_PERSON_ID in hr_master.CONFIRMING_METHODS
    assert hr_master.MATCH_SNILS in hr_master.CONFIRMING_METHODS


def test_identity_resolution_prefers_strong_anchors() -> None:
    def ev(**kw):
        base = {
            "task_id": 1, "form_id": 1, "source_id": 1, "full_name": None,
            "normalized_name": None, "snils": None, "inn": None,
            "birth_date": None, "position": None, "legal_entity": None,
            "department": None, "site_object": None,
        }
        base.update(kw)
        return hr_master.EmployeeEvidence(**base)

    same_person = [
        ev(task_id=1, full_name="Иванов Иван", normalized_name="иванов иван",
           snils="7000000001"),
        ev(task_id=2, full_name="Иванов И.", normalized_name="иванов и.",
           snils="7000000001"),
    ]
    entities = hr_master.resolve_identities(same_person)
    assert len(entities) == 1
    assert entities[0].confidence == hr_master.CONFIRMED

    namesakes = [
        ev(task_id=3, full_name="Петров Пётр", normalized_name="петров петр"),
        ev(task_id=4, full_name="Петров Пётр", normalized_name="петров петр"),
    ]
    ent = hr_master.resolve_identities(namesakes)
    # Склеены по имени — но НЕ подтверждены.
    assert all(e.confidence != hr_master.CONFIRMED for e in ent)


def test_headcount_is_not_a_subtraction(db_session: Session) -> None:
    """Численность не выводится вычитанием и не выдаётся за факт."""
    h = hr_master.headcount_truth(db_session)
    assert h["headcount_status"] == hr_master.NOT_DERIVABLE
    assert h["confirmed_active_headcount"] is None
    assert h["estimate_classification"] == hr_master.USER_ESTIMATE
    # Обе формы увольнения учтены, а не одна.
    assert len(h["termination_forms_used"]) == 2
    assert h["termination_task_count"] >= h["unique_termination_entity_count"]
    # Прикидка владельца воспроизводится, но помечена как прикидка.
    assert isinstance(h["user_defined_arithmetic_estimate"], int)
    assert len(h["headcount_reason"]) > 80
    assert len(h["why_naive_arithmetic_is_wrong"]) > 80


def test_duplicate_cards_are_counted_not_hidden(db_session: Session) -> None:
    h = hr_master.headcount_truth(db_session)
    assert h["duplicate_card_count"] >= 0
    assert (h["unique_employee_entity_count"] + h["duplicate_card_count"]
            == h["employee_card_task_count"])


def test_unmatched_and_future_terminations_are_reported(db_session: Session) -> None:
    h = hr_master.headcount_truth(db_session)
    assert (h["matched_termination_count"] + h["unmatched_termination_count"]
            == h["unique_termination_entity_count"])
    assert h["future_termination_count"] >= 0


# --------------------------------------------------------------------------
# Разделы 13/14: реестр и книга
# --------------------------------------------------------------------------


def test_salary_is_never_a_generic_amount(db_session: Session) -> None:
    """Поле «Ставка» окладом не объявляется.

    Живые значения — 2200, 3500, 2000: это сменная или дневная ставка, а не
    месячный оклад. Сырое значение владельцу доступно, но зарплатой не
    называется.
    """
    r = hr_master.employee_register(db_session)
    assert r["generic_amount_used_as_salary"] is False
    assert r["salary_status"] == hr_master.SALARY_NOT_CONFIRMED
    assert r["coverage_percent"]["salary"] == 0.0
    for row in r["rows"][:20]:
        assert row["salary"] is None
        assert row["salary_reason"] == hr_master.SALARY_NOT_CONFIRMED


def test_register_reports_confidence_and_coverage(db_session: Session) -> None:
    r = hr_master.employee_register(db_session)
    assert r["row_count"] > 0
    assert set(r["by_confidence"]) <= {
        hr_master.CONFIRMED, hr_master.PROBABLE, hr_master.UNKNOWN}
    for key in ("full_name", "position", "hire_date"):
        assert 0.0 <= r["coverage_percent"][key] <= 100.0
    for row in r["rows"][:10]:
        assert row["identity_confidence"] in (
            hr_master.CONFIRMED, hr_master.PROBABLE, hr_master.UNKNOWN)
        assert row["source_task_ids"]
        assert row["pyrus_urls"]
        assert row["employment_status"] == hr_master.UNKNOWN


def test_hr_workbook_has_five_sheets(db_session: Session) -> None:
    r = hr_master.employee_register(db_session)
    h = hr_master.headcount_truth(db_session)
    blob = hr_workbook.render_hr_workbook(r, h, [])
    assert blob[:2] == b"PK"

    import io

    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(blob))
    assert wb.sheetnames == list(hr_workbook.SHEET_ORDER)
    prov = wb[hr_workbook.SHEET_PROVENANCE]
    labels = {prov.cell(i, 1).value for i in range(1, prov.max_row + 1)}
    assert "headcount_status" in labels
    assert "почему разность неверна" in labels


# --------------------------------------------------------------------------
# Разделы 6/20: доступ к источникам и состояние конвейеров
# --------------------------------------------------------------------------


def test_access_lost_sources_keep_history_and_are_marked_stale(
    db_session: Session
) -> None:
    rep = source_access.access_report(db_session)
    assert rep["form_source_total"] > 0
    assert rep["access_ready_count"] + rep["access_lost_count"] == rep["form_source_total"]
    for s in rep["sources"]:
        assert s["historical_data_retained"] is True
        assert s["freshness_status"] == source_access.STALE_SOURCE_DATA
        assert s["excluded_from_fresh_claims"] is True
        assert s["owner_recommendation"] in (
            source_access.RESTORE_ACCESS_RECOMMENDED,
            source_access.RETIRE_RECOMMENDED,
            source_access.NEEDS_BUSINESS_REVIEW,
        )
    if rep["access_lost_count"]:
        assert rep["company_data_completeness"] == "PARTIAL"
        assert rep["company_data_completeness_reason"]


def test_lost_source_with_tasks_is_not_retired_silently(db_session: Session) -> None:
    """Форма с живыми задачами не объявляется выведенной из эксплуатации."""
    rep = source_access.access_report(db_session)
    for s in rep["sources"]:
        if s["active_task_count"] > 0:
            assert s["current_access_status"] != source_access.FORM_RETIRED_CONFIRMED
            assert s["owner_recommendation"] != source_access.RETIRE_RECOMMENDED


def test_pipeline_state_is_computed_from_database(db_session: Session) -> None:
    """Состояние конвейера обязано переживать перезапуск процесса."""
    st = source_access.pipeline_state(db_session)
    for key in ("last_incremental_sync", "last_discovery_run",
                "last_schema_drift_scan", "search_index_missing",
                "documents_awaiting_download", "open_schema_drift_events"):
        assert key in st
    assert st["overall_status"] in ("HEALTHY", "DEGRADED", "CRITICAL")
    assert isinstance(st["alerts"], list)
    for a in st["alerts"]:
        assert a["code"] and a["detail"]
        assert a["severity"] in ("warning", "critical")


def test_pipeline_state_distinguishes_payload_storage_modes(db_session: Session) -> None:
    """Plain canonical payloads are not falsely reported as missing raw data."""
    st = source_access.pipeline_state(db_session)
    total = int(db_session.execute(text("SELECT count(*) FROM pyrus_tasks")).scalar_one())
    assert st["tasks_with_any_payload"] + st["tasks_without_raw_payload"] == total
    assert (
        st["tasks_with_encrypted_raw_payload"]
        + st["tasks_with_plain_normalized_payload"]
        == st["tasks_with_any_payload"]
    )


def test_new_tools_are_registered_and_catalogued() -> None:
    from app.integrations.mcp_v2.server import TOOL_NAMES, mcp

    expected = {
        "query_raw_fields", "describe_form_schema", "get_employee_register",
        "get_headcount_truth", "get_source_access_report", "get_pipeline_state",
    }
    assert expected <= TOOL_NAMES, "инструмент не попал в каталог доступа"
    registered = {t.name for t in mcp._tool_manager.list_tools()}
    missing = expected - registered
    assert not missing, f"инструмент объявлен, но не зарегистрирован: {missing}"


def test_raw_query_limit_is_bounded() -> None:
    """Один неудачный вопрос не должен забрать весь пул воркеров."""
    assert raw_query.MAX_TASKS <= 5000
    assert raw_query.DEFAULT_TASKS <= raw_query.MAX_TASKS


def test_person_name_normalization_keeps_word_order() -> None:
    """Перестановка слов меняет смысл — нормализация её не делает."""
    a = hr_master.normalize_person_name("Иванов Иван Иванович")
    b = hr_master.normalize_person_name("иванов  иван   иванович")
    assert a == b
    assert a != hr_master.normalize_person_name("Иван Иванов Иванович")
    assert hr_master.normalize_id("123-456-789 00") == "7000000001"
    assert hr_master.normalize_id("") is None
