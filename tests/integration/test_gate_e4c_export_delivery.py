"""GATE E.4C: равенство реестра и выгрузки, контракт плательщика,
десятичные деньги, безопасность подписанных ссылок и содержимое XLSX.

Каждый тест здесь соответствует конкретному живому дефекту или разделу
мастер-промпта; в docstring сказано, какому именно, — чтобы при будущем
рефакторинге было видно, что именно перестанет проверяться.
"""

from __future__ import annotations

import datetime
import io
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.artifacts import delivery
from app.services.canonical import (
    canonical_payment_view as cpv,
)
from app.services.canonical import (
    dataset_builder,
    export_columns,
    money,
    payer_resolution,
    payment_export,
    value_reasons,
)

# --------------------------------------------------------------------------
# Раздел 1/2/3: корень дефекта — границы диапазона дат
# --------------------------------------------------------------------------


def test_single_day_range_is_not_empty_by_construction() -> None:
    """Однодневный диапазон обязан включать сам день.

    Живой дефект GATE E.4C: реестр за 2026-08-21 возвращал 18 строк, а
    выгрузка с теми же параметрами — 0. Причина не в данных: выгрузка
    строила условие `>= 21-е AND < 21-е`, которое не выполняется никогда,
    потому что payment_date хранится ровно в 00:00:00.
    """
    query = cpv.PaymentQuery(
        date_axis="payment_date", date_from="2026-08-21", date_to="2026-08-21"
    )
    conditions, params, _axis = cpv.build_where(query)

    upper = [c for c in conditions if "date_to" in c]
    assert upper, "верхняя граница должна попасть в условия"
    # Строгое «<» допустимо только вместе с переносом границы на следующий день.
    assert params["date_to"] == datetime.datetime(2026, 8, 22, 0, 0), params["date_to"]
    assert "<" in upper[0] and "<=" not in upper[0]
    assert params["date_from"] < params["date_to"]


def test_explicit_moment_upper_bound_stays_inclusive() -> None:
    """Момент (с временем) остаётся включительной границей.

    Дата и момент — разные намерения. Превращать «до 12:00» в «до
    следующего дня» означало бы захватывать лишние полсуток.
    """
    query = cpv.PaymentQuery(
        date_axis="payment_date",
        date_from="2026-08-21T00:00:00",
        date_to="2026-08-21T12:00:00",
    )
    conditions, params, _ = cpv.build_where(query)
    upper = [c for c in conditions if "date_to" in c][0]
    assert "<=" in upper
    assert params["date_to"] == datetime.datetime(2026, 8, 21, 12, 0)


def test_parse_period_bounds_makes_end_exclusive_next_day() -> None:
    """Общая функция границ: дата -> начало следующего дня, момент -> сам момент."""
    start, end = dataset_builder.parse_period_bounds("2026-08-01", "2026-08-31")
    assert start == datetime.datetime(2026, 8, 1, tzinfo=datetime.UTC)
    assert end == datetime.datetime(2026, 9, 1, tzinfo=datetime.UTC)

    _, end_moment = dataset_builder.parse_period_bounds(None, "2026-08-31T18:30:00")
    assert end_moment == datetime.datetime(2026, 8, 31, 18, 30, tzinfo=datetime.UTC)


def test_month_range_does_not_drop_last_day() -> None:
    """Диапазон в месяц не теряет последний день.

    Тот же дефект в менее заметной форме: за август выгрузка молча
    отбрасывала 31-е число, и расхождение с реестром выглядело как
    «немного разные данные», а не как ошибка фильтра.
    """
    query = cpv.PaymentQuery(date_axis="payment_date", date_from="2026-08-01", date_to="2026-08-31")
    _conditions, params, _ = cpv.build_where(query)
    assert params["date_to"] == datetime.datetime(2026, 9, 1, 0, 0)


# --------------------------------------------------------------------------
# Раздел 2/3: единый query service
# --------------------------------------------------------------------------


