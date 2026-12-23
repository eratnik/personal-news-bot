import json, os, subprocess, tempfile, time, sys, tracemalloc
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

repo=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(repo/'packaging_tracker'))
with tempfile.TemporaryDirectory() as temp:
    os.environ['PACKAGING_DATA']=temp
    os.environ['HA_OPTIONS_PATH']=str(Path(temp)/'no-options.json')
    import app
    app.initialize()
    with app.database() as db:
        uid=db.execute("INSERT INTO users(login,password_hash,role) VALUES('probe','unused','admin')").lastrowid
        for i in range(100):
            pid=db.execute("INSERT INTO packaging(name,monthly_consumption,initial_price) VALUES(?,?,?)",(f'Коробка {i:03}','300','1.00')).lastrowid
            db.execute('INSERT INTO products(name,sku,packaging_id) VALUES(?,?,?)',(f'Товар {i}',f'{i:05}',pid))
            if i%4==0: continue
            sid=db.execute("INSERT INTO stocktakes(day,author,created_at) VALUES('2026-12-01',?,'2026-12-01T10:00:00+00:00')",(uid,)).lastrowid
            db.execute("INSERT INTO stocktake_items(stocktake_id,packaging_id,quantity) VALUES(?,?,'100')",(sid,pid))
            order=db.execute("INSERT INTO orders(packaging_id,quantity,day,note) VALUES(?,'50','2026-12-02','')",(pid,)).lastrowid
            did=db.execute("INSERT INTO deliveries(day,author,created_at) VALUES('2026-12-03',?,'2026-12-03T10:00:00+00:00')",(uid,)).lastrowid
            db.execute("INSERT INTO delivery_items(delivery_id,packaging_id,order_id,quantity,price,force_closed) VALUES(?,?,?,'20','1.50',0)",(did,pid,order))
            db.execute("INSERT INTO mp_plans(imported_at,packaging_id,ozon,wb,plan_day) VALUES('2026-12-04T10:00:00Z',?,'100','50','2026-12-04')",(pid,))
            if i%3==0:
                sid=db.execute("INSERT INTO stocktakes(day,author,created_at) VALUES('2026-12-01',?,'2026-12-01T11:00:00+00:00')",(uid,)).lastrowid
                db.execute("INSERT INTO stocktake_items(stocktake_id,packaging_id,quantity) VALUES(?,?,'120')",(sid,pid))
                did=db.execute("INSERT INTO deliveries(day,author,created_at) VALUES('2026-12-20',?,'2026-12-20T11:00:00+00:00')",(uid,)).lastrowid
                db.execute("INSERT INTO delivery_items(delivery_id,packaging_id,order_id,quantity,price,force_closed) VALUES(?,?,?,'5','1.50',0)",(did,pid,order))
                app.price_event(db,uid,pid,'invoice',day='2026-12-21',new='1.50')
            if i%5==0:
                db.execute("INSERT INTO mp_plans(imported_at,packaging_id,ozon,wb,plan_day) VALUES('2026-12-18T10:00:00Z',?,'0','0','2026-12-18')",(pid,))
            if i%7==0:
                db.execute("INSERT INTO orders(packaging_id,quantity,day,note,cancelled) VALUES(?,'40','2026-12-05','',1)",(pid,))
        if '--stress' in sys.argv:
            from datetime import timedelta
            for i in range(4900):
                db.execute('INSERT INTO products(name,sku,packaging_id) VALUES(?,?,?)',(f'Дополнительный товар {i}',f'extra-{i}',i%100+1))
            for i in range(100):
                pid=i+1
                for month in range(1,61):
                    day=(datetime(2026,11,1)-timedelta(days=30*month)).date().isoformat()
                    sid=db.execute('INSERT INTO stocktakes(day,author) VALUES(?,?)',(day,uid)).lastrowid
                    db.execute("INSERT INTO stocktake_items(stocktake_id,packaging_id,quantity) VALUES(?,?,'100')",(sid,pid))
                    did=db.execute('INSERT INTO deliveries(day,author) VALUES(?,?)',(day,uid)).lastrowid
                    db.execute("INSERT INTO delivery_items(delivery_id,packaging_id,quantity,price) VALUES(?,?,'5','1.00')",(did,pid))
                    db.execute("INSERT INTO mp_plans(imported_at,packaging_id,ozon,wb,plan_day) VALUES(?,?,'10','20',?)",(day,pid,day))
    oldtext=subprocess.check_output(['git','-c',f'safe.directory={repo.as_posix()}','show','eb8ad311c07b575355d26a1a4522f1481f9c12a1:packaging_tracker/app.py'],cwd=repo,text=True,encoding='utf-8')
    start=oldtext.index('def dashboard(user=Depends(')
    end=oldtext.index('\n\ndef current_package_price(',start)
    namespace=app.__dict__.copy()
    exec(oldtext[start:end].replace('def dashboard(', 'def old_dashboard(',1),namespace)
    original=app.database
    queries=[]
    @contextmanager
    def traced():
        with original() as db:
            db.set_trace_callback(lambda q:queries.append(q))
            yield db
    with patch.object(app,'local_now',return_value=datetime(2026,12,21)),patch.object(app,'database',traced):
        namespace['local_now']=app.local_now
        namespace['database']=app.database
        tracemalloc.start();started=time.perf_counter();before=namespace['old_dashboard'](user=None);before_ms=(time.perf_counter()-started)*1000;before_peak=tracemalloc.get_traced_memory()[1];tracemalloc.stop();before_q=len(queries)
        queries.clear();tracemalloc.start();started=time.perf_counter();after=app.dashboard(user=None);after_ms=(time.perf_counter()-started)*1000;after_peak=tracemalloc.get_traced_memory()[1];tracemalloc.stop();after_q=len(queries)
    if before!=after:
        for left,right in zip(before,after):
            if left!=right:
                print('FIRST DIFFERENCE',json.dumps({'old':left,'new':right},ensure_ascii=False,indent=2));break
        raise SystemExit('dashboard outputs differ')
    print(f'Identical output for {len(before)} packages; SQL {before_q} -> {after_q}; synthetic time {before_ms:.1f} -> {after_ms:.1f} ms; Python peak {before_peak/1024/1024:.2f} -> {after_peak/1024/1024:.2f} MiB')
