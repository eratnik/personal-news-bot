"""Exercise the installed Chromium against the public registry, with a small limit."""
from collector import collect
from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True, args=['--no-sandbox'])
    page = browser.new_page()
    failures = []
    page.on('requestfailed', lambda request: failures.append((request.url, request.failure)))
    try:
        response = page.goto('https://tsouz.belgiss.by/#!/nsps/certifs', wait_until='domcontentloaded', timeout=30000)
        page.locator('#ProductName').wait_for(timeout=30000)
    except Exception as exc:
        print('Search page diagnostic:', type(exc).__name__)
        print('HTTP:', response.status if 'response' in locals() and response else 'no response')
        print('Title:', page.title())
        print('Body:', page.locator('body').inner_text()[:1000])
        print('Failed resources:', failures[:20])
        raise
    finally:
        browser.close()

records = {}
found, errors = collect(lambda url, data: records.update({url: data}), 1, print)
unexpected = [e for e in errors if 'достигнут лимит' not in e]
if unexpected or not records:
    raise SystemExit(f'Import failed: {unexpected}; records: {len(records)}')
for url, data in records.items():
    labels = {field['label'] for field in data['fields']}
    if 'Идентификатор объекта оценки соответствия' not in labels:
        raise SystemExit(f'Missing product identifiers: {url}')
print(f'Imported {len(records)} records from {len(found)} candidate links')

