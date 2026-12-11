"""Этап G3, раздел G3B-6: детерминированное определение канонических
финансовых полей по реальному шаблону формы Pyrus (GET /forms/{id}).

Полностью локально — без OpenAI/LLM (раздел G3B-6: "не вычисляй суммы через
LLM", "не выдумывай отсутствующие значения"). Сопоставление — по имени и
типу поля; ничего не придумывается для полей, которых нет в реальном
шаблоне формы.

pyrus_is_closed/pyrus_is_archived/pyrus_current_step/pyrus_due_date/
pyrus_overdue/pyrus_close_date/business_status сюда НЕ входят — это
атрибуты уровня задачи, не поля формы, покрыты app/services/task_status.py.
"""

import dataclasses
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.field_mapping import FieldMapping

_PATTERNS: list[tuple[str, re.Pattern[str], tuple[str, ...]]] = [
    # GATE D.3, разделы 4/5 + бизнес-правило 3: юрлицо-ПЛАТЕЛЬЩИК — отдельная
    # сущность от «нашего» юрлица, и по уже оплаченным задачам оно надёжнее,
    # потому что казначей правит его перед оплатой. Живой обход шаблонов
    # показал, что плательщик есть практически в каждой финансовой форме, но
    # под разными именами: «Юр. лицо плательщик» (700008/700009/700010/
    # 700011/700012), «Юр. лица плательщики» (700013/700002), «ЮЛ
    # Плательщик» (700014/700015), «1. Юр лицо -плательщик» (700016),
    # «Налогоплательщик» (700005). Прежний паттерн `юр\.?\s*лицо` не ловил
    # ни множественное число «лица», ни аббревиатуру «ЮЛ».
    #
    # Стоит РАНЬШЕ legal_entity: «Юр. лицо плательщик» содержит «юр. лицо»,
    # и при обратном порядке плательщик молча попадал бы в legal_entity.
    (
        "payer_legal_entity",
        re.compile(r"(?:юр\.?\s*лиц[оа]|\bюл\b)[\s\-]*плательщик|налогоплательщик", re.IGNORECASE),
        (),
    ),
    ("legal_entity", re.compile(r"юр\.?\s*лиц[оа]|\bюл\b", re.IGNORECASE), ()),
    ("department", re.compile(r"подразделен|отдел\b|цфо", re.IGNORECASE), ()),
    ("counterparty_inn", re.compile(r"инн", re.IGNORECASE), ()),
    ("counterparty_kpp", re.compile(r"кпп", re.IGNORECASE), ()),
    ("counterparty_ogrn", re.compile(r"огрн", re.IGNORECASE), ()),
    ("counterparty", re.compile(r"контрагент|поставщик|подрядчик", re.IGNORECASE), ()),
    ("document_number", re.compile(r"№\s*догов|номер\s*(счет|договор|документ)", re.IGNORECASE), ()),
    ("document_date", re.compile(r"дата\s*(счет|договор|создания|документа)", re.IGNORECASE), ("date", "due_date_time")),
    # GATE D.3, разделы 2/5: живой обход шаблонов 12 финансовых форм
    # (2026-08-26) показал единое соглашение — у каждой формы есть
    # title-секция «Данные оплаты» ровно с тремя полями: «Дата платежа»
    # (date), «Номер платежного поручения» (text/number), «Платежка»
    # (file). Это блок казначея, заполняемый ПОСЛЕ оплаты, и именно он
    # описан бизнес-правилом 14 как надёжный признак подтверждения.
    #
    # Формы последовательно РАЗДЕЛЯЮТ срок и факт: 700008 содержит и
    # «Дата до которой необходимо оплатить», и «Дата платежа»; 700002 —
    # «Срок оплаты по ....», «ПЛАНОВАЯ ДАТА ОПЛАТЫ СТАВИТ КАЗНАЧЕЙ» и
    # «Дата платежа». Поэтому «Дата платежа» — это дата ФАКТА оплаты, а
    # подсказка «До какого срока надо оплатить» у поля 17 формы 700006 —
    # единичная ошибка копирования, а не смысл поля.
    #
    # Порядок важен (первое совпадение выигрывает): плановая дата и срок
    # проверяются РАНЬШЕ факта, иначе «плановая дата оплаты» попала бы в
    # payment_date и произвела бы ложное «оплачено» — прямое нарушение
    # правил 10-13 («closed/approved не означает paid»).
    # Сверка с переданным справочником tenant field reference (external reporting system):
    # 12 из 15 его syntheticов уже покрывались текущим движком, а эти два —
    # нет. «Назначение платежа» присутствует в КАЖДОЙ финансовой форме
    # (часто с кодом u_InvoiceDescription), «Объекты» — в формах с
    # привязкой к площадке. Проверяются раньше payment_order_number,
    # потому что оба конкретнее и не пересекаются с ним.
    ("payment_purpose", re.compile(r"назначен\w*\s*платеж", re.IGNORECASE), ()),
    # GATE E.3: добавлено «выбор гурмании» по прямому доказательству, а не
    # по догадке. Живой разбор формы 700001 (12 047 задач, крупнейший
    # источник платежей): поле id=35 «Выбор Гурмании», тип multiple_choice,
    # значения вида «test organization_ОБЩИЕ», «test organization_площадка А» — это площадка.
    # Подтверждение независимое: VBA-макрос той самой выгрузки в ветке
    # формы 700002 (v2.1) читает объект как MapCat("выбор объекта"), а
    # если пусто — MapChoice("выбор гурмании"), то есть казначейство само
    # считает эти два поля одним понятием.
    #
    # До исправления site_object отсутствовал у 2 734 строк из 5 888 в
    # золотой сверке — почти половина колонки «Объект».
    ("site_object", re.compile(r"^\s*объект\w*\s*$|выбор\s*объект|выбор\s*гурмани", re.IGNORECASE), ()),
    ("payment_order_number", re.compile(r"номер\s*платежн\w*\s*поручен|№\s*п/?п\b", re.IGNORECASE), ()),
    ("planned_payment_date", re.compile(r"планов\w*\s*дата\s*оплат", re.IGNORECASE), ("date", "due_date_time")),
    (
        "payment_due_date",
        re.compile(
            r"срок\s*оплат|дата\s*оплаты\s*до|дата\s*до\s*котор\w*\s*необходимо\s*оплат",
            re.IGNORECASE,
        ),
        ("date", "due_date_time"),
    ),
    ("payment_date", re.compile(r"дата\s*платеж|дата\s*оплаты\b(?!\s*до)", re.IGNORECASE), ("date", "due_date_time")),
    # GATE D: живой найденный баг — форма 700006 имеет ДВА поля с "НДС" в
    # названии: "Ставка НДС" (multiple_choice, напр. "Без НДС"/"20%") и
    # "Сумма НДС" (money) — единый паттерн "vat" сваливал оба под один
    # canonical_field, и extraction.py брал только ПЕРВОЕ по порядку в
    # payload значение (ставку, не денежную сумму), молча теряя реальную
    # сумму НДС. allowed_types разделяет их на vat_amount/vat_rate.
    ("vat_amount", re.compile(r"\bндс\b", re.IGNORECASE), ("money",)),
    ("vat_rate", re.compile(r"\bндс\b", re.IGNORECASE), ("multiple_choice", "text")),
    # «Статьи платежей test organization 2026» (формы 700005/700002) — та же
    # смысловая роль, что «Статья расходов», но прежний паттерн требовал
    # единственное число и слово «расход».
    ("budget_item", re.compile(r"стать[яи]\s*(?:расход|платеж)", re.IGNORECASE), ()),
    ("cost_center", re.compile(r"цфо|центр\s*затрат", re.IGNORECASE), ()),
    ("contract_reference", re.compile(r"ссылка\s*на\s*(задачу\s*)?(с\s*)?основн\w*\s*договор|№\s*договора", re.IGNORECASE), ()),
    ("requester", re.compile(r"инициатор|заявитель", re.IGNORECASE), ()),
    ("responsible", re.compile(r"ответственн", re.IGNORECASE), ()),
    ("outstanding_amount", re.compile(r"остаток\s*задолженност|непогашенн", re.IGNORECASE), ()),
    ("paid_amount", re.compile(r"оплачен\w*\s*сумм|сумма\s*оплат", re.IGNORECASE), ()),
]

