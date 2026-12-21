import io
import json
from html import escape
from urllib.parse import urlsplit

from registry_export import FIELDS, FIELDS_IN_RUSSIAN, product_title


HEADERS = ("Номер записи", *FIELDS_IN_RUSSIAN, "Ссылка на поиск записи")
TABLE_COLUMNS = (0, 1, 4, 9)
PAGE_SIZE = 50
RECORD_ORDER = "first_seen DESC, record DESC"


def values(payload):
    row = json.loads(payload)
    number = row["record"]
    return (number, product_title(number, row["title"]),
            *(row.get(field, "") for field in (*FIELDS[1:], "url")))


def excel(db):
    import xlsxwriter

    output = io.BytesIO()
    with xlsxwriter.Workbook(output, {"in_memory": True}) as workbook:
        sheet = workbook.add_worksheet("Реестр")
        header = workbook.add_format({"bold": True, "bg_color": "#E5EFF8", "text_wrap": True})
        sheet.write_row(0, 0, HEADERS, header)
        sheet.set_row(0, 30)
        sheet.freeze_panes(1, 2)
        sheet.set_column(0, 0, 16)
        sheet.set_column(1, 1, 66)
        sheet.set_column(2, len(HEADERS) - 1, 24)
        sheet.set_column(len(HEADERS) - 2, len(HEADERS) - 1, 55)
        last_row = 0
        rows = db.execute(f"SELECT payload FROM registry_records ORDER BY {RECORD_ORDER}")
        for last_row, row in enumerate(rows, 1):
            for column, value in enumerate(values(row["payload"])):
                sheet.write_string(last_row, column, value)
        sheet.autofilter(0, 0, last_row, len(HEADERS) - 1)
    return output.getvalue()


def table(db, page):
    db.execute("BEGIN")
    total = db.execute("SELECT count(*) FROM registry_records").fetchone()[0]
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    rows = db.execute(
        f"SELECT payload FROM registry_records ORDER BY {RECORD_ORDER} LIMIT ? OFFSET ?",
        (PAGE_SIZE, (page - 1) * PAGE_SIZE),
    )
    headings = "".join(f'<th scope="col">{escape(HEADERS[index])}</th>' for index in TABLE_COLUMNS)
    body = []
    for row in rows:
        *fields, url = values(row["payload"])
        target = urlsplit(url)
        link = (
            f'<a href="{escape(url)}" target="_blank" rel="noopener noreferrer">Открыть запись</a>'
            if target.scheme == "https" and target.netloc == "danger.gskp.by" else escape(url)
        )
        details = "".join(
            f"<dt>{escape(label)}</dt><dd>{escape(value)}</dd>"
            for index, (label, value) in enumerate(zip(HEADERS, fields))
            if index not in TABLE_COLUMNS and value and value != "-"
        )
        details_html = f'<details><summary>Подробности</summary><dl>{details}</dl>{link}</details>'
        cells = "".join(
            f"<td>{escape(fields[index])}{details_html if index == 1 else ''}</td>"
            for index in TABLE_COLUMNS
        )
        body.append(f"<tr>{cells}</tr>")
    previous = f'<a href="?page={page - 1}">Назад</a>' if page > 1 else ""
    following = f'<a href="?page={page + 1}">Далее</a>' if page < pages else ""
    return f"""<!doctype html>
<html lang="ru">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>База реестра</title>
<style>
:root {{ color-scheme: light dark; }}
body {{ font: 1rem/1.45 system-ui, sans-serif; margin: 0; padding: 1.25rem; }}
nav {{ display: flex; flex-wrap: wrap; gap: .75rem 1.25rem; margin-bottom: 1rem; }}
.table {{ border: 1px solid GrayText; }}
table {{ border-collapse: separate; border-spacing: 0; width: 100%; }}
th, td {{ text-align: left; vertical-align: top; padding: .5rem .65rem; border-bottom: 1px solid GrayText; }}
th {{ background: Canvas; position: sticky; top: 0; }}
th, td {{ overflow-wrap: anywhere; }}
td:first-child, td:nth-child(3) {{ white-space: nowrap; }}
details {{ margin-top: .35rem; }}
summary {{ cursor: pointer; }}
dd {{ margin: 0 0 .45rem; }}
dt {{ font-weight: 600; }}
@media (max-width: 36rem) {{
  th, td {{ padding: .4rem; }}
  td:first-child, td:nth-child(3) {{ white-space: normal; }}
}}
</style>
<main>
<h1>База реестра</h1>
<nav aria-label="База реестра">
  <a href="./">К панели</a>
  <a href="./registry.xlsx">Скачать Excel</a>
  <span>{f'Показано {(page - 1) * PAGE_SIZE + 1}–{(page - 1) * PAGE_SIZE + len(body)} из {total}' if body else 'Записей пока нет'} · Страница {page} из {pages}</span>
  {previous}
  {following}
</nav>
<div class="table" tabindex="0" role="region" aria-label="Таблица записей">
  <table><thead><tr>{headings}</tr></thead><tbody>{"".join(body)}</tbody></table>
</div>
</main>
</html>"""
