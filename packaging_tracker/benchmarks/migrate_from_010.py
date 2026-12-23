import importlib.util, os, subprocess, sys, tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
repo=Path(__file__).resolve().parents[2];sys.path.insert(0,str(repo/'packaging_tracker'))
previous=subprocess.check_output(['git','-c',f'safe.directory={repo.as_posix()}','show','9b2cfa7:packaging_tracker/app.py'],cwd=repo,text=True,encoding='utf-8')
with tempfile.TemporaryDirectory() as temp:
    os.environ['PACKAGING_DATA']=temp;(Path(temp)/'static').mkdir()
    os.environ['HA_OPTIONS_PATH']=str(Path(temp)/'no-options.json')
    path=Path(temp)/'legacy_app.py';path.write_text(previous,encoding='utf-8')
    spec=importlib.util.spec_from_file_location('legacy_packaging_initial_probe',path)
    legacy=importlib.util.module_from_spec(spec);spec.loader.exec_module(legacy)
    with legacy.database() as db:
        uid=db.execute("INSERT INTO users(login,password_hash,role) VALUES('probe','unused','admin')").lastrowid
        pid=db.execute("INSERT INTO packaging(name,monthly_consumption) VALUES('Коробка','300')").lastrowid
        db.execute("INSERT INTO products(name,sku,packaging_id) VALUES('Товар','A-001',?)",(pid,))
        sid=db.execute("INSERT INTO stocktakes(day,author,created_at) VALUES('2026-12-01',?,'2026-12-01T10:00:00+00:00')",(uid,)).lastrowid
        db.execute("INSERT INTO stocktake_items(stocktake_id,packaging_id,quantity) VALUES(?,?,'100')",(sid,pid))
        oid=db.execute("INSERT INTO orders(packaging_id,quantity,day,note) VALUES(?,'50','2026-12-02','')",(pid,)).lastrowid
        did=db.execute("INSERT INTO deliveries(day,author,created_at) VALUES('2026-12-03',?,'2026-12-03T10:00:00+00:00')",(uid,)).lastrowid
        db.execute("INSERT INTO delivery_items(delivery_id,packaging_id,order_id,quantity,price,force_closed) VALUES(?,?,?,'20','1.50',0)",(did,pid,oid))
        db.execute("INSERT INTO payments(day,amount,note,author) VALUES('2026-12-04','5','',?)",(uid,))
        db.execute("INSERT INTO mp_plans(imported_at,packaging_id,ozon,wb) VALUES('2026-12-05T10:00:00Z',?,'100','50')",(pid,))
    import app
    with patch.object(app,'local_now',return_value=datetime(2026,12,21)):
        row=app.dashboard(user=None)[0];finance=app.get_finance(user={'role':'admin'})
        assert row['name']=='Коробка' and row['products'][0]['sku']=='A-001'
        assert row['stock']['quantity']=='100' and row['orders'][0]['remaining']=='30'
        assert finance['debt']=='31.00'
    copies=list((Path(temp)/'backups'/'migrations').glob('*.sqlite3'));assert len(copies)==1
    with closing(app.sqlite3.connect(copies[0])) as db:
        assert db.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
        assert db.execute('SELECT name FROM packaging WHERE id=?',(pid,)).fetchone()[0]=='Коробка'
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='access_roles'").fetchone() is None
    with app.database() as db: assert db.execute('PRAGMA foreign_key_check').fetchall()==[]
    print('Initial 0.1.0 database migrated: snapshot verified; package, product, order, stock, debt and foreign keys preserved')