# money-типа поле без более специфичного совпадения по имени -> amount
_AMOUNT_FALLBACK_TYPES = ("money",)
_CURRENCY_NAME_RE = re.compile(r"валют", re.IGNORECASE)


@dataclasses.dataclass
class DetectedFieldMapping:
    pyrus_field_id: int
    pyrus_field_name: str
    pyrus_field_type: str
    canonical_field: str
    transformation: str
    validation_rule: str | None
    catalog_ref_id: int | None = None
    money_currency: str | None = None


def detect_field_mappings(form_template: dict) -> list[DetectedFieldMapping]:
    """Раздел G3B-6: обходит РЕАЛЬНЫЙ шаблон формы (включая вложенные поля
    form_link) и сопоставляет только то, что действительно найдено."""
    results: list[DetectedFieldMapping] = []

    def _walk(fields: list) -> None:
        for f in fields or []:
            if not isinstance(f, dict):
                continue
            field_id = f.get("id")
            name = f.get("name") or ""
            ftype = f.get("type") or "unknown"
            info = f.get("info")
            if field_id is not None:
                canonical = _match(name, ftype)
                if canonical:
                    catalog_ref_id = None
                    money_currency = None
                    if isinstance(info, dict):
                        if ftype == "catalog":
                            catalog_ref_id = info.get("catalog_id")
                        if ftype == "money":
                            currency = info.get("currency")
                            money_currency = currency.upper() if isinstance(currency, str) else None
                    results.append(
                        DetectedFieldMapping(
                            pyrus_field_id=int(field_id),
                            pyrus_field_name=name,
                            pyrus_field_type=ftype,
                            canonical_field=canonical,
                            transformation="direct" if ftype != "money" else "money.amount",
                            validation_rule=_validation_rule(canonical, ftype),
                            catalog_ref_id=catalog_ref_id,
                            money_currency=money_currency,
                        )
                    )
            children = info.get("fields") if isinstance(info, dict) else None
            if isinstance(children, list):
                _walk(children)

    _walk(form_template.get("fields") or [])
    return results