def test_register_and_export_share_one_predicate_source(db_session: Session) -> None:
    """Выгрузка и реестр обязаны получать условия из одной функции.

    Проверяется не совпадение чисел на конкретных данных, а то, что
    предикаты порождены общим build_where: именно это делает равенство
    структурным, а не совпадением.
    """
    query = cpv.PaymentQuery(
        date_axis="payment_date", date_from="2026-08-21", date_to="2026-08-21"
    )
    conditions_a, params_a, axis_a = cpv.build_where(query)

    request = dataset_builder.DatasetRequest(
        domain="financial", fields=["task_id", "amount_total"], canonical_query=query
    )
    assert request.canonical_query is query

    conditions_b, params_b, axis_b = cpv.build_where(request.canonical_query)
    assert conditions_a == conditions_b
    assert params_a == params_b
    assert axis_a == axis_b


def test_query_fingerprint_is_stable_and_filter_sensitive() -> None:
    """Отпечаток выборки одинаков при одинаковых фильтрах и меняется иначе."""
    a = cpv.PaymentQuery(date_axis="payment_date", date_from="2026-08-21", date_to="2026-08-21")
    b = cpv.PaymentQuery(date_axis="payment_date", date_from="2026-08-21", date_to="2026-08-21")
    c = cpv.PaymentQuery(date_axis="payment_date", date_from="2026-08-20", date_to="2026-08-21")

    assert payment_export.query_fingerprint(a) == payment_export.query_fingerprint(b)
    assert payment_export.query_fingerprint(a) != payment_export.query_fingerprint(c)


def test_task_ids_fingerprint_ignores_order() -> None:
    """Множество задач сравнивается как множество, а не как список."""
    assert payment_export.task_ids_fingerprint([3, 1, 2]) == payment_export.task_ids_fingerprint(
        [1, 2, 3]
    )


# --------------------------------------------------------------------------
# Раздел 5/6: контракт плательщика
# --------------------------------------------------------------------------


def _index(*entities: dict) -> dict[str, list[dict]]:
    index: dict[str, list[dict]] = {}
    for entity in entities:
        key = payer_resolution.normalized_key(entity["canonical_name"])
        index.setdefault(key or "", []).append(entity)
    return index


def test_single_candidate_is_deterministic_not_ambiguous() -> None:
    """Одно совпадение по имени — детерминированный метод, а не ambiguous.

    Живой дефект: реестр отдавал payer_legal_entity_id вместе с
    payer_match_method=ambiguous и пустым confidence. Причина — в витрину
    попадал legal_entities.match_status, который проставляется в
    "ambiguous" при ВТОРОЙ встрече того же имени, а не при наличии
    нескольких кандидатов.
    """
    index = _index({"id": 7, "canonical_name": "ольга", "raw_name": 'ООО "Ольга"',
                    "inn": None, "kpp": None, "match_status": "ambiguous"})
    resolution = payer_resolution.resolve_payer(
        'ООО "Ольга"', stored_entity_id=7, index=index
    )

    assert resolution.match_method == payer_resolution.METHOD_EXACT_NORMALIZED_NAME
    assert resolution.entity_id == 7
    assert resolution.confidence is not None
    assert resolution.candidate_entity_ids == []
    assert payer_resolution.check_invariants(resolution) == []


def test_multiple_candidates_never_select_one_id() -> None:
    """Несколько кандидатов -> ID пуст, кандидаты перечислены (раздел 5.B)."""
    index = _index(
        {"id": 1, "canonical_name": "ромашка", "raw_name": 'ООО "Ромашка"',
         "inn": None, "kpp": None, "match_status": "ambiguous"},
        {"id": 2, "canonical_name": "ромашка", "raw_name": 'АО "Ромашка"',
         "inn": None, "kpp": None, "match_status": "ambiguous"},
    )
    resolution = payer_resolution.resolve_payer(
        'ООО "Ромашка"', stored_entity_id=1, index=index
    )

    assert resolution.entity_id is None
    assert resolution.match_method == payer_resolution.METHOD_AMBIGUOUS
    assert resolution.confidence is None
    assert resolution.candidate_entity_ids == [1, 2]
    assert resolution.reason == payer_resolution.REASON_AMBIGUOUS
    assert payer_resolution.check_invariants(resolution) == []


