"""Local-only stall notifications. No Home Assistant API token required."""
import http.client
import json
import secrets
import time
from html import escape

ALERT = 'Реестр сертификатов не получил новых данных за 6 часов. Проверьте состояние синхронизации.'


def key(c):
    c.execute('CREATE TABLE IF NOT EXISTS registry_hook(id INTEGER PRIMARY KEY, token TEXT)')
    row=c.execute('SELECT token FROM registry_hook WHERE id=1').fetchone()
    if not row:
        c.execute('INSERT OR IGNORE INTO registry_hook VALUES(1,?)',(secrets.token_urlsafe(32),))
        row=c.execute('SELECT token FROM registry_hook WHERE id=1').fetchone()
    return row[0]


def automation(c):
    token=key(c)
    yaml=f"""alias: Реестр сертификатов · контроль загрузки
triggers:
  - trigger: webhook
    webhook_id: "{token}"
    allowed_methods: [POST]
    local_only: true
actions:
  - action: persistent_notification.create
    data:
      notification_id: cert_registry_stall
      title: Реестр сертификатов
      message: "{ALERT}"
mode: single"""
    return ('<!doctype html><meta charset="utf-8"><title>Контроль загрузки</title>'
            '<h2>Уведомления о простое</h2><p>Создайте пустую автоматизацию Home Assistant и вставьте этот код в редактор YAML. '
            'Код содержит индивидуальный ключ. Не публикуйте его.</p><pre>'+escape(yaml)+'</pre><a href="./">К реестру</a>')


def post(token):
    conn=http.client.HTTPConnection('homeassistant',8123,timeout=10)
    try:
        conn.request('POST','/api/webhook/'+token,body=b'{}',headers={'Content-Type':'application/json'})
        if conn.getresponse().status!=200:
            raise OSError('Webhook unavailable')
    finally:
        conn.close()


def check(db,now,send=post):
    with db() as c:
        state=json.loads(c.execute('SELECT data FROM registry_control WHERE id=1').fetchone()[0])
        pending=c.execute('SELECT 1 FROM registry_queue WHERE pending=1 LIMIT 1').fetchone()
        last=max(state['started'],state['last_ok'])
        if not pending:
            last=max(last,min(state['scan_due'],state.get('quick_due',state['scan_due'])))
        if now-last<21600:
            return
        sent,attempt=c.execute('SELECT sent,attempt FROM registry_alert WHERE id=1').fetchone() or (0,0)
        if sent>=last or now-attempt<1800:
            return
        token=key(c)
        c.execute('INSERT OR REPLACE INTO registry_alert VALUES(1,?,?)',(sent,now))
    send(token)
    with db() as c:
        c.execute('UPDATE registry_alert SET sent=? WHERE id=1',(now,))


def monitor(db):
    while True:
        try:
            check(db,time.time())
        except Exception as exc:
            print('Контроль загрузки:',type(exc).__name__,flush=True)
        time.sleep(300)