_MAX_LABEL_LENGTH_FOR_NAME_MATCH = 80


def _match(name: str, ftype: str) -> str | None:
    # GATE C: живой найденный баг — поле source_id=99/field_id=125 ("В поле
    # 'Опишите ваш запрос' добавьте Обоснование выбора контрагента...",
    # инструктивный абзац, не лейбл) получило canonical_field=counterparty
    # только потому, что паттерн "контрагент" случайно встретился внутри
    # длинного текста-примера. Настоящий Pyrus field label — короткая фраза
    # (наблюдаемый максимум среди легитимных лейблов — десятки символов);
    # текст длиннее _MAX_LABEL_LENGTH_FOR_NAME_MATCH — это инструкция/
    # подсказка/текст согласия, а не название поля, и совпадение по regex
    # внутри него — случайность, не сигнал. Type-based fallback ниже
    # (author/person_responsible/money/catalog) не страдает от этой
    # проблемы и продолжает применяться независимо от длины name.
    if len(name) <= _MAX_LABEL_LENGTH_FOR_NAME_MATCH:
        for canonical, pattern, allowed_types in _PATTERNS:
            if allowed_types and ftype not in allowed_types:
                continue
            if pattern.search(name):
                return canonical
    if ftype in _AMOUNT_FALLBACK_TYPES:
        return "amount"
    if ftype == "catalog" and len(name) <= _MAX_LABEL_LENGTH_FOR_NAME_MATCH and _CURRENCY_NAME_RE.search(name):
        return "currency"
    # GATE C, раздел 6: "инициатор"/"ответственн" по названию покрывают
    # только явно так подписанные поля — реальные формы чаще называют
    # поле просто "Автор"/"Ответственный" без ключевых слов. Pyrus САМ
    # типизирует эти поля структурно (author = кто создал задачу,
    # person_responsible = явно поле "ответственный") — это надёжнее
    # догадки по названию, используем как fallback ПОСЛЕ regex, а не
    # вместо (явное совпадение по названию приоритетнее).
    if ftype == "author":
        return "requester"
    if ftype == "person_responsible":
        return "responsible"
    return None


