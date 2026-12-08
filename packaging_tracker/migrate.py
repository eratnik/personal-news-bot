"""One-time migration through the same validated API used by the web UI.

Run inside the app container: python migrate.py /path/to/migration.xlsx
The account must be an administrator. The script never writes the password to disk.
"""
import argparse
import getpass
import json
import secrets
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def call(url, *, data, headers):
    try:
        with urlopen(Request(url, data=data, headers=headers, method='POST'), timeout=120) as response:
            return json.load(response)
    except HTTPError as exc:
        message = exc.read().decode('utf-8',errors='replace')
        raise SystemExit(f'Ошибка HTTP {exc.code}: {message}') from exc


def main():
    parser = argparse.ArgumentParser(description='Одноразовая загрузка подготовленного файла миграции')
    parser.add_argument('file',type=Path,help='путь к XLSX-файлу')
    parser.add_argument('--url',default='http://127.0.0.1:8099',help='адрес запущенного API')
    args = parser.parse_args()
    content = args.file.read_bytes()
    if len(content)>20*1024*1024:
        raise SystemExit('Файл превышает 20 МБ')
    login=input('Логин администратора: ').strip()
    password=getpass.getpass('Пароль: ')
    base=args.url.rstrip('/')
    auth=call(base+'/api/login',data=json.dumps({'login':login,'password':password}).encode(),headers={'Content-Type':'application/json'})
    del password
    boundary='packaging-'+secrets.token_hex(16)
    body=(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="migration.xlsx"\r\n'
          'Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\r\n\r\n').encode()+content+f'\r\n--{boundary}--\r\n'.encode()
    headers={'Authorization':'Bearer '+auth['access_token'],'Content-Type':'multipart/form-data; boundary='+boundary}
    preview=call(base+'/api/import/migration',data=body,headers=headers)
    print('Проверено записей:',json.dumps(preview['counts'],ensure_ascii=False))
    for issue in preview['issues']:
        print(f"{issue['sheet']}, строка {issue['row']}, столбец {issue['column']}: {issue['message']}; значение: {issue['value']}")
    print('Замечаний:',len(preview['issues']))
    if input('Выполнить импорт с учётом показанных замечаний? Введите ДА: ').strip().upper() != 'ДА':
        print('Импорт отменён.')
        return
    result=call(base+'/api/import/migration?apply=true&allow_issues=true',data=body,headers=headers)
    print('Импорт выполнен:',json.dumps(result['counts'],ensure_ascii=False))


if __name__ == '__main__':
    main()
