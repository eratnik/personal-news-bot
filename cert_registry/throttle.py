"""Persist bounded request history and adapt to the registry's actual responses."""
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

from collector import RateLimited

DAY = 86400


def bounded_fetch(url):
    # A slow trickle can keep a socket timeout alive indefinitely. Bound total wall time too.
    proc = subprocess.run([sys.executable,str(Path(__file__).with_name('collector.py')),url],
                          capture_output=True,timeout=105,check=False)
    if proc.returncode==29:
        raise RateLimited()
    if proc.returncode:
        raise OSError(proc.stderr.decode('utf8','replace')[-160:])
    meta, xml = proc.stdout.split(b'\n',1)
    root = ET.fromstring(xml)
    root.attrib['_observed'] = meta.decode('ascii')
    return root


def record(c,s,now,result,operation):
    c.execute('INSERT INTO registry_requests VALUES(?,?,?,?)',(now,result,s['interval'],operation))
    c.execute('DELETE FROM registry_requests WHERE ts<?',(now-7*DAY,))
    if result=='ok':
        s['successes'] += 1
        if s['successes']>=60:
            # Do not keep probing a speed that has recently caused throttling.
            failed = c.execute("""SELECT max(spacing) FROM registry_requests
                           WHERE result='429' AND ts>=?""",(now-DAY,)).fetchone()[0] or 0
            first=c.execute('SELECT min(ts) FROM registry_requests').fetchone()[0]
            floor = max(90 if now-first<DAY else 30,failed+10)
            s.update(successes=0,strikes=0,interval=min(s['interval'],max(floor,int(s['interval']*.95))))
    elif result=='429':
        previous = c.execute("""SELECT count(*) FROM registry_requests
                              WHERE result='429' AND ts>=?""",(now-6*3600,)).fetchone()[0]
        s.update(strikes=min(4,previous),successes=0,interval=min(600,int(s['interval']*1.5)))
    else:
        s['successes']=0


def counters(c,now):
    rows = []
    for h in (1,24,72):
        ok,limited,failed,downloaded = c.execute("""SELECT count(*) FILTER(WHERE result='ok'),
            count(*) FILTER(WHERE result='429'),count(*) FILTER(WHERE result='error'),
            count(*) FILTER(WHERE operation='first' AND result='ok')
            FROM registry_requests WHERE ts>=?""",(now-h*3600,)).fetchone()
        rows.append((f'{h} ч · успешно / HTTP 429 / ошибки / новых карточек',
                     f'{ok} / {limited} / {failed} / {downloaded}'))
    return rows


def estimate(c,now,due,missing,s,stamp):
    if s['warning']:
        return 'неполный список'
    errors = c.execute("SELECT count(*) FROM registry_queue WHERE pending=1 AND error<>''").fetchone()[0]
    if errors:
        return f'есть {errors} недоступных или ошибочных карточек; срок завершения неизвестен'
    if not s['last_scan']:
        return 'идёт сбор списка'
    if not missing:
        return 'карточки загружены'
    start,n = c.execute("""SELECT min(ts),count(*) FROM registry_requests
                            WHERE ts>=? AND operation='first' AND result='ok'""",(now-3*DAY,)).fetchone()
    if n<5:
        return 'сбор статистики'
    pace = max(s['interval'],(now-start)/(n-1))
    return 'около '+stamp(due+missing*pace)


def maintenance(c,s,now):
    if now-s.get('integrity_at',0)>=DAY:
        result = c.execute('PRAGMA quick_check(1)').fetchone()[0]
        s.update(integrity_at=now,integrity=result[:180])
    if s.get('integrity')!='ok':
        s['message']='Ошибка целостности SQLite. Загрузка приостановлена. Проверьте резервную копию.'
        s['next_request']=max(s['next_request'],now+3600)
        return False
    return True

