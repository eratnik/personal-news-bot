"""Bounded read-only CSV and XLSX input; no formulas are evaluated."""
import csv
import io
import zipfile
from dataclasses import dataclass
from openpyxl import load_workbook
import xlrd

MAX_BYTES = 10 * 1024 * 1024
MAX_UNCOMPRESSED = 80 * 1024 * 1024
MAX_ROWS = 50_000
MAX_SHEETS = 20


@dataclass(frozen=True)
class TableConfig:
    sheet: int = 0
    first_row: int = 2
    encoding: str = 'utf-8-sig'
    delimiter: str = ';'


def rows_from_csv(data: bytes, config: TableConfig):
    if not data or len(data) > MAX_BYTES:
        raise ValueError('Некорректный размер CSV')
    if config.encoding not in ('utf-8', 'utf-8-sig', 'cp1251') or len(config.delimiter) != 1:
        raise ValueError('Некорректные настройки CSV')
    if config.first_row < 1:
        raise ValueError('Некорректный номер строки')
    try:
        with io.TextIOWrapper(io.BytesIO(data), encoding=config.encoding, newline='') as stream:
            reader = csv.reader(stream, delimiter=config.delimiter, strict=True)
            for number, row in enumerate(reader, 1):
                if number > MAX_ROWS + config.first_row - 1:
                    raise ValueError('Превышено ограничение числа строк')
                if number >= config.first_row:
                    yield number, row
    except UnicodeError as exc:
        raise ValueError('Не удалось декодировать CSV') from exc
    except csv.Error as exc:
        raise ValueError(f'Повреждённая структура CSV около строки {reader.line_num}') from exc


def rows_from_xlsx(data: bytes, config: TableConfig):
    if not data or len(data) > MAX_BYTES or config.first_row < 1 or config.sheet < 0:
        raise ValueError('Некорректный файл или настройки XLSX')
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if sum(item.file_size for item in infos) > MAX_UNCOMPRESSED or len(infos) > 5000:
                raise ValueError('Превышен допустимый размер XLSX после распаковки')
        # data_only reads cached values; it never calculates formulas.
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
        try:
            if len(wb.worksheets) > MAX_SHEETS or config.sheet >= len(wb.worksheets):
                raise ValueError('Некорректное число листов или выбранный лист')
            sheet = wb.worksheets[config.sheet]
            for number, row in enumerate(sheet.iter_rows(min_row=config.first_row, values_only=True), config.first_row):
                if number > MAX_ROWS + config.first_row - 1:
                    raise ValueError('Превышено ограничение числа строк')
                yield number, list(row)
        finally:
            wb.close()
    except (zipfile.BadZipFile, KeyError) as exc:
        raise ValueError('Некорректный XLSX') from exc


def rows_from_xls(data: bytes, config: TableConfig):
    if not data or len(data) > MAX_BYTES or config.first_row < 1 or config.sheet < 0:
        raise ValueError('Некорректный файл или настройки XLS')
    try:
        wb = xlrd.open_workbook(file_contents=data, on_demand=True)
        try:
            if wb.nsheets > MAX_SHEETS or config.sheet >= wb.nsheets:
                raise ValueError('Некорректное число листов или выбранный лист')
            sheet = wb.sheet_by_index(config.sheet)
            if sheet.nrows > MAX_ROWS + config.first_row - 1:
                raise ValueError('Превышено ограничение числа строк')
            for index in range(config.first_row - 1, sheet.nrows):
                # Only cells explicitly typed as dates are converted. Numeric identifiers
                # remain numeric and are rejected by the normalizer, not silently rewritten.
                yield index + 1, [xlrd.xldate_as_datetime(cell.value, wb.datemode)
                                  if cell.ctype == xlrd.XL_CELL_DATE else cell.value
                                  for cell in sheet.row(index)]
        finally:
            wb.release_resources()
    except xlrd.XLRDError as exc:
        raise ValueError('Некорректный XLS') from exc
