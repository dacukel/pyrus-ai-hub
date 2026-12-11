"""GATE E.4D.1C.2, раздел 5: обнаружение дрейфа шаблонов Pyrus.

ЗАЧЕМ. Hub разбирает задачи по field_mappings, снятым в момент разметки
источника. Пока форма не менялась, это верно. Но форму в Pyrus правят
люди: добавляют поле, переименовывают, меняют тип, переносят в таблицу,
перестраивают маршрут. До сих пор такое изменение было видно только как
строчка в логе `pyrus_source_structure_changed` — то есть фактически
невидимо: никто не узнает, что у формы появилось поле «Назначение
платежа 2», пока владелец не заметит пустую колонку в выгрузке.

ЧТО ЗДЕСЬ ЕСТЬ. Снимок шаблона (поля с их путями, типами и ссылками на
справочники плюс структура маршрута) и классификация расхождений между
двумя снимками. Ничего не чинится автоматически: событие дрейфа — это
приглашение человеку проверить маппинг, а не разрешение менять
канонические данные.

ПОЧЕМУ МЕТРИКИ НЕ МЕНЯЮТСЯ САМИ. Новое поле попадает в сырьё и в
типизированный разбор (raw_value, field_id и тип сохраняются), но в
canonical-факты — только через field_mappings. Значит появление поля не
может само по себе сдвинуть ни одну сумму: до подтверждения маппинга
показатели остаются прежними. Это свойство проверяется тестом, а не
обещанием.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

# --- классы дрейфа ---------------------------------------------------------

UNCHANGED = "UNCHANGED"
ADDITIVE_FIELD = "ADDITIVE_FIELD"
RENAMED_FIELD = "RENAMED_FIELD"
TYPE_CHANGED = "TYPE_CHANGED"
FIELD_REMOVED = "FIELD_REMOVED"
GROUP_CHANGED = "GROUP_CHANGED"
CATALOG_CHANGED = "CATALOG_CHANGED"
ROUTE_CHANGED = "ROUTE_CHANGED"
NEW_FORM = "NEW_FORM"
FORM_NO_LONGER_VISIBLE = "FORM_NO_LONGER_VISIBLE"
#: Первый снимок формы, которая Hub давно известна. Это НЕ новая форма:
#: без такого разделения первый же проход объявил бы новыми все формы
#: аккаунта разом и утопил бы настоящие находки в ложной тревоге.
BASELINE_CAPTURED = "BASELINE_CAPTURED"

ALL_DRIFT_CLASSES = (
    UNCHANGED, ADDITIVE_FIELD, RENAMED_FIELD, TYPE_CHANGED, FIELD_REMOVED,
    GROUP_CHANGED, CATALOG_CHANGED, ROUTE_CHANGED, NEW_FORM,
    FORM_NO_LONGER_VISIBLE, BASELINE_CAPTURED,
)

#: Классы, при которых существующий разбор данных ломается молча —
#: старый маппинг продолжает «работать», но указывает не туда.
BREAKING_DRIFT = frozenset({TYPE_CHANGED, FIELD_REMOVED, GROUP_CHANGED})

#: Классы, требующие решения человека до включения в метрики.
NEEDS_MAPPING_REVIEW = frozenset({
    ADDITIVE_FIELD, RENAMED_FIELD, TYPE_CHANGED, GROUP_CHANGED,
    CATALOG_CHANGED, NEW_FORM,
})

SNAPSHOT_VERSION = "gate_e4d1c2_form_snapshot_v1"


@dataclass(frozen=True)
class FieldSpec:
    """Поле шаблона в том виде, в каком оно влияет на разбор задачи."""

    field_id: str
    name: str | None
    type: str | None
    path: str
    catalog_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "field_id": self.field_id, "name": self.name, "type": self.type,
            "path": self.path, "catalog_id": self.catalog_id,
        }


@dataclass
class FormSnapshot:
    """Нормализованный шаблон формы."""

    form_id: str
    name: str | None
    fields: dict[str, FieldSpec] = field(default_factory=dict)
    steps: tuple[tuple[Any, ...], ...] = ()
    snapshot_version: str = SNAPSHOT_VERSION

    def as_dict(self) -> dict[str, Any]:
        return {
            "form_id": self.form_id,
            "name": self.name,
            "snapshot_version": self.snapshot_version,
            "fields": {k: v.as_dict() for k, v in sorted(self.fields.items())},
            "steps": [list(s) for s in self.steps],
        }

    def template_hash(self) -> str:
        """Хэш по СТРУКТУРЕ, а не по всему ответу API.

        Имя формы и порядок ключей в JSON меняются без последствий для
        разбора; в хэш входит только то, от чего разбор зависит.
        """
        payload = {
            "fields": {k: v.as_dict() for k, v in sorted(self.fields.items())},
            "steps": [list(s) for s in self.steps],
        }
        blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _walk_fields(
    items: Any, snapshot: FormSnapshot, path: str = "", depth: int = 0
) -> None:
    """Обход шаблона, включая группы, таблицы и вложенные формы.

    Глубина ограничена: шаблон приходит из внешней системы, и цикл в
    данных не должен превращаться в бесконечную рекурсию.
    """
    if depth > 12 or not isinstance(items, list):
        return
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        if raw_id is None:
            continue
        fid = str(raw_id)
        name = item.get("name")
        ftype = item.get("type")
        here = f"{path}/{name or fid}"
        raw_info = item.get("info")
        info: dict[str, Any] = raw_info if isinstance(raw_info, dict) else {}
        catalog_id = info.get("catalog_id")
        snapshot.fields[fid] = FieldSpec(
            field_id=fid,
            name=str(name) if name is not None else None,
            type=str(ftype) if ftype is not None else None,
            path=here,
            catalog_id=str(catalog_id) if catalog_id is not None else None,
        )
        # Дочерние поля лежат в info.fields (группы/таблицы шаблона) и
        # в info.columns (колонки таблицы).
        for key in ("fields", "columns"):
            child = info.get(key)
            if isinstance(child, list):
                _walk_fields(child, snapshot, here, depth + 1)


def snapshot_form(template: dict[str, Any]) -> FormSnapshot:
    """Строит снимок из ответа GET /forms/{id}."""
    form_id = str(template.get("id", ""))
    snap = FormSnapshot(form_id=form_id, name=template.get("name"))
    _walk_fields(template.get("fields"), snap)

    steps: list[tuple[Any, ...]] = []
    raw_steps = template.get("steps")
    if isinstance(raw_steps, list):
        for s in raw_steps:
            if isinstance(s, dict):
                steps.append((str(s.get("id", "")), str(s.get("name", ""))))
            else:
                steps.append((str(s), ""))
    elif isinstance(raw_steps, dict):
        for k, v in sorted(raw_steps.items()):
            steps.append((str(k), str(v)))
    snap.steps = tuple(steps)
    return snap


@dataclass
class DriftEvent:
    """Одно расхождение между сохранённым и живым шаблоном."""

    form_id: str
    drift_class: str
    field_id: str | None = None
    field_name: str | None = None
    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "form_id": self.form_id, "drift_class": self.drift_class,
            "field_id": self.field_id, "field_name": self.field_name,
            "before": self.before, "after": self.after, "reason": self.reason,
        }


def classify_drift(
    before: FormSnapshot | None,
    after: FormSnapshot | None,
    *,
    known_source: bool = False,
) -> list[DriftEvent]:
    """Сравнивает два снимка и называет каждое расхождение.

    Поля сопоставляются по field_id, а не по имени: переименование должно
    читаться как переименование, а не как «одно поле исчезло, другое
    появилось» — иначе маппинг молча потеряет привязку.
    """
    if before is None and after is None:
        return []
    if before is None and after is not None:
        if known_source:
            return [DriftEvent(
                form_id=after.form_id, drift_class=BASELINE_CAPTURED,
                after={"name": after.name, "fields": len(after.fields)},
                reason=("снят первый снимок шаблона уже известной формы; "
                        "сравнивать пока не с чем"),
            )]
        return [DriftEvent(
            form_id=after.form_id, drift_class=NEW_FORM,
            after={"name": after.name, "fields": len(after.fields)},
            reason="форма видна в Pyrus, но в Hub её ещё не было",
        )]
    if after is None and before is not None:
        return [DriftEvent(
            form_id=before.form_id, drift_class=FORM_NO_LONGER_VISIBLE,
            before={"name": before.name, "fields": len(before.fields)},
            reason=("форма есть в Hub, но не видна текущей учётной записи "
                    "Pyrus — это может быть и потеря доступа, и удаление"),
        )]

    assert before is not None and after is not None
    events: list[DriftEvent] = []

    for fid in sorted(set(after.fields) - set(before.fields)):
        f = after.fields[fid]
        events.append(DriftEvent(
            form_id=after.form_id, drift_class=ADDITIVE_FIELD,
            field_id=fid, field_name=f.name, after=f.as_dict(),
            reason=("в форме появилось поле; сырьё и тип сохраняются, "
                    "в canonical-факты не попадёт до разметки"),
        ))

    for fid in sorted(set(before.fields) - set(after.fields)):
        f = before.fields[fid]
        events.append(DriftEvent(
            form_id=before.form_id, drift_class=FIELD_REMOVED,
            field_id=fid, field_name=f.name, before=f.as_dict(),
            reason="поле исчезло из шаблона; маппинг на него больше не сработает",
        ))

    for fid in sorted(set(before.fields) & set(after.fields)):
        b, a = before.fields[fid], after.fields[fid]
        if b.type != a.type:
            events.append(DriftEvent(
                form_id=after.form_id, drift_class=TYPE_CHANGED,
                field_id=fid, field_name=a.name,
                before=b.as_dict(), after=a.as_dict(),
                reason=(f"тип поля изменился {b.type!r} -> {a.type!r}; "
                        "прежний разбор значения может быть неверен"),
            ))
        if b.name != a.name:
            events.append(DriftEvent(
                form_id=after.form_id, drift_class=RENAMED_FIELD,
                field_id=fid, field_name=a.name,
                before=b.as_dict(), after=a.as_dict(),
                reason=(f"поле переименовано {b.name!r} -> {a.name!r}; "
                        "привязка по id сохранена, но подписи устарели"),
            ))
        if b.path != a.path:
            events.append(DriftEvent(
                form_id=after.form_id, drift_class=GROUP_CHANGED,
                field_id=fid, field_name=a.name,
                before=b.as_dict(), after=a.as_dict(),
                reason=(f"поле перемещено {b.path!r} -> {a.path!r}; "
                        "изменилось место значения в payload задачи"),
            ))
        if b.catalog_id != a.catalog_id:
            events.append(DriftEvent(
                form_id=after.form_id, drift_class=CATALOG_CHANGED,
                field_id=fid, field_name=a.name,
                before=b.as_dict(), after=a.as_dict(),
                reason=(f"поле смотрит на другой справочник "
                        f"{b.catalog_id!r} -> {a.catalog_id!r}"),
            ))

    if before.steps != after.steps:
        events.append(DriftEvent(
            form_id=after.form_id, drift_class=ROUTE_CHANGED,
            before={"steps": [list(s) for s in before.steps]},
            after={"steps": [list(s) for s in after.steps]},
            reason=("маршрут согласования изменился; номера шагов в "
                    "исторических задачах означают не то же самое"),
        ))

    if not events:
        events.append(DriftEvent(
            form_id=after.form_id, drift_class=UNCHANGED,
            reason="структура шаблона совпадает с сохранённой",
        ))
    return events


def summarize(events: list[DriftEvent]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for e in events:
        counts[e.drift_class] = counts.get(e.drift_class, 0) + 1
    return counts