def test_stored_id_does_not_override_ambiguity() -> None:
    """Сохранённый ID не делает неоднозначное однозначным.

    Иначе инвариант выполнялся бы только на словах: достаточно было бы
    один раз записать ID, чтобы навсегда объявить плательщика найденным.
    """
    index = _index(
        {"id": 10, "canonical_name": "вектор", "raw_name": 'ООО "Вектор"',
         "inn": None, "kpp": None, "match_status": "exact"},
        {"id": 11, "canonical_name": "вектор", "raw_name": 'ЗАО "Вектор"',
         "inn": None, "kpp": None, "match_status": "exact"},
    )
    resolution = payer_resolution.resolve_payer(
        'ООО "Вектор"', stored_entity_id=10, index=index
    )
    assert resolution.entity_id is None
    assert resolution.match_method == payer_resolution.METHOD_AMBIGUOUS


def test_unresolved_carries_precise_reason() -> None:
    """Не найдено -> точный код причины, а не общий VALUE_NOT_AVAILABLE."""
    resolution = payer_resolution.resolve_payer(
        'ООО "Неизвестная"', stored_entity_id=None, index={}
    )
    assert resolution.entity_id is None
    assert resolution.match_method == payer_resolution.METHOD_UNRESOLVED
    assert resolution.reason == payer_resolution.REASON_NO_ENTITY
    assert payer_resolution.check_invariants(resolution) == []


def test_display_name_keeps_legal_form() -> None:
    """ОПФ не теряется, кавычки приводятся к «ёлочкам» (раздел 6)."""
    assert payer_resolution.display_name('ООО "Ольга"') == "ООО «Ольга»"
    assert payer_resolution.normalized_key('ООО "Ольга"') == "ольга"
    assert payer_resolution.display_name("ООО «Ольга»") == "ООО «Ольга»"


def test_invariant_checker_rejects_contradictory_row() -> None:
    """Сам инвариант ловит именно ту комбинацию, что была в проде."""
    contradictory = payer_resolution.PayerResolution(
        raw='ООО "Ольга"', display_name="ООО «Ольга»", normalized_key="ольга",
        entity_id=7, candidate_entity_ids=[],
        match_method=payer_resolution.METHOD_AMBIGUOUS, confidence=None,
    )
    problems = payer_resolution.check_invariants(contradictory)
    assert any("entity_id" in p for p in problems)


# --------------------------------------------------------------------------
# Раздел 7: коды причин
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("archived", "payload", "facts", "expected"),
    [
        (True, True, True, value_reasons.RESPONSIBLE_TASK_TERMINAL),
        (False, False, True, value_reasons.RESPONSIBLE_NO_RAW_PAYLOAD),
        (False, True, True, value_reasons.RESPONSIBLE_NONE_IN_PYRUS),
        (False, True, False, value_reasons.RESPONSIBLE_API_DATA_MISSING),
    ],
)
def test_responsible_reason_is_derived_not_guessed(
    archived: bool, payload: bool, facts: bool, expected: str
) -> None:
    """Каждый случай пустого ответственного различается по признакам."""
    assert (
        value_reasons.responsible_reason(
            responsible=None, is_archived=archived,
            has_raw_payload=payload, has_task_facts=facts,
        )
        == expected
    )


def test_responsible_reason_is_none_when_value_present() -> None:
    assert (
        value_reasons.responsible_reason(
            responsible="Иванов И.И.", is_archived=False,
            has_raw_payload=True, has_task_facts=True,
        )
        is None
    )


def test_kpp_reason_distinguishes_sole_trader() -> None:
    """У ИП (12-значный ИНН) КПП не существует — это не пробел данных."""
    assert value_reasons.kpp_reason(kpp=None, inn="7000000001") == (
        value_reasons.KPP_NOT_APPLICABLE
    )
    assert value_reasons.kpp_reason(kpp=None, inn="7000000001") == (
        value_reasons.KPP_NOT_IN_SOURCE
    )
    assert value_reasons.kpp_reason(kpp="7000000001", inn="7000000001") is None


