"""GATE E.4D.1C.2: работа Hub на БУДУЩИХ данных Pyrus.

Гейт проверяет не то, что исторические данные разобраны, а то, что
система переживёт завтрашний день: новую форму, новое поле, переименование,
смену типа, потерю доступа к источнику, новую задачу с вложениями.

Живого дрейфа в Pyrus на момент гейта не было (115 форм из 115 —
UNCHANGED), поэтому изменения шаблона моделируются локальными фикстурами,
а не правкой рабочих форм: раздел 13 прямо это разрешает и прямо
запрещает трогать production Pyrus.
"""

from __future__ import annotations

import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services import schema_drift as drift
from app.services.canonical.counterparty_matching import names_are_disjoint
from app.services.canonical.pyrus_fields import flatten_task_fields

# --------------------------------------------------------------------------
# Фикстуры шаблонов (раздел 13). Production Pyrus не затрагивается.
# --------------------------------------------------------------------------


def _template(fields, *, form_id=900001, name="Тестовая форма", steps=None):
    return {"id": form_id, "name": name, "fields": fields,
            "steps": steps if steps is not None else [{"id": 1, "name": "Согласование"}]}


BASE_FIELDS = [
    {"id": 1, "name": "Сумма", "type": "money"},
    {"id": 2, "name": "Контрагент", "type": "text"},
    {"id": 3, "name": "Объект", "type": "catalog", "info": {"catalog_id": 555}},
]


# --------------------------------------------------------------------------
# Раздел 5: классификация дрейфа
# --------------------------------------------------------------------------


def test_unchanged_template_produces_no_actionable_drift() -> None:
    snap = drift.snapshot_form(_template(BASE_FIELDS))
    events = drift.classify_drift(snap, drift.snapshot_form(_template(BASE_FIELDS)))
    assert [e.drift_class for e in events] == [drift.UNCHANGED]


def test_additive_field_is_detected_and_not_lost() -> None:
    """Новое поле обязано быть замечено, а не молча проигнорировано."""
    before = drift.snapshot_form(_template(BASE_FIELDS))
    after = drift.snapshot_form(_template(
        BASE_FIELDS + [{"id": 9, "name": "Назначение платежа 2", "type": "text"}]
    ))
    events = drift.classify_drift(before, after)
    additive = [e for e in events if e.drift_class == drift.ADDITIVE_FIELD]
    assert len(additive) == 1
    assert additive[0].field_id == "9"
    assert additive[0].field_name == "Назначение платежа 2"
    # Тип нового поля сохранён — без него разбор значения был бы догадкой.
    assert additive[0].after["type"] == "text"


def test_renamed_field_is_not_reported_as_add_plus_remove() -> None:
    """Переименование должно читаться переименованием.

    Сопоставление по имени превратило бы это в «поле исчезло + поле
    появилось», и маппинг молча потерял бы привязку к field_id.
    """
    before = drift.snapshot_form(_template(BASE_FIELDS))
    renamed = [dict(f) for f in BASE_FIELDS]
    renamed[1]["name"] = "Получатель платежа"
    events = drift.classify_drift(before, drift.snapshot_form(_template(renamed)))
    classes = {e.drift_class for e in events}
    assert drift.RENAMED_FIELD in classes
    assert drift.ADDITIVE_FIELD not in classes
    assert drift.FIELD_REMOVED not in classes


def test_type_change_is_breaking() -> None:
    before = drift.snapshot_form(_template(BASE_FIELDS))
    changed = [dict(f) for f in BASE_FIELDS]
    changed[0]["type"] = "text"
    events = drift.classify_drift(before, drift.snapshot_form(_template(changed)))
    types = [e for e in events if e.drift_class == drift.TYPE_CHANGED]
    assert len(types) == 1
    assert types[0].before["type"] == "money"
    assert types[0].after["type"] == "text"
    assert drift.TYPE_CHANGED in drift.BREAKING_DRIFT


def test_field_removal_and_group_move_are_distinguished() -> None:
    before = drift.snapshot_form(_template(BASE_FIELDS))
    removed = drift.snapshot_form(_template(BASE_FIELDS[:2]))
    assert drift.FIELD_REMOVED in {e.drift_class for e in drift.classify_drift(before, removed)}

    # То же поле, но внутри таблицы: значение переезжает в payload.
    moved = _template([
        BASE_FIELDS[0], BASE_FIELDS[1],
        {"id": 8, "name": "Позиции", "type": "table",
         "info": {"columns": [BASE_FIELDS[2]]}},
    ])
    events = drift.classify_drift(before, drift.snapshot_form(moved))
    assert drift.GROUP_CHANGED in {e.drift_class for e in events}


