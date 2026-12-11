"""GATE E.3: регрессы, найденные золотой сверкой всей XLSM-книги.

Книга на 5888 строк / 4725 уникальных задач вскрыла три дефекта, которые
узкая проверка одного контрагента показать не могла. Здесь закреплён
каждый — на уровне функции, а не на объёме данных, чтобы тест оставался
быстрым и не зависел от конкретного снапшота.
"""

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.canonical.counterparty_resolution import (
    _normalize_keep_legal_form,
    normalize_name,
    resolve_counterparty,
)
from app.services.canonical.parsing import value_to_text

# --- Дефект 1: multiple_choice терялся целиком -----------------------------

@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"choice_names": ["test organization_ОБЩИЕ"], "choice_ids": [3]}, "test organization_ОБЩИЕ"),
        ({"choice_names": ["", "test category TEST_VENDOR"]}, "test category TEST_VENDOR"),
        ({"choice_names": []}, None),
        ({"choice_names": [None]}, None),
    ],
)
def test_multiple_choice_value_is_extracted(raw: dict, expected: str | None) -> None:
    """Поля типа multiple_choice отдают {"choice_names": [...]}, и эта форма
    не совпадала ни с text/name/value, ни с catalog values. Из-за этого
    ЛЮБОЕ multiple_choice-поле, привязанное к каноническому понятию, молча
    оставалось пустым.

    Цена на живых данных: у формы 700001 (12 047 задач) объект лежит
    именно в таком поле, и site_object отсутствовал у 2 734 строк золотой
    сверки — почти половина колонки «Объект»."""
    assert value_to_text(raw) == expected


def test_catalog_and_person_extraction_still_work() -> None:
    """Правка choice_names не должна была задеть уже работавшие формы."""
    assert value_to_text({"values": ["TEST-CODE-001", "sample supplier"],
                          "headers": ["Код", "Наименование"]}) == "sample supplier"
    assert value_to_text({"first_name": "Test User", "last_name": "Иванов"}) == "Test User Иванов"
    assert value_to_text({"text": "обычный текст"}) == "обычный текст"
    assert value_to_text(None) is None


def test_site_object_is_populated_for_the_largest_form(db_session: Session) -> None:
    """Инвариант на реальных данных: у крупнейшего источника платежей
    объект должен быть заполнен у подавляющего большинства платежей."""
    row = db_session.execute(
        text(
            """
            SELECT count(*) AS total, count(site_object) AS with_site
            FROM payment_facts WHERE form_id = 700001
            """
        )
    ).mappings().one()
    if not row["total"]:
        pytest.skip("форма 700001 отсутствует")
    share = 100.0 * row["with_site"] / row["total"]
    assert share > 95.0, f"site_object заполнен лишь у {share:.1f}% платежей формы 700001"


# --- Дефект 2: несимметричное снятие ОПФ ----------------------------------

def test_legal_form_normalization_is_symmetric() -> None:
    """ОПФ снималась только со стороны ЗАПРОСА, а сравнение шло с
    canonical_name, где ОПФ сохранена. «АО "ОПТИКОМ"» превращалось в
    «оптиком» и не находило «ао оптиком».

    Цена: 29 из 526 реальных контрагентов книги не находились по своему же
    имени из платёжного реестра."""
    assert normalize_name('АО "ОПТИКОМ"') == "оптиком"
    assert _normalize_keep_legal_form('АО "ОПТИКОМ"') == "ао оптиком"
    # Неразрывный пробел не должен ломать ни одну из форм.
    assert normalize_name(chr(160) + 'ООО  «Ромашка»' + chr(160)) == "ромашка"
    assert _normalize_keep_legal_form('ООО  «Ромашка»') == "ооо ромашка"


@pytest.mark.parametrize(
    "name",
    ['АО "ОПТИКОМ"', 'АО "МОСЭНЕРГОСБЫТ"', 'АО ЦОРМ "ТОРГТЕХНИКА"', 'АО ВТБ ЛИЗИНГ'],
)
def test_counterparties_resolve_by_their_register_name(db_session: Session, name: str) -> None:
    """Имя ровно в том виде, в каком оно стоит в платёжном реестре,
    обязано находить контрагента."""
    r = resolve_counterparty(db_session, query=name)
    if r["confirmed_count"] == 0 and r["probable_count"] == 0:
        pytest.skip(f"контрагент {name} отсутствует в этой БД")
    assert r["confirmed_count"] >= 1, (
        f"{name!r} не разрешается подтверждённо (probable={r['probable_count']})"
    )


def test_macro_literals_are_not_counterparties(db_session: Session) -> None:
    """«Указан в счете» и «ГИБДД» — литералы, которые VBA-макрос писал в
    колонку получателя для форм 700015 и 700003. Это НЕ контрагенты, и
    подтверждённо разрешаться они не должны: иначе строка из кода станет
    юридическим лицом."""
    for literal in ("Указан в счете", "Не указано"):
        r = resolve_counterparty(db_session, query=literal)
        assert r["confirmed_count"] == 0, f"литерал {literal!r} принят за контрагента"


# --- Дефект 3: терпимость к форме фильтров --------------------------------

@pytest.mark.parametrize(
    "raw_filter",
    [
        {"field": "currency", "operator": "eq", "value": "RUB"},
        {"name": "currency", "op": "eq", "value": "RUB"},
        {"column": "currency", "comparison": "eq", "val": "RUB"},
        {"field": "currency", "value": "RUB"},  # оператор по умолчанию
    ],
)
def test_dataset_filters_accept_natural_key_names(raw_filter: dict) -> None:
    """build_dataset вызывает языковая модель по описанию, а описание не
    содержало точной формы объекта фильтра. Любое написание, кроме
    единственно верного, роняло вызов с непрозрачным KeyError('field'),
    который в ChatGPT выглядел как «внутренняя ошибка Hub»."""
    from app.integrations.mcp_v2.business_tools import _parse_dataset_filters

    parsed = _parse_dataset_filters([raw_filter])
    assert len(parsed) == 1
    assert parsed[0].field == "currency"
    assert parsed[0].value == "RUB"
    assert parsed[0].operator in ("eq", "in")


def test_bad_dataset_filter_explains_itself() -> None:
    """Ошибка должна называть проблему и форму, а не бросать KeyError."""
    from app.integrations.mcp_v2.business_tools import _parse_dataset_filters
    from app.services.canonical.dataset_builder import DatasetBuilderError

    with pytest.raises(DatasetBuilderError) as exc:
        _parse_dataset_filters([{"operator": "eq", "value": "RUB"}])
    message = str(exc.value)
    assert "поле" in message and "filters" in message

    with pytest.raises(DatasetBuilderError):
        _parse_dataset_filters(["не объект"])