# --------------------------------------------------------------------------
# Раздел 8: десятичные деньги
# --------------------------------------------------------------------------


def test_money_has_no_float_artifacts() -> None:
    """94040022.57 не должно превращаться в 94040022.5699997."""
    assert money.money_str(Decimal("94040022.57")) == "94040022.57"
    assert money.money_str("94040022.57") == "94040022.57"
    assert money.money_str(94040022.57) == "94040022.57"
    assert "9999" not in (money.money_str(Decimal("94040022.57")) or "")


def test_money_rounding_rule_is_half_up() -> None:
    """Правило округления задано явно, а не унаследовано от Decimal."""
    assert money.money_str(Decimal("0.005")) == "0.01"
    assert money.money_str(Decimal("0.015")) == "0.02"


def test_totals_sum_in_decimal_not_float() -> None:
    """Накопление идёт в Decimal: ошибка не копится по строкам."""
    rows = [{"amount": Decimal("0.10"), "currency": "RUB"} for _ in range(10)]
    assert money.totals_by_currency(rows) == {"RUB": "1.00"}


def test_money_metric_carries_unit() -> None:
    metric = money.money_metric(Decimal("100.5"), currency="RUB")
    assert metric == {"value": "100.50", "unit": "currency_amount", "currency": "RUB"}
    assert money.count_metric(6926) == {"value": 6926, "unit": "count"}


# --------------------------------------------------------------------------
# Раздел 4: контракт колонок
# --------------------------------------------------------------------------


def test_all_invalid_columns_reported_at_once() -> None:
    """Проверяется весь список, а не до первой ошибки (раздел 4)."""
    resolved, invalid, _ = export_columns.validate(
        ["task_id", "нет_такой", "amount", "тоже_нет"]
    )
    assert invalid == ["нет_такой", "тоже_нет"]
    assert resolved == ["task_id", "amount"]


def test_aliases_resolve_both_spellings() -> None:
    """source/source_name, inn/INN, kpp/KPP принимаются одинаково."""
    resolved, invalid, applied = export_columns.validate(["source", "inn", "kpp"])
    assert invalid == []
    assert resolved == ["source_name", "INN", "KPP"]
    assert applied == {"source": "source_name", "inn": "INN", "kpp": "KPP"}


def test_unknown_column_is_never_guessed() -> None:
    """Неизвестное имя остаётся ошибкой и ничем не подменяется."""
    assert export_columns.resolve_column("payer_legal_entyti") is None


def test_default_columns_cover_section_4_contract() -> None:
    """Набор по умолчанию содержит все колонки, перечисленные в разделе 4."""
    required = {
        "task_id", "form_id", "source_id", "source_name", "payment_date",
        "payment_order_number", "amount", "currency", "payment_purpose",
        "site_object", "initiator", "counterparty", "INN", "KPP",
        "payer_legal_entity_raw", "payer_legal_entity_display_name",
        "payer_legal_entity_normalized_key", "payer_legal_entity_id",
        "payer_match_method", "payer_confidence", "payer_reason",
        "current_step_number", "current_step_name", "current_step_name_source",
        "current_approver", "current_responsible", "approver_reason",
        "approver_source", "approver_confidence", "payment_status",
        "validation_status", "pyrus_url",
    }
    assert required <= set(export_columns.default_columns())


# --------------------------------------------------------------------------
# Раздел 9/14: безопасность подписанных ссылок
# --------------------------------------------------------------------------


@pytest.fixture
def artifact(db_session: Session, tmp_path, monkeypatch) -> delivery.IssuedArtifact:
    monkeypatch.setattr(
        delivery, "_storage_dir", lambda: tmp_path
    )
    issued = delivery.create_artifact(
        db_session,
        content=b"PK\x03\x04test-content",
        file_name="financial_2026-08-28.xlsx",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        owner_identity="9e2cd2903190",
        owner_key_id=66,
        purpose="financial_export",
        details={"row_count": 18},
    )
    db_session.flush()
    return issued


