"""Этап G4, раздел 12/13: детерминированное извлечение из XLSX/XLS с
максимальной структурной точностью — имя листа, скрытость, адрес ячейки,
raw_value (формула или литерал), displayed_value (кэшированное значение,
НЕ пересчитываем неизвестные формулы сами — раздел 13: "не вычисляй
неизвестные формулы без кэшированного значения"), number_format,
принадлежность объединённой ячейке.

Открываем книгу дважды: с data_only=False (формулы как текст) и
data_only=True (последнее закэшированное Excel'ем значение формулы) — иначе
нет способа получить оба одновременно через openpyxl.
"""

import dataclasses
import io

import openpyxl

from app.services.documents.extract.errors import (
    CorruptedDocumentError,
    EmptyDocumentError,
    PasswordProtectedError,
    is_ole_compound_document,
)


@dataclasses.dataclass
class XlsxCell:
    row: int
    col: int
    address: str
    raw_value: str | None
    displayed_value: str | None
    formula: str | None
    number_format: str | None
    is_merged: bool


@dataclasses.dataclass
class XlsxSheet:
    name: str
    hidden: bool
    max_row: int
    max_col: int
    cells: list[XlsxCell]
    merged_ranges: list[str]


@dataclasses.dataclass
class XlsxExtractionResult:
    sheets: list[XlsxSheet]


def extract_xlsx(data: bytes) -> XlsxExtractionResult:
    if not data:
        raise EmptyDocumentError("XLSX нулевого размера")
    try:
        wb_formulas = openpyxl.load_workbook(io.BytesIO(data), data_only=False, read_only=False)
        wb_values = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=False)
    except Exception as exc:  # noqa: BLE001 - классифицируем ниже по сигнатуре файла
        if is_ole_compound_document(data):
            raise PasswordProtectedError("XLSX защищён паролем (OLE-контейнер)") from exc
        raise CorruptedDocumentError(f"openpyxl не смог прочитать XLSX: {exc}") from exc

    sheets: list[XlsxSheet] = []
    for ws_f in wb_formulas.worksheets:
        if ws_f.title not in wb_values.sheetnames:
            continue
        ws_v = wb_values[ws_f.title]

        merged_ranges = [str(r) for r in ws_f.merged_cells.ranges]
        merged_coords: set[tuple[int, int]] = set()
        for rng in ws_f.merged_cells.ranges:
            for r in range(rng.min_row, rng.max_row + 1):
                for c in range(rng.min_col, rng.max_col + 1):
                    merged_coords.add((r, c))

        cells: list[XlsxCell] = []
        for row in ws_f.iter_rows():
            for cell in row:
                if cell.value is None:
                    continue
                is_formula = isinstance(cell.value, str) and cell.value.startswith("=")
                v_cell = ws_v.cell(row=cell.row, column=cell.column)
                displayed = v_cell.value if v_cell.value is not None else None
                cells.append(
                    XlsxCell(
                        row=cell.row,
                        col=cell.column,
                        address=cell.coordinate,
                        raw_value=str(cell.value),
                        displayed_value=str(displayed) if displayed is not None else None,
                        formula=cell.value if is_formula else None,
                        number_format=cell.number_format,
                        is_merged=(cell.row, cell.column) in merged_coords,
                    )
                )

        sheets.append(
            XlsxSheet(
                name=ws_f.title,
                hidden=ws_f.sheet_state != "visible",
                max_row=ws_f.max_row or 0,
                max_col=ws_f.max_column or 0,
                cells=cells,
                merged_ranges=merged_ranges,
            )
        )
    return XlsxExtractionResult(sheets=sheets)
