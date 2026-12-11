"""Продолжение Этапа G4, раздел 8: legacy `.xls` (BIFF, до Office 2007) через
xlrd 2.x — единственная актуальная поддерживаемая библиотека для этого
формата (xlrd 2.x сознательно НЕ поддерживает .xlsx, только классический
.xls — это отдельный, старый формат).

Честное ограничение библиотеки: xlrd НЕ отдаёт текст формулы (только уже
вычисленное Excel'ем значение) — formula всегда None, in отличие от xlsx.py.
Не пытаемся эмулировать/довычислить формулу самостоятельно (раздел 13
исходного мастер-промпта: "не вычисляй неизвестные формулы сами").

Макросы (.xls может содержать VBA) НЕ исполняются — xlrd в принципе не
исполняет код, только читает структуру данных."""

import dataclasses

import xlrd

from app.services.documents.extract.errors import (
    CorruptedDocumentError,
    EmptyDocumentError,
    PasswordProtectedError,
)


@dataclasses.dataclass
class XlsCell:
    row: int
    col: int
    address: str
    raw_value: str | None
    displayed_value: str | None
    number_format: str | None


@dataclasses.dataclass
class XlsSheet:
    name: str
    hidden: bool
    max_row: int
    max_col: int
    cells: list[XlsCell]
    merged_ranges: list[str]


@dataclasses.dataclass
class XlsExtractionResult:
    sheets: list[XlsSheet]


def _col_letter(col_index: int) -> str:
    letters = ""
    n = col_index + 1
    while n > 0:
        n, remainder = divmod(n - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def _cell_display_value(cell: xlrd.sheet.Cell, book: xlrd.Book) -> str | None:
    if cell.ctype == xlrd.XL_CELL_EMPTY:
        return None
    if cell.ctype == xlrd.XL_CELL_DATE:
        try:
            dt = xlrd.xldate_as_datetime(cell.value, book.datemode)
            return dt.isoformat()
        except (xlrd.xldate.XLDateError, ValueError):
            return str(cell.value)
    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
        return "TRUE" if cell.value else "FALSE"
    if cell.ctype == xlrd.XL_CELL_ERROR:
        return f"#ERROR:{cell.value}"
    return str(cell.value)


def extract_xls(data: bytes) -> XlsExtractionResult:
    if not data:
        raise EmptyDocumentError("XLS нулевого размера")
    try:
        book = xlrd.open_workbook(file_contents=data, formatting_info=False)
    except NotImplementedError as exc:
        # xlrd поднимает NotImplementedError для некоторых защищённых паролем
        # .xls (шифрование RC4/CryptoAPI не реализовано намеренно в xlrd).
        raise PasswordProtectedError("XLS защищён паролем (не поддерживается xlrd)") from exc
    except Exception as exc:  # noqa: BLE001 - любая другая ошибка парсинга -> повреждён
        raise CorruptedDocumentError(f"xlrd не смог прочитать XLS: {exc}") from exc

    sheets: list[XlsSheet] = []
    for sheet in book.sheets():
        cells: list[XlsCell] = []
        for row_idx in range(sheet.nrows):
            for col_idx in range(sheet.ncols):
                cell = sheet.cell(row_idx, col_idx)
                if cell.ctype == xlrd.XL_CELL_EMPTY:
                    continue
                display = _cell_display_value(cell, book)
                address = f"{_col_letter(col_idx)}{row_idx + 1}"
                cells.append(
                    XlsCell(
                        row=row_idx + 1, col=col_idx + 1, address=address,
                        raw_value=str(cell.value), displayed_value=display, number_format=None,
                    )
                )
        merged_ranges = [
            f"{_col_letter(c1)}{r1 + 1}:{_col_letter(c2 - 1)}{r2}"
            for r1, r2, c1, c2 in sheet.merged_cells
        ]
        sheets.append(
            XlsSheet(
                name=sheet.name,
                hidden=sheet.visibility != 0,
                max_row=sheet.nrows,
                max_col=sheet.ncols,
                cells=cells,
                merged_ranges=merged_ranges,
            )
        )
    return XlsExtractionResult(sheets=sheets)