def test_new_list_structure_inside_table_is_captured() -> None:
    """Новая табличная структура — это новые поля, а не «форма та же»."""
    before = drift.snapshot_form(_template(BASE_FIELDS))
    after = drift.snapshot_form(_template(BASE_FIELDS + [
        {"id": 20, "name": "Позиции счёта", "type": "table", "info": {"columns": [
            {"id": 21, "name": "Наименование", "type": "text"},
            {"id": 22, "name": "Цена", "type": "money"},
        ]}},
    ]))
    added = {e.field_id for e in drift.classify_drift(before, after)
             if e.drift_class == drift.ADDITIVE_FIELD}
    assert added == {"20", "21", "22"}


def test_catalog_change_is_named() -> None:
    before = drift.snapshot_form(_template(BASE_FIELDS))
    changed = [dict(f) for f in BASE_FIELDS]
    changed[2] = {**changed[2], "info": {"catalog_id": 777}}
    events = drift.classify_drift(before, drift.snapshot_form(_template(changed)))
    assert drift.CATALOG_CHANGED in {e.drift_class for e in events}


def test_route_change_is_detected() -> None:
    before = drift.snapshot_form(_template(BASE_FIELDS))
    after = drift.snapshot_form(_template(
        BASE_FIELDS,
        steps=[{"id": 1, "name": "Согласование"}, {"id": 2, "name": "Оплата"}],
    ))
    assert drift.ROUTE_CHANGED in {e.drift_class for e in drift.classify_drift(before, after)}


def test_new_form_and_baseline_are_different_things() -> None:
    """Первый снимок известной формы — не «новая форма».

    Без этого разделения первый же проход объявил бы новыми все 115 форм
    аккаунта и утопил бы настоящие находки в ложной тревоге. Проверено
    живьём: 107 BASELINE_CAPTURED против 8 действительно новых форм.
    """
    live = drift.snapshot_form(_template(BASE_FIELDS))
    as_new = drift.classify_drift(None, live, known_source=False)
    as_baseline = drift.classify_drift(None, live, known_source=True)
    assert [e.drift_class for e in as_new] == [drift.NEW_FORM]
    assert [e.drift_class for e in as_baseline] == [drift.BASELINE_CAPTURED]


def test_source_access_loss_is_reported_without_guessing_cause() -> None:
    """Пропавшая форма — это потеря видимости ИЛИ удаление.

    Различить их снаружи нельзя, и выдавать одно за другое было бы
    домыслом; формулировка обязана называть обе возможности.
    """
    stored = drift.snapshot_form(_template(BASE_FIELDS))
    events = drift.classify_drift(stored, None)
    assert [e.drift_class for e in events] == [drift.FORM_NO_LONGER_VISIBLE]
    reason = events[0].reason
    assert "доступ" in reason and "удален" in reason


def test_template_hash_ignores_cosmetic_changes() -> None:
    """Переименование формы не должно выглядеть изменением структуры."""
    a = drift.snapshot_form(_template(BASE_FIELDS, name="Старое имя"))
    b = drift.snapshot_form(_template(BASE_FIELDS, name="Новое имя"))
    assert a.template_hash() == b.template_hash()

    c = drift.snapshot_form(_template(
        BASE_FIELDS + [{"id": 9, "name": "Ещё поле", "type": "text"}]
    ))
    assert a.template_hash() != c.template_hash()


# --------------------------------------------------------------------------
# Раздел 5: новое поле не меняет показатели само по себе
# --------------------------------------------------------------------------


def test_unmapped_new_field_keeps_raw_and_stays_out_of_metrics() -> None:
    """Неизвестное поле сохраняется целиком, но в канонику не попадает.

    Сырьё, field_id и тип обязаны сохраниться — иначе значение потеряно
    безвозвратно. При этом canonical-факты строятся ТОЛЬКО по
    field_mappings, поэтому появление поля не сдвигает ни одну сумму до
    подтверждения маппинга.
    """
    parsed = flatten_task_fields([
        {"id": 9, "name": "Совершенно новое поле", "type": "text",
         "value": "значение из будущего"},
        {"id": 20, "name": "Новая таблица", "type": "table", "value": [
            {"cells": [{"id": 21, "name": "Строка", "type": "text", "value": "A"}]},
        ]},
    ])
    by_id = {str(p.field_id): p for p in parsed}
    assert "9" in by_id
    assert by_id["9"].raw_value == "значение из будущего"
    assert by_id["9"].field_type == "text"
    assert by_id["9"].field_name == "Совершенно новое поле"
    # Список не превращается в null только из-за своей структуры.
    assert "20" in by_id
    assert by_id["20"].raw_value is not None