def persist_field_mappings(
    db: Session, source_id: int, mappings: list[DetectedFieldMapping]
) -> int:
    """Идемпотентно: существующая запись (source_id, pyrus_field_id)
    обновляется, а не дублируется. review_status остаётся "auto_detected" —
    подтверждение человеком (review_status="confirmed") делается отдельно,
    не этой функцией.

    GATE C: живой найденный баг — поле, ранее ошибочно сматченное (напр.
    длинный инструктивный текст, до фикса _MAX_LABEL_LENGTH_FOR_NAME_MATCH),
    больше не входит в mappings при повторном запуске, но старая запись
    оставалась в БД навсегда (только insert/update, без cleanup) — при
    улучшении _match() старые ошибочные строки накапливались бы бессрочно.
    Удаляем auto_detected-записи этого source_id, отсутствующие в текущем
    результате — review_status="confirmed" (ручное подтверждение
    человеком) НИКОГДА не трогаем здесь."""
    saved = 0
    seen_field_ids: set[int] = set()
    for m in mappings:
        seen_field_ids.add(m.pyrus_field_id)
        existing = db.execute(
            select(FieldMapping).where(
                FieldMapping.source_id == source_id,
                FieldMapping.pyrus_field_id == m.pyrus_field_id,
            )
        ).scalar_one_or_none()
        if existing is None:
            db.add(
                FieldMapping(
                    source_id=source_id, pyrus_field_id=m.pyrus_field_id,
                    pyrus_field_name=m.pyrus_field_name, pyrus_field_type=m.pyrus_field_type,
                    canonical_field=m.canonical_field, transformation=m.transformation,
                    validation_rule=m.validation_rule, mapping_version=1,
                    review_status="auto_detected",
                    catalog_ref_id=m.catalog_ref_id, money_currency=m.money_currency,
                )
            )
        else:
            existing.pyrus_field_name = m.pyrus_field_name
            existing.pyrus_field_type = m.pyrus_field_type
            existing.canonical_field = m.canonical_field
            existing.transformation = m.transformation
            existing.validation_rule = m.validation_rule
            existing.catalog_ref_id = m.catalog_ref_id
            existing.money_currency = m.money_currency
        saved += 1

    stale_query = select(FieldMapping).where(
        FieldMapping.source_id == source_id,
        FieldMapping.review_status == "auto_detected",
    )
    if seen_field_ids:
        stale_query = stale_query.where(FieldMapping.pyrus_field_id.notin_(seen_field_ids))
    stale = db.execute(stale_query).scalars().all()
    for row in stale:
        db.delete(row)

    db.commit()
    return saved


def _validation_rule(canonical: str, ftype: str) -> str | None:
    if canonical == "counterparty_inn":
        return "len(value) in (10, 12) and value.isdigit()"
    if canonical == "counterparty_kpp":
        return "len(value) == 9 and value.isdigit()"
    if canonical == "counterparty_ogrn":
        return "len(value) in (13, 15) and value.isdigit()"
    if ftype == "money":
        return "value.amount is not None and value.amount >= 0"
    return None
