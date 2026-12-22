"""Read a complete 1C stock report and aggregate the agreed locations."""

import io
import re
import xml.etree.ElementTree as ET
from decimal import Decimal, InvalidOperation
from zipfile import BadZipFile, ZipFile

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
LOCATIONS = {
    'Маг "Гефест", Витебск, пр, Московский, 13': "Минск",
    'Маг "Горизонт", Витебск, ул, Чкалова, 19/1': "Минск",
    "Склад Минск 4, ул. Радиальная,40А/4": "Минск",
    'Маг "Атлант-Гефест" Гомель, ул. Советская, 119': "Гомель",
    'Маг "Атлант", Гомель, ул. Ильича, 87-4': "Гомель",
    'Маг "Гефест" Гомель, ул. Интернациональная, 48': "Гомель",
    "Склад Гомель, ул. Могилёвская, 1А/2": "Гомель",
    'Маг "Гефест" Могилев1, пр Пушкинский, 30': "Могилёв",
    "СК Могилев, ул. Залуцкого, 23/5": "Могилёв",
}

# These names were explicitly confirmed as the same 1C product.
CONFIRMED_PRODUCT_NAMES = {
    'PN-K2-09А-L': frozenset({
        'Телескопич. направляющая левая PN-K2-09А-L,',
        'Телескопическая напр. левая PN-K2-09А-L,',
    }),
}


def reject_xml_doctype(stream):
    """Reject DTDs in UTF-8/16/32 XML before any XML parser handles the data."""
    tail = b''
    while True:
        chunk = stream.read(65536)
        if not chunk:
            return
        normalized = (tail + chunk.replace(b'\x00', b'')).upper()
        if b'<!DOCTYPE' in normalized:
            raise ValueError('Файл содержит неподдерживаемое объявление XML.')
        tail = normalized[-8:]


def parse_stock_workbook(raw, locations=None, require_all=False, aliases=None, unknown=None, excluded=None):
    """Return product names and regional excess, or reject an unsuitable report."""
    def read_xml(archive, name):
        if archive.getinfo(name).file_size > 24 * 1024 * 1024:
            raise ValueError("Лист Excel слишком большой")
        raw_xml = archive.read(name)
        reject_xml_doctype(io.BytesIO(raw_xml))
        return ET.fromstring(raw_xml)

    def string(node):
        return "".join(part.text or "" for part in node.iter(NS + "t"))

    try:
        with ZipFile(io.BytesIO(raw)) as archive:
            names = archive.namelist()
            strings = ([string(node) for node in read_xml(archive, "xl/sharedStrings.xml")]
                       if "xl/sharedStrings.xml" in names else [])
            sheets = [name for name in names if re.fullmatch(r"xl/worksheets/sheet[0-9]+\.xml", name)]
            for sheet in sheets[:10]:
                values = []
                for row in read_xml(archive, sheet).iter(NS + "row"):
                    cells = {}
                    for cell in row.findall(NS + "c"):
                        column = re.match(r"[A-Z]+", cell.get("r", ""))
                        if not column:
                            continue
                        if cell.find(NS + "f") is not None:
                            raise ValueError("Отчёт содержит формулы")
                        value = cell.findtext(NS + "v", "")
                        if cell.get("t") == "s":
                            value = strings[int(value)]
                        elif cell.get("t") == "inlineStr":
                            value = string(cell)
                        cells[column[0]] = value.strip()
                    values.append(cells)
                header = next((i for i, row in enumerate(values[:30])
                               if row.get("A") == "Артикул"
                               and row.get("D") == "Номенклатура, Характеристика"
                               and row.get("R") == "Излишек"), None)
                if header is not None:
                    return aggregate(values[header + 1:], locations, require_all, aliases, unknown, excluded)
    except (BadZipFile, ET.ParseError, OSError, KeyError, IndexError, InvalidOperation) as exc:
        raise ValueError("Не удалось прочитать отчёт 1С") from exc
    raise ValueError("В файле не найдены колонки отчёта 1С")


def aggregate(rows, locations=None, require_all=False, aliases=None, unknown=None, excluded=None):
    locations = LOCATIONS if locations is None else locations
    aliases = {} if aliases is None else aliases
    products = {}
    found = set()
    location = None
    for row in rows:
        article, name = row.get("A", ""), row.get("D", "")
        if not article:
            continue
        if not name:
            if article in {"<Без обособления>", "Назначение", "Итого"}:
                continue
            canonical = aliases.get(article, article)
            location = canonical if canonical in locations else None
            if location:
                if location in found:
                    raise ValueError("Одно место хранения встречается в отчёте несколько раз: " + location)
                found.add(location)
            elif unknown is not None and article not in (excluded or ()) and 'брак' not in article.casefold():
                unknown.add(article)
            continue
        if not location:
            continue
        if len(article) > 250 or len(name) > 500:
            raise ValueError("Слишком длинный артикул или название")
        try:
            quantity = Decimal(row.get("R", "") or "0")
            if not quantity.is_finite() or quantity < 0 or quantity != quantity.to_integral_value():
                raise ValueError("Некорректное количество в колонке «Излишек»")
        except InvalidOperation as exc:
            raise ValueError("Некорректное количество в колонке «Излишек»") from exc
        product = products.setdefault(article, {"name": name, "regions": {}, "locations": {}})
        if (product["name"] != name and not
                {product["name"], name}.issubset(CONFIRMED_PRODUCT_NAMES.get(article, frozenset()))):
            raise ValueError("Один артикул имеет разные названия")
        region = locations[location]
        product["regions"][region] = product["regions"].get(region, 0) + int(quantity)
        product["locations"][location] = product["locations"].get(location, 0) + int(quantity)
    missing = set(locations) - found
    if require_all and missing:
        raise ValueError("В отчёте отсутствуют включённые места хранения: " + "; ".join(sorted(missing)))
    if not found:
        raise ValueError("В отчёте не найдены выбранные склады")
    if not products and not require_all:
        raise ValueError("В отчёте нет товаров выбранных складов")
    return products