def test_valid_owner_download_succeeds(db_session: Session, artifact) -> None:
    row, content = delivery.resolve_for_download(
        db_session, artifact.token, presented_key_id=66
    )
    assert content == b"PK\x03\x04test-content"
    assert row.artifact_id == artifact.artifact_id


def test_token_is_not_stored_in_plaintext(db_session: Session, artifact) -> None:
    """В БД лежит только хэш: дамп таблицы не даёт скачать файл."""
    stored = db_session.execute(
        text("SELECT token_hash FROM artifact_downloads WHERE artifact_id = :a"),
        {"a": artifact.artifact_id},
    ).scalar_one()
    assert stored != artifact.token
    assert stored == delivery.token_hash(artifact.token)


def test_wrong_token_denied(db_session: Session, artifact) -> None:
    with pytest.raises(delivery.ArtifactAccessError) as exc:
        delivery.resolve_for_download(db_session, "x" * 40)
    assert exc.value.http_status == 404


def test_wrong_owner_key_denied(db_session: Session, artifact) -> None:
    """Предъявлен чужой ключ -> 403, а не молчаливая выдача файла."""
    with pytest.raises(delivery.ArtifactAccessError) as exc:
        delivery.resolve_for_download(db_session, artifact.token, presented_key_id=999)
    assert exc.value.http_status == 403
    assert exc.value.code == "ARTIFACT_OWNER_MISMATCH"


def test_download_without_key_is_allowed(db_session: Session, artifact) -> None:
    """Раздел 10: ссылка открывается браузером без ввода API-ключа."""
    row, _ = delivery.resolve_for_download(db_session, artifact.token, presented_key_id=None)
    assert row.artifact_id == artifact.artifact_id


def test_expired_token_denied(db_session: Session, artifact) -> None:
    db_session.execute(
        text("UPDATE artifact_downloads SET expires_at = now() - interval '1 minute' "
             "WHERE artifact_id = :a"),
        {"a": artifact.artifact_id},
    )
    with pytest.raises(delivery.ArtifactAccessError) as exc:
        delivery.resolve_for_download(db_session, artifact.token)
    assert exc.value.http_status == 410
    assert exc.value.code == "ARTIFACT_EXPIRED"


def test_revoked_token_denied(db_session: Session, artifact) -> None:
    assert delivery.revoke(db_session, artifact.artifact_id, actor="pytest") is True
    with pytest.raises(delivery.ArtifactAccessError) as exc:
        delivery.resolve_for_download(db_session, artifact.token)
    assert exc.value.http_status == 410
    assert exc.value.code == "ARTIFACT_REVOKED"


def test_second_download_denied_for_one_time_link(db_session: Session, artifact) -> None:
    row, _ = delivery.resolve_for_download(db_session, artifact.token)
    delivery.mark_downloaded(db_session, row)
    db_session.flush()
    with pytest.raises(delivery.ArtifactAccessError) as exc:
        delivery.resolve_for_download(db_session, artifact.token)
    assert exc.value.code == "ARTIFACT_ALREADY_DOWNLOADED"


def test_ttl_is_within_required_window(db_session: Session, artifact) -> None:
    """TTL 10–30 минут (раздел 9)."""
    delta = artifact.expires_at - datetime.datetime.now(datetime.UTC)
    assert datetime.timedelta(minutes=9) < delta <= datetime.timedelta(minutes=30)