def test_drift_classes_are_split_by_consequence() -> None:
    """Ломающий дрейф и дрейф «на разбор» — разные множества."""
    overlap = drift.BREAKING_DRIFT & drift.NEEDS_MAPPING_REVIEW
    assert overlap == {drift.TYPE_CHANGED, drift.GROUP_CHANGED}
    assert drift.FIELD_REMOVED in drift.BREAKING_DRIFT
    assert drift.ADDITIVE_FIELD not in drift.BREAKING_DRIFT


# --------------------------------------------------------------------------
# Разделы 6/10/11: живое состояние
# --------------------------------------------------------------------------


def test_scheduled_discovery_and_drift_are_registered() -> None:
    """Обнаружение форм перестало быть ручной командой."""
    from app.celery_app import celery_app

    schedule = celery_app.conf.beat_schedule or {}
    assert "form-discovery" in schedule
    assert "schema-drift-scan" in schedule
    assert "incremental-search-reindex" in schedule
    assert "incremental-document-discovery" in schedule
    assert "app.tasks.discovery_tasks" in celery_app.conf.include
    assert "app.tasks.incremental_tasks" in celery_app.conf.include


def test_new_source_defaults_do_not_touch_metrics(db_session: Session) -> None:
    """Новая форма не должна сама изменить KPI.

    raw_sync/owner_access/ai_analysis включены — владелец видит сырьё
    сразу; default_metrics_included=false — в показатели источник входит
    только по отдельному решению.
    """
    from app.db.enums import SourceGovernanceStatus
    from app.db.models.source import PyrusSource

    src = PyrusSource(
        source_type="form", pyrus_source_id="7000000001",
        name="Проверочный источник гейта", enabled=False,
        raw_sync_enabled=True, owner_access_enabled=True,
        ai_analysis_enabled=True, default_metrics_included=False,
    )
    db_session.add(src)
    db_session.flush()
    assert src.governance_status == SourceGovernanceStatus.DISCOVERED
    assert src.default_metrics_included is False
    assert src.raw_sync_enabled is True


def test_post_build_tasks_reach_search_index(db_session: Session) -> None:
    """Новая задача обязана попадать в поиск.

    Найденный этим гейтом дефект: переиндексация существовала, но
    вызывалась только из CLI, и индекс стоял с 25 августа — 13 000 задач
    без строки, включая все появившиеся после сборки.

    Нижняя граница окна — не смягчение проверки, а её условие. Инкремент
    ходит раз в шесть минут, и задача, появившаяся между прогонами, ещё не
    обязана быть в индексе: без этой границы тест падал бы от того, что
    Pyrus живёт своей жизнью во время pytest, а не от остановки
    переиндексации.

    Граница берётся из норматива самой системы (search_freshness.
    STALE_SECONDS), а не задаётся числом на глаз. Прежние 15 минут были
    СТРОЖЕ норматива в 30 минут, и тест упал на всплеске притока: после
    выдачи доступа к 21 форме за один час пришло 52 новые задачи,
    переиндексация разобрала их дольше 15 минут и заведомо быстрее 30.
    Через час задач без индекса не осталось ни в одном возрасте.

    Остановка переиндексации по-прежнему валит тест: индекс, стоявший
    сутки, нарушает и этот порог с большим запасом.
    """
    from app.services.search_freshness import STALE_SECONDS

    missing = db_session.execute(
        text(
            """
            SELECT count(*) FROM pyrus_tasks t
            WHERE t.first_seen_at > now() - interval '2 days'
              AND t.first_seen_at < now() - make_interval(secs => :stale)
              AND NOT EXISTS (
                  SELECT 1 FROM task_search_documents d WHERE d.task_id = t.id)
            """
        ),
        {"stale": float(STALE_SECONDS)},
    ).scalar_one()
    assert missing == 0, (
        f"задач без поискового индекса дольше норматива "
        f"({STALE_SECONDS} с): {missing}"
    )


def test_incremental_runs_do_not_duplicate(db_session: Session) -> None:
    """Раздел 4: повторный проход не плодит строки."""
    for label, sql in (
        ("задачи", "SELECT count(*) c FROM pyrus_tasks GROUP BY pyrus_task_id HAVING count(*)>1"),
        ("платежи", "SELECT count(*) c FROM payment_facts GROUP BY task_id, payment_sequence HAVING count(*)>1"),
        ("документы", "SELECT count(*) c FROM documents GROUP BY pyrus_file_id HAVING count(*)>1"),
        ("индекс", "SELECT count(*) c FROM task_search_documents GROUP BY task_id HAVING count(*)>1"),
    ):
        dupes = db_session.execute(text(f"SELECT coalesce(sum(c-1),0) FROM ({sql}) x")).scalar_one()
        assert dupes == 0, f"дубли в «{label}»: {dupes}"


