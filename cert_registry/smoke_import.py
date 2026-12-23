"""Exercise the installed Chromium against the public registry, with a small limit."""
from collector import collect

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