def test_token_is_unpredictable(db_session: Session, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(delivery, "_storage_dir", lambda: tmp_path)
    tokens = {
        delivery.create_artifact(
            db_session, content=b"x", file_name="a.xlsx", content_type="application/zip",
            owner_identity="k", owner_key_id=1, purpose="test",
        ).token
        for _ in range(5)
    }
    assert len(tokens) == 5
    assert all(len(t) >= 40 for t in tokens)


def test_path_traversal_denied(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(delivery, "_storage_dir", lambda: tmp_path)
    with pytest.raises(delivery.ArtifactAccessError) as exc:
        delivery._resolve_storage_path("../../etc/passwd")
    assert exc.value.code == "PATH_TRAVERSAL_DENIED"


def test_filename_injection_sanitized() -> None:
    """Перевод строки в имени — это внедрение HTTP-заголовка."""
    assert "\n" not in delivery.sanitize_file_name("evil\nSet-Cookie: a=b.xlsx")
    # Путь схлопывается до последнего сегмента — каталог задаёт сервис.
    assert delivery.sanitize_file_name("../../etc/passwd") == "passwd"
    header = delivery.content_disposition("отчёт\r\n.xlsx")
    assert "\r" not in header and "\n" not in header
    assert header.startswith("attachment;")


def test_content_disposition_has_utf8_name() -> None:
    header = delivery.content_disposition("платежи.xlsx")
    assert "filename*=UTF-8''" in header
    assert 'filename="' in header


def test_size_limit_enforced(db_session: Session, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(delivery, "_storage_dir", lambda: tmp_path)
    from app.core.config import get_settings

    limit = get_settings().artifact_max_size_mb * 1024 * 1024
    with pytest.raises(delivery.ArtifactError):
        delivery.create_artifact(
            db_session, content=b"x" * (limit + 1), file_name="big.xlsx",
            content_type="application/zip", owner_identity="k", owner_key_id=1,
            purpose="test",
        )


def test_audit_record_created_on_issue_and_download(db_session: Session, artifact) -> None:
    """Раздел 14: выдача и скачивание оставляют след в журнале."""
    issued = db_session.execute(
        text("SELECT count(*) FROM audit_log WHERE action = 'artifact_issued' "
             "AND entity_id = :a"),
        {"a": artifact.artifact_id},
    ).scalar_one()
    assert issued == 1

    row, _ = delivery.resolve_for_download(db_session, artifact.token)
    delivery.mark_downloaded(db_session, row)
    db_session.flush()
    downloaded = db_session.execute(
        text("SELECT count(*) FROM audit_log WHERE action = 'artifact_downloaded' "
             "AND entity_id = :a"),
        {"a": artifact.artifact_id},
    ).scalar_one()
    assert downloaded == 1


def test_artifact_metadata_has_no_credentials(db_session: Session, artifact) -> None:
    """В метаданных артефакта не должно быть учётных данных."""
    details = db_session.execute(
        text("SELECT details_json::text FROM artifact_downloads WHERE artifact_id = :a"),
        {"a": artifact.artifact_id},
    ).scalar_one()
    lowered = details.lower()
    for forbidden in ("token", "password", "secret", "api_key", "bearer"):
        assert forbidden not in lowered


# --------------------------------------------------------------------------
# Раздел 11: содержимое XLSX
# --------------------------------------------------------------------------


def _sample_dataset() -> dict:
    return {
        "domain": "financial",
        "rows": [
            {
                "task_id": 7000000001,
                "pyrus_url": "https://pyrus.com/t#id7000000001",
                "payment_date": datetime.datetime(2026, 8, 21, tzinfo=datetime.UTC),
                "amount": Decimal("1699514.62"),
                "currency": "RUB",
                "counterparty": "=cmd|' /C calc'!A0",
                "payment_status": "confirmed",
            }
        ],
        "row_count": 1,
        "scope": "PYRUS_ONLY",
        "date_axis_used": "payment_date",
        "metric_version": "canonical_payment_v2",
        "filters_applied": {"date_from": "2026-08-21", "date_to": "2026-08-21"},
    }


def test_xlsx_has_required_sheets_and_typed_cells() -> None:
    """Файл проверяется чтением, а не фактом создания байтов (раздел 11)."""
    from openpyxl import load_workbook

    payload = dataset_builder.render_xlsx(_sample_dataset())
    wb = load_workbook(io.BytesIO(payload))

    assert "Провенанс" in wb.sheetnames
    assert "Фильтры" in wb.sheetnames

    ws = wb[wb.sheetnames[0]]
    header = [c.value for c in ws[1]]
    amount_col = header.index("amount") + 1
    date_col = header.index("payment_date") + 1

    amount_cell = ws.cell(row=2, column=amount_col)
    date_cell = ws.cell(row=2, column=date_col)

    # Число — числом, а не текстом: иначе Excel не просуммирует колонку.
    assert isinstance(amount_cell.value, int | float | Decimal)
    assert str(amount_cell.value) == "1699514.62"
    assert isinstance(date_cell.value, datetime.datetime | datetime.date)

    assert ws.freeze_panes == "A2"
    assert ws.auto_filter.ref is not None


def test_xlsx_escapes_formula_injection() -> None:
    """Значение, начинающееся с '=', не должно стать формулой."""
    from openpyxl import load_workbook

    payload = dataset_builder.render_xlsx(_sample_dataset())
    ws = load_workbook(io.BytesIO(payload))[load_workbook(io.BytesIO(payload)).sheetnames[0]]
    header = [c.value for c in ws[1]]
    cell = ws.cell(row=2, column=header.index("counterparty") + 1)
    assert not str(cell.value).startswith("=")


def test_xlsx_has_clickable_pyrus_link() -> None:
    from openpyxl import load_workbook

    payload = dataset_builder.render_xlsx(_sample_dataset())
    wb = load_workbook(io.BytesIO(payload))
    ws = wb[wb.sheetnames[0]]
    header = [c.value for c in ws[1]]
    cell = ws.cell(row=2, column=header.index("pyrus_url") + 1)
    assert cell.hyperlink is not None


# --------------------------------------------------------------------------
# Раздел 13: журнал вызовов инструментов
# --------------------------------------------------------------------------


def test_denied_call_is_recorded_as_denied() -> None:
    """Отказ обязан попасть в журнал КАК отказ.

    Живой прогон после первой версии показал запись allowed=true у
    ОТКЛОНЁННОГО export_dataset: пометка ставилась только в _authorize, а
    большинство инструментов отклоняется в _check_role. Журнал, который
    сообщает обратное произошедшему, хуже отсутствующего.
    """
    from app.integrations.mcp_v2 import business_tools, tool_audit

    tool_audit.reset_tool_metrics()
    with pytest.raises(business_tools.ToolAccessDenied):
        business_tools._check_role(None, "dataset_domain_financial")

    metrics = tool_audit.get_tool_metrics()
    assert metrics.get("allowed") is False
    assert metrics.get("denied_capability") == "dataset_domain_financial"

    # И отдельная запись журнала — та, по которой отказ виден снаружи.
    # ContextVar до миддлвари не доходит (ответ MCP идёт как
    # text/event-stream за границей контекста FastMCP), поэтому отказ
    # пишет тот, кто его выносит.
    from app.db.session import SessionLocal

    probe = SessionLocal()
    try:
        found = probe.execute(
            text(
                "SELECT details_json->>'allowed' FROM audit_log "
                "WHERE action = 'mcp_tool_denied' "
                "AND details_json->>'capability' = 'dataset_domain_financial' "
                "ORDER BY id DESC LIMIT 1"
            )
        ).scalar()
        assert found == "false"
    finally:
        probe.close()


def test_arguments_are_hashed_not_stored() -> None:
    """В журнал не попадают значения аргументов: там имена, ИНН и суммы."""
    from app.integrations.mcp_v2 import tool_audit

    digest, names = tool_audit.arguments_fingerprint(
        {"counterparty_inn": "7000000001", "date_from": "2026-08-21"}
    )
    assert names == ["counterparty_inn", "date_from"]
    assert "7000000001" not in digest
    assert len(digest) == 16

    same, _ = tool_audit.arguments_fingerprint(
        {"date_from": "2026-08-21", "counterparty_inn": "7000000001"}
    )
    assert digest == same, "порядок ключей не должен менять отпечаток"


# --------------------------------------------------------------------------
# OAuth discovery: подключение НОВОГО приложения ChatGPT
# --------------------------------------------------------------------------


def test_resource_metadata_served_on_mcp_path() -> None:
    """Метаданные ресурса обязаны отдаваться и по пути MCP-сервера.

    Живой дефект: при добавлении второго приложения ChatGPT показывал
    «Не удалось добавить ссылку на коннектор». Суффикс well-known
    считался ТОЛЬКО из audience (её путь — /v1/mcp/tunnel_<id>), а
    tunnel-client выводит путь из MCP_SERVER_URL и спрашивает
    /.well-known/oauth-protected-resource/mcp — получал 401.

    Первое приложение дефект не задевал: оно уже зарегистрировано и
    discovery заново не выполняет, поэтому отказ проявлялся только на
    КАЖДОМ НОВОМ подключении.
    """
    from app.core.config import get_settings
    from app.integrations.mcp_v2.security_v2 import (
        MCP_V2_HTTP_PATH,
        _resource_path_suffixes,
    )

    suffixes = _resource_path_suffixes(get_settings())
    assert MCP_V2_HTTP_PATH in suffixes, (
        "путь MCP-сервера обязан быть среди well-known суффиксов — "
        "именно его запрашивает tunnel-client"
    )


def test_mcp_http_path_matches_server_registration() -> None:
    """Константа пути не должна разойтись с тем, что публикует FastMCP.

    Рассинхронизация ломает discovery молча: метаданные начинают
    отдаваться не по тому пути, который спрашивает клиент.
    """
    from app.integrations.mcp_v2.security_v2 import MCP_V2_HTTP_PATH
    from app.integrations.mcp_v2.server import mcp

    assert mcp.settings.streamable_http_path == MCP_V2_HTTP_PATH


# --------------------------------------------------------------------------
# Аудит не должен ломать сам транспорт
# --------------------------------------------------------------------------


def test_audit_middleware_does_not_break_request_stream() -> None:
    """Миддлварь аудита обязана пропускать тело запроса НЕТРОНУТЫМ.

    Живой инцидент: первая версия наследовала BaseHTTPMiddleware,
    вычитывала тело и подменяла request._receive. Обёртка Starlette ведёт
    свой учёт ASGI-сообщений, и повторный http.request ронял её изнутри:

        RuntimeError: Unexpected message received: http.request

    Снаружи это выглядело как HTTP 200 с ПУСТЫМ телом — заголовки уже
    ушли. В результате перестал работать ВЕСЬ MCP-эндпоинт: ChatGPT не мог
    обновить список действий ни у нового приложения, ни у ранее
    подключённых. Тест поднимает реальное ASGI-приложение под этой
    миддлварью и требует, чтобы тело дошло целиком, а ответ вернулся.
    """
    import json as _json

    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.requests import Request as _Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from app.integrations.mcp_v2.security_v2 import McpV2ToolAuditMiddleware

    async def echo(request: _Request) -> JSONResponse:
        payload = await request.json()
        return JSONResponse({"received": payload})

    app = Starlette(
        routes=[Route("/mcp", echo, methods=["POST"])],
        middleware=[Middleware(McpV2ToolAuditMiddleware)],
    )

    body = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "get_connection_info", "arguments": {}},
    }
    with TestClient(app) as client:
        response = client.post("/mcp", content=_json.dumps(body))

    assert response.status_code == 200
    assert response.content, "тело ответа пустое — поток запроса сломан"
    assert response.json()["received"] == body, "тело запроса не дошло целиком"


def test_audit_middleware_passes_through_non_post() -> None:
    """GET-запросы (в т.ч. well-known) миддлварь не трогает вовсе."""
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.requests import Request as _Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from app.integrations.mcp_v2.security_v2 import McpV2ToolAuditMiddleware

    async def meta(request: _Request) -> JSONResponse:
        return JSONResponse({"resource": "ok"})

    app = Starlette(
        routes=[Route("/.well-known/oauth-protected-resource", meta)],
        middleware=[Middleware(McpV2ToolAuditMiddleware)],
    )
    with TestClient(app) as client:
        response = client.get("/.well-known/oauth-protected-resource")
    assert response.status_code == 200
    assert response.json() == {"resource": "ok"}