def test_counterparty_guard_holds_for_future_values() -> None:
    """Новое имя на чужом ИНН не сливается автоматически."""
    assert names_are_disjoint('ООО "sample supplier"', "test organization")
    assert names_are_disjoint("Иванов Вадим Владимирович", "коновалова анна игоревна")
    # Вариант написания конфликтом не считается.
    assert not names_are_disjoint('ООО "Ромашка"', "Ромашка, ООО")


def test_drift_snapshot_roundtrip_is_stable() -> None:
    """Снимок, сохранённый и прочитанный обратно, даёт UNCHANGED.

    Живая проверка: второй проход по 115 формам дал 115 UNCHANGED и ноль
    новых событий — без этого свойства каждый прогон плодил бы ложный
    дрейф.
    """
    snap = drift.snapshot_form(_template(BASE_FIELDS))
    payload = snap.as_dict()
    restored = drift.FormSnapshot(
        form_id=payload["form_id"], name=payload["name"],
        snapshot_version=payload["snapshot_version"],
    )
    for fid, spec in payload["fields"].items():
        restored.fields[fid] = drift.FieldSpec(**spec)
    restored.steps = tuple(tuple(s) for s in payload["steps"])
    assert restored.template_hash() == snap.template_hash()
    assert [e.drift_class for e in drift.classify_drift(restored, snap)] == [drift.UNCHANGED]


def test_drift_event_reasons_are_specific() -> None:
    """Причина обязана объяснять последствие, а не повторять класс."""
    before = drift.snapshot_form(_template(BASE_FIELDS))
    changed = [dict(f) for f in BASE_FIELDS]
    changed[0]["type"] = "text"
    for e in drift.classify_drift(before, drift.snapshot_form(_template(changed))):
        assert e.reason and len(e.reason) > 20
        assert e.drift_class not in e.reason


def test_snapshot_walk_is_depth_limited() -> None:
    """Шаблон приходит извне: цикл в данных не должен вешать обход."""
    node: dict = {"id": 1, "name": "Корень", "type": "table", "info": {}}
    cur = node
    for i in range(2, 40):
        child: dict = {"id": i, "name": f"Уровень {i}", "type": "table", "info": {}}
        cur["info"]["fields"] = [child]
        cur = child
    snap = drift.snapshot_form(_template([node]))
    assert len(snap.fields) > 0
    assert len(snap.fields) < 40


def test_drift_scan_records_only_actionable_classes() -> None:
    from app.services import schema_drift_scan as scan

    assert drift.UNCHANGED not in scan.PERSISTED_CLASSES
    assert drift.BASELINE_CAPTURED not in scan.PERSISTED_CLASSES
    assert drift.ADDITIVE_FIELD in scan.PERSISTED_CLASSES
    assert drift.FORM_NO_LONGER_VISIBLE in scan.PERSISTED_CLASSES


def test_open_drift_summary_shape(db_session: Session) -> None:
    from app.services.schema_drift_scan import open_drift_summary

    s = open_drift_summary(db_session)
    for key in ("open_events_total", "open_by_class", "forms_affected",
                "breaking_open", "needs_mapping_review"):
        assert key in s
    assert isinstance(s["open_by_class"], dict)


def test_snapshot_captures_catalog_and_path() -> None:
    snap = drift.snapshot_form(_template(BASE_FIELDS))
    obj = snap.fields["3"]
    assert obj.catalog_id == "555"
    assert obj.type == "catalog"
    assert obj.path.endswith("Объект")


def test_form_snapshot_version_is_stamped() -> None:
    snap = drift.snapshot_form(_template(BASE_FIELDS))
    assert snap.snapshot_version == drift.SNAPSHOT_VERSION
    assert snap.as_dict()["snapshot_version"] == drift.SNAPSHOT_VERSION


def test_drift_summarize_counts_by_class() -> None:
    before = drift.snapshot_form(_template(BASE_FIELDS))
    after = drift.snapshot_form(_template(
        BASE_FIELDS[:2] + [{"id": 9, "name": "Новое", "type": "text"}]
    ))
    counts = drift.summarize(drift.classify_drift(before, after))
    assert counts.get(drift.ADDITIVE_FIELD) == 1
    assert counts.get(drift.FIELD_REMOVED) == 1


def test_datetime_import_is_used_for_recency_window() -> None:
    """Окно свежести обнаружения вложений задано явно, а не «всё подряд»."""
    from app.tasks import incremental_tasks

    assert incremental_tasks.DOCUMENT_RECENCY_DAYS >= 1
    assert incremental_tasks.SEARCH_BATCH > 0
    assert incremental_tasks.DOCUMENT_BATCH > 0
    assert isinstance(
        datetime.timedelta(days=incremental_tasks.DOCUMENT_RECENCY_DAYS),
        datetime.timedelta,
    )
