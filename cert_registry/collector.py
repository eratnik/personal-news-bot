"""Read the public rendered registry. Never treat missing data as a negative result."""
import time
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit
from api_bridge import blocked_until, forward

BASE = 'https://tsouz.belgiss.by/'
SEARCH = BASE + '#!/nsps/certifs'
TERMS = ('холодиль', 'морозиль', 'стираль')


def collect(save, limit, progress):
    # Import here so the search service can start even when the browser is unavailable.
    from playwright.sync_api import sync_playwright
    found = set()
    errors = []
    if blocked_until() > time.time():
        when = datetime.fromtimestamp(blocked_until(), timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
        return found, [f'Реестр ограничил запросы (HTTP 429); повтор не ранее {when}.']
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=['--no-sandbox'])
        context = browser.new_context()
        context.route('https://api.belgiss.by/**', lambda route: forward(route, progress))
        page = context.new_page()
        detail = context.new_page()
        failures = []
        def remember_response(response):
            if response.status >= 400:
                location = urlsplit(response.url)
                failures.append(f'HTTP {response.status} {location.hostname}{location.path}')
        def remember_failure(request):
            location = urlsplit(request.url)
            failures.append(f'{location.hostname}{location.path}: {request.failure}')
        page.on('response', remember_response)
        page.on('requestfailed', remember_failure)
        page.on('pageerror', lambda error: failures.append(f'Ошибка страницы: {str(error)[:250]}'))
        # The registry loads many dictionaries before rendering its search form.
        page.set_default_timeout(120000)
        detail.set_default_timeout(45000)
        try:
            for term in TERMS:
                if blocked_until() > time.time():
                    when = datetime.fromtimestamp(blocked_until(), timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
                    errors.append(f'Реестр ограничил запросы (HTTP 429); повтор не ранее {when}.')
                    break
                progress(f'Поиск в реестре: {term}')
                failures.clear()
                http_status = None
                try:
                    response = page.goto(SEARCH, wait_until='domcontentloaded', timeout=60000)
                    http_status = response.status if response is not None else None
                    if response is not None and response.status >= 400:
                        raise ConnectionError(f'Реестр вернул HTTP {response.status}')
                    page.locator('#ProductName').fill(term)
                    page.get_by_text('Применить', exact=True).click()
                    # The count is populated asynchronously; do not mistake the initial 0 for completion.
                    page.locator('a[href*="/nsps/certifs/"][href*="/view"]').first.wait_for(timeout=90000)
                    page.locator('#ButtonPanelRecordCount').select_option('100')
                    try:
                        page.wait_for_function("document.querySelectorAll('a[href*=\"/nsps/certifs/\"][href*=\"/view\"]').length > 10", timeout=30000)
                    except Exception:
                        # The search may contain fewer than 11 results.
                        pass
                    processed = 0
                    while processed < limit:
                        links = page.locator('a[href*="/nsps/certifs/"][href*="/view"]').evaluate_all('(xs) => xs.map(x => x.getAttribute("href"))')
                        if not links:
                            raise ValueError('Пустая страница результатов')
                        for href in links[:limit - processed]:
                            processed += 1
                            if href in found:
                                continue
                            found.add(href)
                            try:
                                url = urljoin(BASE, href)
                                response = detail.goto(url, wait_until='domcontentloaded', timeout=60000)
                                if response is not None and response.status >= 400:
                                    raise ConnectionError(f'Реестр вернул HTTP {response.status}')
                                detail.get_by_text('Сведения об объекте оценки соответствия', exact=True).first.wait_for(timeout=90000)
                                data = detail.evaluate('''() => {
                              let section = ''; const fields = [];
                              for (const e of document.querySelectorAll('h3,tr')) {
                                if (e.tagName === 'H3') { section = e.innerText.trim(); continue; }
                                const label = e.querySelector(':scope > th');
                                const value = e.querySelector(':scope > td');
                                if (label && value) fields.push({section, label: label.innerText.trim(), value: value.innerText.trim()});
                              }
                              return {fields, headings: Array.from(document.querySelectorAll('h5')).map(x => x.innerText.trim())};
                            }''')
                                if not data['fields']:
                                    raise ValueError('Карточка не содержит ожидаемых полей')
                                save(url, data)
                                progress('Обработано карточек: %s' % len(found))
                            except Exception as exc:
                                errors.append(f'{href}: {type(exc).__name__}: {exc}')
                            time.sleep(2)
                        next_item = page.locator('li.paginate_button.next').first
                        if processed >= limit:
                            if 'disabled' not in (next_item.get_attribute('class') or ''):
                                errors.append(f'{term}: достигнут лимит {limit}, выдача обработана не полностью')
                            break
                        if 'disabled' in (next_item.get_attribute('class') or ''):
                            break
                        previous = links[0]
                        next_item.locator('a').click()
                        page.wait_for_function('previous => { const a = document.querySelector(\'a[href*="/nsps/certifs/"][href*="/view"]\'); return a && a.getAttribute("href") !== previous; }', arg=previous, timeout=90000)
                except Exception as exc:
                    reason = '; '.join(dict.fromkeys(failures[-5:]))
                    try:
                        body = ' '.join(page.locator('body').inner_text(timeout=3000).split())[:300]
                    except Exception:
                        body = ''
                    errors.append(f'{term}: {exc}; HTTP страницы: {http_status}; страница: {body or "пустая"}' + (f'; ошибки сайта: {reason}' if reason else ''))
        finally:
            browser.close()
    if blocked_until() > time.time() and not any('повтор не ранее' in err for err in errors):
        when = datetime.fromtimestamp(blocked_until(), timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
        errors.append(f'Реестр ограничил запросы (HTTP 429); повтор не ранее {when}.')
    return found, errors
