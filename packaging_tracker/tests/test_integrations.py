import os
import shutil
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
from fastapi.testclient import TestClient

_import_tmp = tempfile.TemporaryDirectory()
os.environ.setdefault('PACKAGING_DATA',_import_tmp.name)
import app


def workbook_bytes(book):
    out=BytesIO(); book.save(out); return out.getvalue()


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.patches=[patch.object(app,'DATA',Path(self.tmp.name)),patch.object(app,'DB',Path(self.tmp.name)/'test.sqlite3')]
        for p in self.patches: p.start()
        app.initialize()
        with app.database() as db:
            db.execute('INSERT INTO users(login,password_hash,role) VALUES(?,?,?)',('boss',app.passwords.hash('securepassword'),'admin'))
            db.execute('INSERT INTO users(login,password_hash,role) VALUES(?,?,?)',('worker',app.passwords.hash('1234'),'warehouse'))
            market_role=db.execute("SELECT id FROM access_roles WHERE system_key='marketplaces'").fetchone()['id']
            db.execute('INSERT INTO users(login,password_hash,role,access_role_id) VALUES(?,?,?,?)',('market',app.passwords.hash('1234'),'warehouse',market_role))
        self.client=TestClient(app.app)
        self.admin=self.headers('boss','securepassword')
        self.worker=self.headers('worker','1234')
        self.market=self.headers('market','1234')

    def tearDown(self):
        self.client.close()
        for p in reversed(self.patches): p.stop()
        self.tmp.cleanup()

    def headers(self,login,password):
        response=self.client.post('/api/login',json={'login':login,'password':password})
        self.assertEqual(response.status_code,200)
        return {'Authorization':'Bearer '+response.json()['access_token']}

    def package_and_product(self):
        pid=self.client.post('/api/packaging',headers=self.admin,json={'name':'Коробка'}).json()['id']
        self.assertEqual(self.client.post('/api/products',headers=self.admin,json={'name':'Товар','sku':'123','packaging_id':pid}).status_code,201)
        return pid

    def test_dashboard_batches_queries_with_many_packages_and_orders(self):
        package=self.package_and_product()
        with app.database() as db:
            for i in range(50):
                db.execute('INSERT INTO packaging(name) VALUES(?)',(f'Коробка тест {i}',))
            for i in range(20):
                db.execute('INSERT INTO orders(packaging_id,quantity,day,note) VALUES(?,?,?,?)',(package,'10','2026-01-01',str(i)))
        original=app.database;statements=[]
        @contextmanager
        def traced_database():
            with original() as db:
                db.set_trace_callback(statements.append)
                yield db
        with patch.object(app,'database',traced_database):
            result=app.dashboard(user=None)
        queries=[q for q in statements if q.lstrip().upper().startswith('SELECT')]
        self.assertLessEqual(len(queries),10)
        self.assertEqual(len(result),51)
        self.assertEqual(len(next(x for x in result if x['id']==package)['orders']),20)
        self.assertTrue(any(q.strip().upper()=='BEGIN' for q in statements))

    def test_dashboard_uses_consistent_snapshot_during_concurrent_change(self):
        package=self.package_and_product()
        self.client.post('/api/stocktakes',headers=self.worker,json={'day':date.today().isoformat(),'items':[{'packaging_id':package,'quantity':100}]})
        original=app.database;changed=[]
        @contextmanager
        def traced_database():
            with original() as db:
                def trace(statement):
                    if not changed and 'ROW_NUMBER()' in statement and 'stocktake_items' in statement:
                        changed.append(True)
                        with original() as writer:
                            writer.execute("UPDATE stocktake_items SET quantity='200' WHERE packaging_id=?",(package,))
                db.set_trace_callback(trace)
                yield db
        with patch.object(app,'database',traced_database):
            result=app.dashboard(user=None)
        self.assertTrue(changed)
        self.assertEqual(result[0]['stock']['quantity'],'100')
        self.assertEqual(app.dashboard(user=None)[0]['stock']['quantity'],'200')

    def test_backup_verification_status_and_failure_preserve_previous_copy(self):
        package=self.package_and_product()
        with patch.object(app,'local_now',return_value=datetime(2026,1,10)):
            app.backup_database()
        status=self.client.get('/api/settings',headers=self.admin).json()['backup_status']
        self.assertTrue(status['available'])
        self.assertEqual(status['backup_day'],'2026-01-10')
        self.assertTrue(status['last_verified_at'])
        self.assertGreater(status['size_bytes'],0)
        self.assertEqual(self.client.get('/api/settings',headers=self.worker).status_code,403)
        old=app.DATA/'backups'/'packaging-2026-01-10-00.sqlite3'
        self.assertTrue(old.exists())
        with patch.object(app,'local_now',return_value=datetime(2026,1,11)),patch.object(app,'verify_backup',side_effect=app.sqlite3.DatabaseError('test')):
            with self.assertRaises(app.sqlite3.DatabaseError): app.backup_database()
        status=self.client.get('/api/settings',headers=self.admin).json()['backup_status']
        self.assertTrue(status['available'])
        self.assertEqual(status['backup_day'],'2026-01-10')
        self.assertTrue(status['last_error_at'])
        self.assertFalse((app.DATA/'backups'/'packaging-2026-01-11-00.sqlite3').exists())
        self.assertFalse(list((app.DATA/'backups').glob('packaging-2026-01-11-00-*.tmp')))
        missing=Path(self.tmp.name)/'missing-source.sqlite3'
        with patch.object(app,'DB',missing),patch.object(app,'local_now',return_value=datetime(2026,1,12)):
            with self.assertRaises(app.sqlite3.OperationalError): app.backup_database()
        self.assertFalse(missing.exists())
        self.assertFalse((app.DATA/'backups'/'packaging-2026-01-12-00.sqlite3').exists())
        with closing(app.sqlite3.connect(old)) as restored:
            self.assertEqual(restored.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            self.assertEqual(restored.execute('SELECT name FROM packaging WHERE id=?',(package,)).fetchone()[0],'Коробка')
        old.unlink()
        self.assertFalse(self.client.get('/api/settings',headers=self.admin).json()['backup_status']['available'])

    def test_backup_failure_does_not_block_notification_checks(self):
        with app.database() as db:
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('telegram_time','09:00')")
        with patch.object(app.stop_scheduler,'wait',side_effect=[False,True]),patch.object(app,'local_now',return_value=datetime(2026,1,1,2)),patch.object(app,'backup_database',side_effect=OSError('disk')),patch.object(app,'check_notifications') as check:
            with self.assertLogs('packaging_tracker',level='ERROR'):
                app.scheduler_loop()
        self.assertEqual(check.call_count,2)

    def test_backup_restores_application_data_in_separate_database(self):
        package=self.package_and_product();day='2026-01-10'
        with patch.object(app,'local_now',return_value=datetime(2026,1,10)):
            self.client.post('/api/stocktakes',headers=self.worker,json={'day':day,'items':[{'packaging_id':package,'quantity':50}]})
            self.client.post('/api/orders',headers=self.admin,json={'packaging_id':package,'quantity':30,'day':day})
            app.backup_database()
            self.client.post('/api/packaging',headers=self.admin,json={'name':'Добавлена после копии'})
            restored=Path(self.tmp.name)/'restored.sqlite3'
            shutil.copyfile(app.DATA/'backups'/'packaging-2026-01-10-00.sqlite3',restored)
            with patch.object(app,'DB',restored):
                dashboard=self.client.get('/api/dashboard',headers=self.admin).json()
                self.assertEqual(len(dashboard),1)
                self.assertEqual((dashboard[0]['name'],dashboard[0]['stock']['quantity']),('Коробка','50'))
                self.assertEqual(dashboard[0]['orders'][0]['remaining'],'30')
            self.assertEqual(len(self.client.get('/api/dashboard',headers=self.admin).json()),2)

    def test_backup_copies_each_half_day_without_replacing_existing(self):
        package=self.package_and_product()
        backups=app.DATA/'backups'
        with patch.object(app,'local_now',return_value=datetime(2026,1,10,11,59)):
            app.backup_database()
            first=backups/'packaging-2026-01-10-00.sqlite3'
            first_bytes=first.read_bytes()
            with app.database() as db: db.execute("UPDATE packaging SET name='Изменена' WHERE id=?",(package,))
            app.backup_database()
            self.assertEqual(first.read_bytes(),first_bytes)
        with patch.object(app,'local_now',return_value=datetime(2026,1,10,12,0)):
            app.backup_database()
        second=backups/'packaging-2026-01-10-12.sqlite3'
        self.assertTrue(second.exists())
        with closing(app.sqlite3.connect(first)) as db:
            self.assertEqual(db.execute('SELECT name FROM packaging WHERE id=?',(package,)).fetchone()[0],'Коробка')
        with closing(app.sqlite3.connect(second)) as db:
            self.assertEqual(db.execute('SELECT name FROM packaging WHERE id=?',(package,)).fetchone()[0],'Изменена')
        status=self.client.get('/api/settings',headers=self.admin).json()['backup_status']
        self.assertEqual(status['backup_file'],second.name)
        self.assertTrue(status['available'])

    def test_backup_keeps_current_snapshot_and_leaves_unowned_files(self):
        backup_dir=app.DATA/'backups';backup_dir.mkdir()
        for day in range(1,15):
            (backup_dir/f'packaging-2026-02-{day:02d}-00.sqlite3').write_bytes(b'test')
        personal=backup_dir/'packaging-personal.sqlite3';personal.write_bytes(b'keep')
        with patch.object(app,'local_now',return_value=datetime(2026,1,1,0)):
            app.backup_database()
        current=backup_dir/'packaging-2026-01-01-00.sqlite3'
        self.assertTrue(current.exists())
        self.assertEqual(len([p for p in backup_dir.glob('packaging-*.sqlite3') if p!=personal]),14)
        self.assertEqual(personal.read_bytes(),b'keep')

    def test_legacy_backup_status_and_staleness(self):
        backup_dir=app.DATA/'backups';backup_dir.mkdir()
        (backup_dir/'packaging-2000-01-01.sqlite3').write_bytes(b'legacy')
        (app.DATA/'backup-status.json').write_text('{"backup_day":"2000-01-01","last_verified_at":"2000-01-01T00:00:00+00:00"}',encoding='utf-8')
        status=self.client.get('/api/settings',headers=self.admin).json()['backup_status']
        self.assertTrue(status['available'])
        self.assertTrue(status['stale'])

    def test_scheduler_backs_off_failed_copies_but_keeps_checking_notifications(self):
        with patch.object(app.stop_scheduler,'wait',side_effect=[False,False,True]),patch.object(app,'local_now',return_value=datetime(2026,1,1,2)),patch.object(app.time,'monotonic',return_value=100),patch.object(app,'backup_database',side_effect=OSError('disk')) as backup,patch.object(app,'check_notifications') as check:
            with self.assertLogs('packaging_tracker',level='ERROR'):
                app.scheduler_loop()
        self.assertEqual(backup.call_count,1)
        self.assertEqual(check.call_count,3)
    def test_role_management_is_admin_only_and_persists_permissions(self):
        self.assertEqual(self.client.get('/api/roles',headers=self.worker).status_code,403)
        roles=self.client.get('/api/roles',headers=self.admin).json()
        warehouse=next(x for x in roles['roles'] if x['system_key']=='warehouse')
        self.assertTrue({'view','stocktake','delivery','processing_view','processing_edit'}.issubset(warehouse['permissions']))
        role={'name':'Тестовая роль','permissions':['view','orders_create','price_history','prices']}
        self.assertEqual(self.client.post('/api/roles',headers=self.worker,json=role).status_code,403)
        created=self.client.post('/api/roles',headers=self.admin,json=role)
        self.assertEqual(created.status_code,201)
        self.assertEqual(self.client.post('/api/roles',headers=self.admin,json=role).status_code,409)
        role_id=created.json()['id']
        self.assertEqual(self.client.put(f'/api/roles/{role_id}',headers=self.admin,json={'name':'Тестовая роль','permissions':['unknown']}).status_code,422)
        self.assertEqual(self.client.put(f'/api/roles/{role_id}',headers=self.admin,json={'name':'Тестовая роль','permissions':['view']}).status_code,200)
        app.initialize()
        roles=self.client.get('/api/roles',headers=self.admin).json()['roles']
        self.assertEqual(next(x for x in roles if x['id']==role_id)['permissions'],['view'])

    def test_default_roles_enforce_actions_and_hide_payments(self):
        roles=self.client.get('/api/roles',headers=self.admin).json()['roles']
        buyer=next(x for x in roles if x['system_key']=='buyer')
        self.assertEqual(self.client.post('/api/users',headers=self.admin,json={'login':'buyer','password':'1234','role':f"role:{buyer['id']}"}).status_code,201)
        buyer_headers=self.headers('buyer','1234')
        package=self.package_and_product();day=date.today().isoformat()
        order={'packaging_id':package,'quantity':10,'day':day}
        self.assertEqual(self.client.post('/api/orders',headers=self.market,json=order).status_code,403)
        created=self.client.post('/api/orders',headers=buyer_headers,json=order)
        self.assertEqual(created.status_code,201)
        self.assertEqual(self.client.put(f"/api/orders/{created.json()['id']}",headers=buyer_headers,json=order).status_code,403)
        self.assertEqual(self.client.post('/api/payments',headers=buyer_headers,json={'day':day,'amount':'12'}).status_code,201)
        finance=self.client.get('/api/finance',headers=self.market).json()
        self.assertEqual(finance['payments'],[])
        self.assertIsNone(finance['debt'])
        self.assertEqual(self.client.get('/api/export/payments.xlsx',headers=self.market).status_code,403)
        self.assertEqual(self.client.get('/api/prices',headers=self.market).status_code,403)
        self.assertEqual(self.client.get('/api/audit',headers=self.market).status_code,403)
        self.assertEqual(self.client.post('/api/import/plans?apply=true',headers=self.market).status_code,403)
        self.assertEqual(self.client.get('/api/prices',headers=buyer_headers).status_code,200)
        assignment=[{'sku':'new-sku','name':'Новый товар','packaging_id':package,'expected_packaging_id':None}]
        self.assertEqual(self.client.post('/api/products/assign-skus',headers=self.market,json=assignment).status_code,403)
        self.assertEqual(self.client.post('/api/products/assign-skus',headers=self.worker,json=assignment).status_code,200)
        row=self.client.get('/api/dashboard',headers=buyer_headers).json()[0]
        data={key:row[key] for key in ('name','status','category','note','moq','initial_price','monthly_consumption')}
        changed={**data,'status':'archived','name':'Другое название'}
        self.assertEqual(self.client.put(f'/api/packaging/{package}',headers=buyer_headers,json=changed).status_code,403)
        self.assertEqual(self.client.put(f'/api/packaging/{package}',headers=buyer_headers,json={**data,'status':'archived'}).status_code,200)
        self.assertEqual(self.client.put(f'/api/packaging/{package}',headers=buyer_headers,json=data).status_code,403)

    def test_role_changes_end_sessions_and_apply_new_permissions(self):
        roles=self.client.get('/api/roles',headers=self.admin).json()['roles']
        role=next(x for x in roles if x['system_key']=='marketplaces')
        self.assertEqual(self.client.get('/api/prices',headers=self.market).status_code,403)
        changed={'name':role['name'],'permissions':['view','price_history']}
        self.assertEqual(self.client.put(f"/api/roles/{role['id']}",headers=self.admin,json=changed).status_code,200)
        self.assertEqual(self.client.get('/api/me',headers=self.market).status_code,401)
        self.assertEqual(self.client.get('/api/prices',headers=self.headers('market','1234')).status_code,200)

    def test_interface_assets_are_versioned_and_revalidated(self):
        page=self.client.get('/')
        self.assertEqual(page.headers['cache-control'],'no-store')
        self.assertIn(f'static/app.js?v={app.app.version}',page.text)
        self.assertIn(f'static/app.css?v={app.app.version}',page.text)
        self.assertEqual(self.client.get('/static/app.js?v='+app.app.version).headers['cache-control'],'no-cache')

    def test_shortage_notification_includes_plan_shortage(self):
        from urllib.parse import parse_qs
        package=self.package_and_product();today=date.today().isoformat()
        self.client.post('/api/stocktakes',headers=self.worker,json={'day':today,'items':[{'packaging_id':package,'quantity':150}]})
        with app.database() as db:
            db.execute('INSERT INTO mp_plans(imported_at,packaging_id,ozon,wb,plan_day) VALUES(?,?,?,?,?)',('2026-01-01',package,'70','150',today))
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('telegram_token','fake-token'),('telegram_chat','123'),('telegram_topic_id','42')")
        row=self.client.get('/api/dashboard',headers=self.admin).json()[0]
        self.assertEqual(row['coverage'],'shortage')
        self.assertTrue(row['critical'])
        self.assertEqual(row['orders'],[])
        class FakeResponse:
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def read(self,*args): return b'{"ok":true}'
        with patch('urllib.request.urlopen',return_value=FakeResponse()) as send:
            app.check_notifications()
            payload=parse_qs(send.call_args.args[0].data.decode())
            self.assertIn('Расчётный остаток на сегодня: 150 шт. · потребность до конца плана: 220 шт.',payload['text'][0])
            self.assertIn('Заявка: нет.',payload['text'][0])
            self.assertEqual(payload['message_thread_id'],['42'])
            app.check_notifications()
            self.assertEqual(send.call_count,1)
            self.client.post('/api/orders',headers=self.admin,json={'packaging_id':package,'quantity':1,'day':today})
            app.check_notifications(daily=True)
            self.assertEqual(send.call_count,1)

    def test_notification_format_rounds_and_batches_multiple_items(self):
        from urllib.parse import parse_qs
        packages=[self.client.post('/api/packaging',headers=self.admin,json={'name':f'Коробка {i}'}).json()['id'] for i in range(25)]
        with app.database() as db:
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('telegram_token','fake-token'),('telegram_chat','123')")
        items=[{'id':pid,'name':f'Коробка {i}\nтипография '+('А'*170),'critical':True,'orders':([{'day':'2026-01-01','remaining':'1250'}] if i==0 else []),'forecast':'-866.6666666666667','monthly_consumption':'2000'} for i,pid in enumerate(packages)]
        class FakeResponse:
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def read(self,*args): return b'{"ok":true}'
        with patch.object(app,'dashboard',return_value=items),patch('urllib.request.urlopen',return_value=FakeResponse()) as send:
            app.check_notifications()
            texts=[parse_qs(call.args[0].data.decode())['text'][0] for call in send.call_args_list]
        self.assertGreater(len(texts),1)
        self.assertTrue(all(len(text)<=3800 for text in texts))
        joined='\n'.join(texts)
        self.assertEqual(joined.count('• Коробка '),25)
        self.assertIn('Коробка 0 типография',joined)
        self.assertIn('Прогноз: -867 шт.',joined)
        self.assertIn('Заявка: 1 250 шт. от 2026-01-01',joined)
        self.assertIn('Заявка: нет.',joined)
        self.assertEqual(app.notification_number('-0.49'),'0')

    def test_test_telegram_notification_uses_saved_topic_and_reports_failure(self):
        with app.database() as db:
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('telegram_token','fake-token'),('telegram_chat','123'),('telegram_topic_id','42')")
        with patch.object(app,'send_telegram_message') as send:
            self.assertEqual(self.client.post('/api/notifications/test',headers=self.worker).status_code,403)
            self.assertEqual(self.client.post('/api/notifications/test',headers=self.admin).status_code,200)
            self.assertEqual(send.call_args.args[:3],('fake-token','123','42'))
            send.side_effect=app.TelegramError('Ошибка проверки Telegram')
            result=self.client.post('/api/notifications/test',headers=self.admin)
            self.assertEqual(result.status_code,502)
            self.assertEqual(result.json()['detail'],'Ошибка проверки Telegram')

    def test_failed_telegram_send_retries_and_hides_token(self):
        from urllib.error import HTTPError
        package=self.package_and_product()
        with app.database() as db:
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('telegram_token','secret-token'),('telegram_chat','123')")
        item={'id':package,'name':'Коробка','critical':True,'orders':[],'forecast':'-1','monthly_consumption':'10'}
        error=HTTPError('https://api.telegram.org/botsecret-token/sendMessage',400,'Bad Request',None,None)
        with patch.object(app,'dashboard',return_value=[item]), patch('urllib.request.urlopen',side_effect=error) as send:
            app.check_notifications()
            app.check_notifications()
            self.assertEqual(send.call_count,2)
            with app.database() as db:
                self.assertIsNone(db.execute('SELECT * FROM notification_state WHERE packaging_id=?',(package,)).fetchone())
            result=self.client.post('/api/notifications/test',headers=self.admin)
            self.assertEqual(result.status_code,502)
            self.assertNotIn('secret-token',result.text)

    def test_telegram_topic_settings_validate_and_remain_backward_compatible(self):
        settings={'opening_debt':'0','telegram_chat':'-100123','telegram_topic_id':'42','telegram_time':'09:00','google_url':''}
        self.assertEqual(self.client.put('/api/settings',headers=self.admin,json=settings).status_code,200)
        package=self.package_and_product()
        with app.database() as db:
            db.execute("INSERT INTO notification_state(packaging_id,critical,last_sent_day) VALUES(?,1,'2026-01-01')",(package,))
        self.assertEqual(self.client.put('/api/settings',headers=self.admin,json={**settings,'telegram_topic_id':'43'}).status_code,200)
        with app.database() as db:
            self.assertEqual(db.execute('SELECT critical FROM notification_state WHERE packaging_id=?',(package,)).fetchone()['critical'],0)
        settings['telegram_topic_id']='43'
        self.assertEqual(self.client.get('/api/settings',headers=self.admin).json()['telegram_topic_id'],'43')
        for invalid in ['-1','0','abc','1.5']:
            self.assertEqual(self.client.put('/api/settings',headers=self.admin,json={**settings,'telegram_topic_id':invalid}).status_code,422)
        legacy={key:value for key,value in settings.items() if key!='telegram_topic_id'}
        self.assertEqual(self.client.put('/api/settings',headers=self.admin,json=legacy).status_code,200)
        self.assertEqual(self.client.get('/api/settings',headers=self.admin).json()['telegram_topic_id'],'43')
        self.assertEqual(self.client.put('/api/settings',headers=self.admin,json={**settings,'telegram_topic_id':''}).status_code,200)
        self.assertEqual(self.client.get('/api/settings',headers=self.admin).json()['telegram_topic_id'],'')

    def test_sales_preview_and_apply_sum_by_packaging(self):
        pid=self.package_and_product()
        book=Workbook(); sheet=book.active
        sheet.cell(13,1,'Артикул');sheet.cell(13,3,'Номенклатура')
        sheet.cell(14,1,123);sheet.cell(14,3,'Товар')
        for col,val in [(10,0),(14,10),(16,20),(18,30)]: sheet.cell(14,col,val)
        upload={'file':('sales.xlsx',workbook_bytes(book),'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')}
        preview=self.client.post('/api/import/sales?months=12',headers=self.admin,files=upload).json()
        self.assertEqual(preview['changes'][0]['new'],'18.75')
        self.assertEqual(self.client.get('/api/dashboard',headers=self.admin).json()[0]['monthly_consumption'],'0')
        self.assertEqual(self.client.post('/api/import/sales?months=12&apply=true',headers=self.admin,files=upload).status_code,422)
        self.assertEqual(self.client.post('/api/import/sales?months=12&apply=true&source_hash='+preview['source_hash'],headers=self.admin,files=upload).status_code,200)
        dashboard=self.client.get('/api/dashboard',headers=self.admin).json()
        self.assertEqual(next(p for p in dashboard if p['id']==pid)['monthly_consumption'],'18.75')

    def test_reference_import_uses_sku_for_rename_and_rejects_ambiguous_rows(self):
        package=self.package_and_product()
        book=Workbook(); sheet=book.active
        sheet.append(['Артикул','Наименование товара'])
        sheet.append(['123','Новое название'])
        sheet.append(['999','Товар'])
        sheet.append(['777','Первое имя'])
        sheet.append(['777','Второе имя'])
        upload={'file':('products.xlsx',workbook_bytes(book),'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')}
        preview=self.client.post('/api/import/products',headers=self.admin,files=upload).json()
        self.assertEqual([(x['field'],x['old'],x['new']) for x in preview['changes']],[('name','Товар','Новое название')])
        self.assertEqual(len(preview['issues']),3)
        self.assertEqual(self.client.get('/api/dashboard',headers=self.admin).json()[0]['products'][0]['name'],'Товар')
        self.assertEqual(self.client.post('/api/import/products?apply=true',headers=self.admin,files=upload).status_code,422)
        self.assertEqual(self.client.post('/api/import/products?apply=true&source_hash='+preview['source_hash'],headers=self.admin,files=upload).status_code,200)
        product=self.client.get('/api/dashboard',headers=self.admin).json()[0]['products'][0]
        self.assertEqual((product['name'],product['sku']),('Новое название','123'))
        self.assertEqual(product['id'],1)

    def test_reference_import_still_links_missing_sku_by_unique_name(self):
        package=self.client.post('/api/packaging',headers=self.admin,json={'name':'Коробка'}).json()['id']
        self.client.post('/api/products',headers=self.admin,json={'name':'Без артикула','packaging_id':package})
        book=Workbook(); sheet=book.active; sheet.append(['Артикул','Наименование товара']); sheet.append(['567','Без артикула'])
        upload={'file':('products.xlsx',workbook_bytes(book),'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')}
        preview=self.client.post('/api/import/products',headers=self.admin,files=upload).json()
        self.assertEqual(self.client.post('/api/import/products?apply=true&source_hash='+preview['source_hash'],headers=self.admin,files=upload).status_code,200)
        self.assertEqual(self.client.get('/api/dashboard',headers=self.admin).json()[0]['products'][0]['sku'],'567')

    def test_reference_and_sales_import_reject_changed_data_or_files(self):
        package=self.package_and_product()
        sales=Workbook(); sheet=sales.active
        sheet.cell(13,1,'Артикул');sheet.cell(13,3,'Номенклатура');sheet.cell(14,1,'123');sheet.cell(14,3,'Товар');sheet.cell(14,10,10)
        upload={'file':('sales.xlsx',workbook_bytes(sales),'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')}
        preview=self.client.post('/api/import/sales',headers=self.admin,files=upload).json()
        with app.database() as db: db.execute("UPDATE packaging SET monthly_consumption='5' WHERE id=?",(package,))
        self.assertEqual(self.client.post('/api/import/sales?apply=true&source_hash='+preview['source_hash'],headers=self.admin,files=upload).status_code,409)
        self.assertEqual(self.client.get('/api/dashboard',headers=self.admin).json()[0]['monthly_consumption'],'5')
        preview=self.client.post('/api/import/sales',headers=self.admin,files=upload).json()
        sheet.cell(14,10,20)
        changed={'file':('sales.xlsx',workbook_bytes(sales),'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')}
        self.assertEqual(self.client.post('/api/import/sales?apply=true&source_hash='+preview['source_hash'],headers=self.admin,files=changed).status_code,409)
        self.assertEqual(self.client.get('/api/dashboard',headers=self.admin).json()[0]['monthly_consumption'],'5')
        products=Workbook();sheet=products.active;sheet.append(['Артикул','Наименование товара']);sheet.append(['123','Новое имя'])
        ref={'file':('products.xlsx',workbook_bytes(products),'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')}
        preview=self.client.post('/api/import/products',headers=self.admin,files=ref).json()
        with app.database() as db: db.execute("UPDATE products SET name='Другое имя' WHERE sku='123'")
        self.assertEqual(self.client.post('/api/import/products?apply=true&source_hash='+preview['source_hash'],headers=self.admin,files=ref).status_code,409)
        self.assertEqual(self.client.get('/api/dashboard',headers=self.admin).json()[0]['products'][0]['name'],'Другое имя')
        updated=self.client.post('/api/import/products',headers=self.admin,files=ref).json()
        self.assertEqual(self.client.post('/api/import/products?apply=true&source_hash='+updated['source_hash'],headers=self.admin,files=ref).status_code,200)
        self.assertEqual(self.client.get('/api/dashboard',headers=self.admin).json()[0]['products'][0]['name'],'Новое имя')

    def test_sales_name_fallback_accepts_multiple_skus_for_same_packaging(self):
        pid=self.package_and_product()
        self.client.post('/api/products/assign-skus',headers=self.admin,json=[{'name':'Товар','sku':'456','packaging_id':pid}])
        book=Workbook();sheet=book.active
        sheet.cell(13,1,'Артикул');sheet.cell(13,3,'Номенклатура')
        sheet.cell(14,1,'unknown');sheet.cell(14,3,'Товар');sheet.cell(14,10,10)
        upload={'file':('sales.xlsx',workbook_bytes(book),'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')}
        preview=self.client.post('/api/import/sales',headers=self.admin,files=upload).json()
        self.assertEqual(preview['unmatched'],[])
        self.assertEqual(preview['changes'][0]['new'],'10.00')

    def test_public_plan_uses_sku_and_ignores_total_column(self):
        self.package_and_product()
        settings={'opening_debt':'0','telegram_chat':'','telegram_time':'09:00','google_url':'https://docs.google.com/spreadsheets/d/example/edit'}
        self.assertEqual(self.client.put('/api/settings',headers=self.admin,json=settings).status_code,200)
        book=Workbook();sheet=book.active;sheet.title='план '
        sheet.append(['коробка','артикул','название товара','план озон','план вб','итого план'])
        sheet.append(['',123.0,'Товар',4,7,999])
        data=workbook_bytes(book)
        class FakeResponse:
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def read(self,*args): return data
        with patch('urllib.request.urlopen',return_value=FakeResponse()):
            preview=self.client.post('/api/import/plans',headers=self.admin).json()
            self.assertEqual(preview['changes'][0]['total'],'11')
            self.assertEqual(self.client.post('/api/import/plans?apply=true&plan_day='+date.today().isoformat(),headers=self.admin).status_code,422)
            response=self.client.post('/api/import/plans?apply=true&plan_day='+date.today().isoformat()+'&source_hash='+preview['source_hash'],headers=self.admin)
            self.assertEqual(response.status_code,200)
            self.assertEqual(self.client.post('/api/import/plans?apply=true&plan_day='+date.today().isoformat()+'&source_hash='+preview['source_hash'],headers=self.admin).status_code,409)
            self.assertEqual(self.client.get('/api/dashboard',headers=self.admin).json()[0]['plan']['total'],'11')
            self.assertEqual(self.client.post('/api/import/plans?apply=true&plan_day='+date.today().isoformat()+'&source_hash=wrong',headers=self.admin).status_code,409)

    def test_explicit_sku_assignment_is_atomic_and_improves_plan_matching(self):
        first=self.package_and_product()
        second=self.client.post('/api/packaging',headers=self.admin,json={'name':'Другая коробка'}).json()['id']
        self.client.post('/api/products',headers=self.admin,json={'name':'Без артикула','packaging_id':first})
        assignment=[{'name':'Без артикула','sku':'456','packaging_id':first},{'name':'Новый товар','sku':'789','packaging_id':second}]
        self.assertEqual(self.client.post('/api/products/assign-skus',headers=self.market,json=assignment).status_code,403)
        result=self.client.post('/api/products/assign-skus',headers=self.admin,json=assignment)
        self.assertEqual(result.status_code,200)
        dashboard=self.client.get('/api/dashboard',headers=self.admin).json()
        first_items=next(p['products'] for p in dashboard if p['id']==first)
        self.assertEqual(sum(p['name']=='Без артикула' for p in first_items),1)
        self.assertEqual(next(p['sku'] for p in first_items if p['name']=='Без артикула'),'456')
        self.assertEqual(self.client.post('/api/products/assign-skus',headers=self.admin,json=assignment).json()['created_or_updated'],[])
        conflict=[{'name':'Промежуточный','sku':'999','packaging_id':first},{'name':'Неверная связь','sku':'789','packaging_id':first}]
        self.assertEqual(self.client.post('/api/products/assign-skus',headers=self.admin,json=conflict).status_code,409)
        dashboard=self.client.get('/api/dashboard',headers=self.admin).json()
        self.assertNotIn('999',[p['sku'] for box in dashboard for p in box['products']])

    def test_move_existing_product_checks_original_packaging(self):
        first=self.package_and_product()
        second=self.client.post('/api/packaging',headers=self.admin,json={'name':'Вторая коробка'}).json()['id']
        product=next(p for p in self.client.get('/api/dashboard',headers=self.admin).json() if p['id']==first)['products'][0]
        move={'packaging_id':second,'expected_packaging_id':first}
        self.assertEqual(self.client.post(f"/api/products/{product['id']}/move",headers=self.market,json=move).status_code,403)
        self.assertEqual(self.client.post(f"/api/products/{product['id']}/move",headers=self.admin,json=move).status_code,200)
        self.assertEqual(self.client.post(f"/api/products/{product['id']}/move",headers=self.admin,json=move).status_code,409)
        boxes=self.client.get('/api/dashboard',headers=self.admin).json()
        self.assertEqual(next(p for p in boxes if p['id']==second)['products'][0]['sku'],'123')

    def test_detach_preserves_package_product_and_reassignment(self):
        first=self.package_and_product()
        second=self.client.post('/api/packaging',headers=self.admin,json={'name':'Вторая коробка'}).json()['id']
        product=next(p for p in self.client.get('/api/dashboard',headers=self.admin).json() if p['id']==first)['products'][0]
        self.assertEqual(self.client.delete(f"/api/products/{product['id']}",headers=self.worker).status_code,403)
        self.assertEqual(self.client.delete(f"/api/products/{product['id']}",headers=self.admin).status_code,200)
        boxes=self.client.get('/api/dashboard',headers=self.admin).json()
        self.assertEqual(next(p for p in boxes if p['id']==first)['products'],[])
        unassigned=self.client.get('/api/products/unassigned',headers=self.admin).json()
        self.assertEqual([(p['id'],p['sku'],p['packaging_id']) for p in unassigned],[(product['id'],'123',None)])
        move={'packaging_id':second,'expected_packaging_id':None}
        self.assertEqual(self.client.post(f"/api/products/{product['id']}/move",headers=self.admin,json=move).status_code,200)
        self.assertEqual(self.client.get('/api/products/unassigned',headers=self.admin).json(),[])
        boxes=self.client.get('/api/dashboard',headers=self.admin).json()
        self.assertEqual(next(p for p in boxes if p['id']==second)['products'][0]['id'],product['id'])

    def test_legacy_products_migration_preserves_data_and_indexes(self):
        first=self.package_and_product()
        with app.database() as db:
            db.execute('ALTER TABLE products RENAME TO new_products')
            db.execute("CREATE TABLE products(id INTEGER PRIMARY KEY, name TEXT NOT NULL, sku TEXT, packaging_id INTEGER NOT NULL REFERENCES packaging(id), note TEXT NOT NULL DEFAULT '')")
            db.execute('INSERT INTO products(id,name,sku,packaging_id,note) SELECT id,name,sku,packaging_id,note FROM new_products')
            db.execute('DROP TABLE new_products')
        app.initialize()
        with app.database() as db:
            row=db.execute('SELECT * FROM products').fetchone()
            self.assertEqual((row['sku'],row['packaging_id']),('123',first))
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(),[])
            self.assertEqual(len(db.execute("SELECT name FROM sqlite_master WHERE type='index' AND name IN ('products_sku','products_sku_nocase')").fetchall()),2)
            db.execute('UPDATE products SET packaging_id=NULL WHERE id=?',(row['id'],))

    def test_schema_upgrade_creates_verified_copy_and_restart_is_idempotent(self):
        package=self.package_and_product()
        with app.database() as db:
            db.execute('DROP TABLE delivery_requests')
            db.execute('PRAGMA user_version=0')
        app.initialize()
        copies=list((app.DATA/'backups'/'migrations').glob('before-v0-to-v1-*.sqlite3'))
        self.assertEqual(len(copies),1)
        with closing(app.sqlite3.connect(copies[0])) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT name FROM packaging WHERE id=?',(package,)).fetchone()[0],'Коробка')
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='delivery_requests'").fetchone())
        with app.database() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0],app.SCHEMA_VERSION)
            self.assertIsNotNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='delivery_requests'").fetchone())
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(),[])
        app.initialize()
        self.assertEqual(len(list((app.DATA/'backups'/'migrations').glob('*.sqlite3'))),1)
        settings=self.client.get('/api/settings',headers=self.admin).json()
        self.assertEqual((settings['schema_version'],settings['migration_backups']),(app.SCHEMA_VERSION,1))

    def test_failed_schema_migration_rolls_back_after_creating_copy(self):
        package=self.package_and_product()
        with app.database() as db: db.execute('PRAGMA user_version=0')
        def interrupted(db,_script):
            db.execute('CREATE TABLE migration_test_partial(value TEXT)')
            db.execute("UPDATE packaging SET name='Несохранённое изменение' WHERE id=?",(package,))
            raise RuntimeError('test interruption')
        with patch.object(app,'execute_schema',side_effect=interrupted):
            with self.assertRaises(RuntimeError): app.initialize()
        with app.database() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0],0)
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='migration_test_partial'").fetchone())
            self.assertEqual(db.execute('SELECT name FROM packaging WHERE id=?',(package,)).fetchone()['name'],'Коробка')
        copies=list((app.DATA/'backups'/'migrations').glob('*.sqlite3'))
        self.assertEqual(len(copies),1)
        with closing(app.sqlite3.connect(copies[0])) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            self.assertEqual(db.execute('SELECT name FROM packaging WHERE id=?',(package,)).fetchone()[0],'Коробка')

    def test_missing_migration_backup_or_newer_schema_stops_without_changes(self):
        package=self.package_and_product()
        with app.database() as db:
            db.execute('DROP TABLE delivery_requests')
            db.execute('PRAGMA user_version=0')
        with patch.object(app,'backup_before_migration',side_effect=OSError('backup unavailable')):
            with self.assertRaises(OSError): app.initialize()
        with app.database() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='delivery_requests'").fetchone())
            self.assertEqual(db.execute('SELECT name FROM packaging WHERE id=?',(package,)).fetchone()['name'],'Коробка')
            db.execute(f'PRAGMA user_version={app.SCHEMA_VERSION+1}')
        with self.assertRaisesRegex(RuntimeError,'более новой версией'): app.initialize()
        with app.database() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0],app.SCHEMA_VERSION+1)
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='delivery_requests'").fetchone())

    def test_incomplete_pre_migration_copy_is_not_published(self):
        self.package_and_product()
        with self.assertRaises(app.sqlite3.DatabaseError):
            app.backup_before_migration({'not_the_actual_schema'},0)
        backup_dir=app.DATA/'backups'/'migrations'
        self.assertEqual(list(backup_dir.iterdir()),[])

    def test_schema_upgrade_reserves_writer_before_copy(self):
        package=self.package_and_product()
        with app.database() as db: db.execute('PRAGMA user_version=0')
        original=app.backup_before_migration
        def checked_backup(tables,version):
            with closing(app.sqlite3.connect(app.DB,timeout=0.1)) as writer:
                with self.assertRaises(app.sqlite3.OperationalError):
                    writer.execute("UPDATE packaging SET name='Конкурирующее изменение' WHERE id=?",(package,))
            return original(tables,version)
        with patch.object(app,'backup_before_migration',side_effect=checked_backup): app.initialize()
        with app.database() as db:
            self.assertEqual(db.execute('SELECT name FROM packaging WHERE id=?',(package,)).fetchone()['name'],'Коробка')

    def test_detached_product_can_be_assigned_from_plan_import(self):
        package=self.package_and_product()
        product=self.client.get('/api/dashboard',headers=self.admin).json()[0]['products'][0]
        self.client.delete(f"/api/products/{product['id']}",headers=self.admin)
        self.client.put('/api/settings',headers=self.admin,json={'opening_debt':'0','telegram_chat':'','telegram_time':'09:00','google_url':'https://docs.google.com/spreadsheets/d/example/edit'})
        book=Workbook(); sheet=book.active; sheet.title='план '
        sheet.append(['коробка','артикул','название товара','план озон','план вб','итого план'])
        sheet.append(['Коробка',123,'Товар',4,7,11])
        data=workbook_bytes(book)
        class FakeResponse:
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def read(self,*args): return data
        with patch('urllib.request.urlopen',return_value=FakeResponse()):
            issue=self.client.post('/api/import/plans',headers=self.admin).json()['unmatched'][0]
            self.assertTrue(issue['linkable'])
            assignment=[{'name':'Товар','sku':'123','packaging_id':package,'expected_packaging_id':None}]
            self.assertEqual(self.client.post('/api/products/assign-skus',headers=self.admin,json=assignment).status_code,200)
            preview=self.client.post('/api/import/plans',headers=self.admin).json()
            self.assertEqual(preview['changes'][0]['total'],'11')
            self.assertEqual(preview['unmatched'],[])
            self.assertEqual(self.client.get('/api/dashboard',headers=self.admin).json()[0]['products'][0]['id'],product['id'])

    def test_batch_and_no_packaging_persist_through_plan_import_and_can_be_reversed(self):
        package=self.package_and_product()
        self.client.put('/api/settings',headers=self.admin,json={'opening_debt':'0','google_url':'https://docs.google.com/spreadsheets/d/example/edit'})
        book=Workbook(); sheet=book.active; sheet.title='план '
        sheet.append(['коробка','артикул','название товара','план озон','план вб','итого план'])
        sheet.append(['Коробка',111,'Товар один',4,7,11]); sheet.append(['Коробка',222,'Товар два',2,3,5]); sheet.append(['',333,'Без упаковки',1,2,3])
        data=workbook_bytes(book)
        class FakeResponse:
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def read(self,*args): return data
        batch=[{'name':'Товар один','sku':'111','packaging_id':package},{'name':'Товар два','sku':'222','packaging_id':package},{'name':'Без упаковки','sku':'333','packaging_id':None,'no_packaging':True}]
        self.assertEqual(self.client.post('/api/products/assign-skus',headers=self.market,json=batch).status_code,403)
        with patch('urllib.request.urlopen',return_value=FakeResponse()):
            before=self.client.post('/api/import/plans?include_all=true',headers=self.admin).json()
            self.assertEqual(len(before['unmatched']),3)
            by_sku={row['sku']:row for row in before['unmatched']}
            self.assertEqual(by_sku['111']['table_packaging_id'],package)
            self.assertEqual(by_sku['222']['table_packaging_id'],package)
            self.assertIsNone(by_sku['333']['table_packaging_id'])
            self.assertEqual(self.client.post('/api/products/assign-skus',headers=self.admin,json=batch).status_code,200)
            after=self.client.post('/api/import/plans?include_all=true',headers=self.admin).json()
            self.assertEqual(after['unmatched'],[])
            self.assertEqual(after['changes'][0]['total'],'16')
            self.assertEqual(self.client.post('/api/import/plans?apply=true&plan_day='+date.today().isoformat()+'&source_hash='+before['source_hash'],headers=self.admin).status_code,409)
            unassigned=self.client.get('/api/products/unassigned',headers=self.admin).json()
            no_box=next(p for p in unassigned if p['sku']=='333')
            self.assertEqual(no_box['no_packaging'],1)
            self.assertEqual(len(self.client.get('/api/dashboard',headers=self.admin).json()),1)
            self.assertEqual(self.client.post(f"/api/products/{no_box['id']}/move",headers=self.admin,json={'packaging_id':package,'expected_packaging_id':None}).status_code,200)
            preview=self.client.post('/api/import/plans?include_all=true',headers=self.admin).json()
            self.assertEqual(preview['changes'][0]['total'],'19')

    def test_delivery_identifies_order_and_does_not_close_other_order(self):
        package=self.package_and_product()
        first=self.client.post('/api/orders',headers=self.admin,json={'packaging_id':package,'quantity':1000,'day':'2026-01-01'}).json()['id']
        second=self.client.post('/api/orders',headers=self.admin,json={'packaging_id':package,'quantity':1000,'day':'2026-01-10'}).json()['id']
        delivery={'day':'2026-01-15','items':[{'order_id':first,'quantity':1005,'price':'1'}]}
        self.assertEqual(self.client.post('/api/deliveries',headers=self.worker,json=delivery).status_code,201)
        orders={x['id']:x for x in self.client.get('/api/orders',headers=self.admin).json()}
        self.assertEqual(orders[first]['remaining'],'0')
        self.assertEqual(orders[second]['remaining'],'1000')
        self.assertEqual(self.client.get('/api/finance',headers=self.admin).json()['deliveries'][0]['items'][0]['order_day'],'2026-01-01')

    def test_delivery_retry_reuses_receipt_without_duplicate_effects(self):
        package=self.package_and_product();day=date.today().isoformat()
        order=self.client.post('/api/orders',headers=self.admin,json={'packaging_id':package,'quantity':100,'day':day}).json()['id']
        payload={'day':day,'request_id':'test-delivery-request-001','items':[{'order_id':order,'expected_remaining':100,'quantity':30,'price':'1.00'}]}
        first=self.client.post('/api/deliveries',headers=self.worker,json=payload)
        self.assertEqual(first.status_code,201)
        app.initialize() # Request identity survives an application restart.
        retry=self.client.post('/api/deliveries',headers=self.worker,json=payload)
        self.assertEqual((retry.status_code,retry.json()),(201,first.json()))
        finance=self.client.get('/api/finance',headers=self.admin).json()
        self.assertEqual(len(finance['deliveries']),1)
        self.assertEqual(finance['debt'],'36.00')
        self.assertEqual(self.client.get('/api/orders',headers=self.admin).json()[0]['remaining'],'70')
        changed={**payload,'items':[{**payload['items'][0],'quantity':31}]}
        self.assertEqual(self.client.post('/api/deliveries',headers=self.worker,json=changed).status_code,409)
        self.assertEqual(self.client.patch(f"/api/deliveries/{first.json()['id']}/total",headers=self.worker,json={'total_override':'35.99'}).status_code,200)
        self.assertEqual(self.client.post('/api/deliveries',headers=self.worker,json=payload).status_code,409)
        self.assertEqual(len(self.client.get('/api/finance',headers=self.admin).json()['deliveries']),1)

    def test_simultaneous_delivery_retries_are_atomic(self):
        package=self.package_and_product();day=date.today().isoformat()
        order=self.client.post('/api/orders',headers=self.admin,json={'packaging_id':package,'quantity':100,'day':day}).json()['id']
        with app.database() as db: user={'id':db.execute("SELECT id FROM users WHERE login='worker'").fetchone()['id']}
        data=app.DeliveryInput(day=day,request_id='test-parallel-request-001',items=[{'order_id':order,'expected_remaining':100,'quantity':30,'price':'1.00'}])
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda _:app.create_delivery(data,user=user),range(2)))
        self.assertEqual(results[0],results[1])
        self.assertEqual(len(self.client.get('/api/finance',headers=self.admin).json()['deliveries']),1)
        self.assertEqual(self.client.get('/api/orders',headers=self.admin).json()[0]['remaining'],'70')
        self.assertEqual(self.client.delete(f"/api/deliveries/{results[0]['id']}",headers=self.admin).status_code,200)
        with self.assertRaises(app.HTTPException) as deleted:
            app.create_delivery(data,user=user)
        self.assertEqual(deleted.exception.status_code,409)
        new=app.create_delivery(data.model_copy(update={'request_id':'test-new-request-002'}),user=user)
        self.assertEqual(len(self.client.get('/api/finance',headers=self.admin).json()['deliveries']),1)
        with self.assertRaises(app.HTTPException) as reused_id:
            app.create_delivery(data,user=user)
        self.assertEqual(reused_id.exception.status_code,409)

    def test_dashboard_orders_match_order_list_for_similar_packages_and_statuses(self):
        first=self.client.post('/api/packaging',headers=self.admin,json={'name':'Ящик 730*630*30'}).json()['id']
        second=self.client.post('/api/packaging',headers=self.admin,json={'name':'Ящик 730*730*30'}).json()['id']
        def order(pid,quantity):
            return self.client.post('/api/orders',headers=self.admin,json={'packaging_id':pid,'quantity':quantity,'day':'2026-01-01'}).json()['id']
        cancelled=order(first,150); closed=order(first,100); partial=order(first,200); other=order(second,100)
        self.client.delete(f'/api/orders/{cancelled}',headers=self.admin)
        self.client.post('/api/deliveries',headers=self.worker,json={'day':'2026-01-02','items':[{'order_id':closed,'quantity':100,'price':'1'},{'order_id':partial,'quantity':50,'price':'1'}]})
        listed=self.client.get('/api/orders',headers=self.admin).json()
        expected={(o['id'],o['packaging_id'],o['remaining']) for o in listed if o['status']=='active'}
        boxes=self.client.get('/api/dashboard',headers=self.admin).json()
        actual={(o['id'],box['id'],o['remaining']) for box in boxes for o in box['orders']}
        self.assertEqual(actual,expected)
        self.assertEqual(actual,{(partial,first,'150'),(other,second,'100')})

    def test_delivery_tolerance_settings_and_latest_delivery(self):
        self.assertEqual(self.client.get('/api/delivery-options',headers=self.worker).json()['delivery_tolerance'],'5')
        settings={'opening_debt':'0','delivery_tolerance':'2.5'}
        self.assertEqual(self.client.put('/api/settings',headers=self.admin,json=settings).status_code,200)
        self.assertEqual(self.client.get('/api/delivery-options',headers=self.worker).json()['delivery_tolerance'],'2.5')
        self.assertEqual(self.client.put('/api/settings',headers=self.admin,json={'opening_debt':'0'}).status_code,200)
        self.assertEqual(self.client.get('/api/delivery-options',headers=self.worker).json()['delivery_tolerance'],'2.5')
        self.assertEqual(self.client.put('/api/settings',headers=self.admin,json={'opening_debt':'0','delivery_tolerance':'101'}).status_code,422)
        package=self.package_and_product()
        first=self.client.post('/api/orders',headers=self.admin,json={'packaging_id':package,'quantity':600,'day':'2026-01-01'}).json()['id']
        second=self.client.post('/api/orders',headers=self.admin,json={'packaging_id':package,'quantity':100,'day':'2026-01-02'}).json()['id']
        self.client.post('/api/deliveries',headers=self.worker,json={'day':'2026-01-04','items':[{'order_id':first,'quantity':300,'price':'1'}]})
        self.client.post('/api/deliveries',headers=self.worker,json={'day':'2026-01-05','items':[{'order_id':first,'quantity':298,'price':'1','force_closed':True}]})
        orders={x['id']:x for x in self.client.get('/api/orders',headers=self.admin).json()}
        self.assertEqual(orders[first]['remaining'],'0')
        self.assertEqual(orders[second]['remaining'],'100')
        self.assertEqual(self.client.get('/api/dashboard',headers=self.admin).json()[0]['last_delivery'],{'day':'2026-01-05','quantity':'298'})

    def test_selected_orders_export_fields_and_active_scope(self):
        package=self.package_and_product()
        first=self.client.post('/api/orders',headers=self.admin,json={'packaging_id':package,'quantity':100,'day':'2026-01-01','note':'=1+1'}).json()['id']
        second=self.client.post('/api/orders',headers=self.admin,json={'packaging_id':package,'quantity':50,'day':'2026-01-01'}).json()['id']
        self.client.post('/api/deliveries',headers=self.worker,json={'day':'2026-01-02','items':[{'order_id':first,'quantity':20,'price':'1'}]})
        fields=['packaging','quantity','day','note','remaining']
        response=self.client.post('/api/export/orders-selected.xlsx',headers=self.worker,json={'order_ids':[first,second],'fields':fields})
        self.assertEqual(response.status_code,200)
        sheet=load_workbook(BytesIO(response.content),data_only=False).active
        self.assertEqual([x.value for x in sheet[1]],['Упаковка','Кол-во заказа','Дата заказа','Примечание','Осталось к поставке'])
        self.assertEqual([x.value for x in sheet[2]],['Коробка',100,'2026-01-01','=1+1',80])
        self.assertEqual(sheet['D2'].data_type,'s')
        self.assertEqual(sheet['B3'].value,50)
        selected=self.client.post('/api/export/orders-selected.xlsx',headers=self.admin,json={'order_ids':[second],'fields':['day','quantity']})
        rows=list(load_workbook(BytesIO(selected.content)).active.values)
        self.assertEqual(rows,[('Дата заказа','Кол-во заказа'),('2026-01-01',50)])
        self.assertEqual(self.client.post('/api/export/orders-selected.xlsx',headers=self.admin,json={'order_ids':[first],'fields':[]}).status_code,422)
        self.client.delete(f'/api/orders/{first}',headers=self.admin)
        self.assertEqual(self.client.post('/api/export/orders-selected.xlsx',headers=self.admin,json={'order_ids':[first],'fields':fields}).status_code,409)

    def test_forecast_details_match_dashboard_and_reflect_stock_and_delivery_changes(self):
        package=self.package_and_product()
        with app.database() as db:
            user=db.execute("SELECT id FROM users WHERE login='boss'").fetchone()['id']
            db.execute("UPDATE packaging SET monthly_consumption='300' WHERE id=?",(package,))
            stock=db.execute("INSERT INTO stocktakes(day,author,created_at) VALUES('2026-01-01',?,'2026-01-01T12:00:00+00:00')",(user,)).lastrowid
            db.execute("INSERT INTO stocktake_items(stocktake_id,packaging_id,quantity) VALUES(?,?,'1000')",(stock,package))
            ids=[]
            for day,stamp,quantity in [('2025-12-31','2025-12-31T12:00:00+00:00','500'),
                    ('2026-01-01','2026-01-01T09:00:00+00:00','10'),('2026-01-01','2026-01-01T18:00:00+00:00','20'),
                    ('2026-01-01',None,'30'),('2026-01-05','2026-01-05T12:00:00+00:00','100'),
                    ('2026-01-11','2026-01-11T12:00:00+00:00','200')]:
                did=db.execute('INSERT INTO deliveries(day,author,created_at) VALUES(?,?,?)',(day,user,stamp)).lastrowid
                db.execute("INSERT INTO delivery_items(delivery_id,packaging_id,quantity,price) VALUES(?,?,?,'1')",(did,package,quantity))
                ids.append(did)
            for imported,ozon,wb,day in [('2026-01-01','1800','0','2026-01-01'),('2026-01-04','500','400','2026-01-04')]:
                db.execute('INSERT INTO mp_plans(imported_at,packaging_id,ozon,wb,plan_day) VALUES(?,?,?,?,?)',(imported,package,ozon,wb,day))
        with patch.object(app,'local_now',return_value=datetime(2026,1,10)):
            endpoint=f'/api/packaging/{package}/forecast-details'
            self.assertEqual(self.client.get(endpoint).status_code,401)
            response=self.client.get(endpoint,headers=self.worker)
            self.assertEqual(response.status_code,200)
            detail=response.json();calc=detail['calculation'];dashboard=self.client.get('/api/dashboard',headers=self.worker).json()[0]
            self.assertEqual(detail['calculation_date'],'2026-01-10')
            self.assertEqual((detail['stock']['id'],detail['stock']['quantity'],detail['plan']['total']),(stock,'1000','900'))
            self.assertEqual([x['delivery_id'] for x in calc['included_deliveries']],[ids[2],ids[4]])
            self.assertEqual([x['delivery_id'] for x in calc['excluded_same_day']],[ids[1],ids[3]])
            self.assertEqual((calc['incoming_total'],calc['past_usage'],calc['current'],calc['future_usage'],calc['forecast']),('120','150','970','780','190'))
            self.assertEqual((calc['past']['baseline_days'],calc['past']['plan_days'],calc['future']['plan_days']),(3,6,39))
            self.assertEqual((calc['current'],calc['forecast'],calc['forecast_date']),(dashboard['forecast_current'],dashboard['forecast'],dashboard['forecast_date']))
            with app.database() as db:
                db.execute("UPDATE delivery_items SET quantity='50' WHERE delivery_id=?",(ids[4],))
            changed=self.client.get(endpoint,headers=self.worker).json()['calculation']
            self.assertEqual((changed['incoming_total'],changed['forecast']),('70','140'))
            self.assertEqual(changed['forecast'],self.client.get('/api/dashboard',headers=self.worker).json()[0]['forecast'])
            with app.database() as db:
                later=db.execute("INSERT INTO stocktakes(day,author,created_at) VALUES('2026-01-09',?,'2026-01-09T12:00:00+00:00')",(user,)).lastrowid
                db.execute("INSERT INTO stocktake_items(stocktake_id,packaging_id,quantity) VALUES(?,?,'400')",(later,package))
                db.execute('DELETE FROM mp_plans WHERE packaging_id=?',(package,))
            later_detail=self.client.get(endpoint,headers=self.worker).json()
            self.assertEqual(later_detail['stock']['id'],later)
            self.assertIsNone(later_detail['plan'])
            self.assertEqual((later_detail['calculation']['incoming_total'],later_detail['calculation']['forecast']),('0','390'))
            self.assertEqual(later_detail['calculation']['forecast'],self.client.get('/api/dashboard',headers=self.worker).json()[0]['forecast'])
            with app.database() as db: db.execute('DELETE FROM stocktake_items WHERE packaging_id=?',(package,))
            self.assertIsNone(self.client.get(endpoint,headers=self.worker).json()['calculation'])
            self.assertEqual(self.client.get('/api/packaging/999999/forecast-details',headers=self.worker).status_code,404)

    def test_plans_reduce_forecast_and_coverage_uses_measured_stock(self):
        package=self.package_and_product();today=date.today().isoformat()
        self.client.post('/api/stocktakes',headers=self.worker,json={'day':today,'items':[{'packaging_id':package,'quantity':40}]})
        self.client.post('/api/orders',headers=self.admin,json={'packaging_id':package,'quantity':30,'day':today})
        with app.database() as db:
            db.execute('INSERT INTO mp_plans(imported_at,packaging_id,ozon,wb,plan_day) VALUES(?,?,?,?,?)',('2026-01-01',package,'30','20',today))
        row=self.client.get('/api/dashboard',headers=self.admin).json()[0]
        self.assertEqual(row['forecast_before_plans'],'40')
        self.assertAlmostEqual(float(row['forecast']),-10)
        self.assertEqual(row['coverage'],'order')
        self.assertEqual(self.client.get('/api/plan-history',headers=self.worker).json()[0]['plan_day'],today)

    def test_plan_projection_deadline_and_export_agree(self):
        package=self.package_and_product()
        with patch.object(app,'local_now',return_value=datetime(2026,1,16)):
            self.client.post('/api/stocktakes',headers=self.worker,json={'day':'2026-01-01','items':[{'packaging_id':package,'quantity':1000}]})
            order=self.client.post('/api/orders',headers=self.admin,json={'packaging_id':package,'quantity':200,'day':'2026-01-01'}).json()['id']
            with app.database() as db:
                db.execute("UPDATE packaging SET monthly_consumption='600' WHERE id=?",(package,))
                db.execute('INSERT INTO mp_plans(imported_at,packaging_id,ozon,wb,plan_day) VALUES(?,?,?,?,?)',('2026-01-01',package,'1000','350','2026-01-01'))
            row=self.client.get('/api/dashboard',headers=self.admin).json()[0]
            self.assertEqual(float(row['forecast_current']),550)
            self.assertEqual(float(row['forecast']),-350)
            self.assertEqual(row['forecast_date'],'2026-02-15')
            self.assertEqual(row['stock_deadline'],'2026-02-03')
            self.assertEqual(row['coverage'],'shortage')
            self.assertTrue(row['critical'])
            export=self.client.post('/api/export/orders-selected.xlsx',headers=self.admin,json={'order_ids':[order],'fields':['forecast','deadline']})
            rows=list(load_workbook(BytesIO(export.content)).active.values)
            self.assertEqual(rows[1],(-350,'2026-02-03'))
            self.assertEqual(self.client.post('/api/import/plans?apply=true',headers=self.admin).status_code,422)
            self.assertEqual(self.client.post('/api/import/plans?apply=true&plan_day=2026-01-17',headers=self.admin).status_code,422)

    def test_new_plan_replaces_previous_rate_for_entire_calculation(self):
        package=self.package_and_product()
        with patch.object(app,'local_now',return_value=datetime(2026,1,31)):
            self.client.post('/api/stocktakes',headers=self.worker,json={'day':'2026-01-01','items':[{'packaging_id':package,'quantity':2000}]})
            with app.database() as db:
                db.execute("UPDATE packaging SET monthly_consumption='300' WHERE id=?",(package,))
                db.execute('INSERT INTO mp_plans(imported_at,packaging_id,ozon,wb,plan_day) VALUES(?,?,?,?,?)',('2026-01-01',package,'1800','0','2026-01-01'))
            old=self.client.get('/api/dashboard',headers=self.admin).json()[0]
            self.assertEqual(float(old['forecast_current']),800)
            with app.database() as db:
                db.execute('INSERT INTO mp_plans(imported_at,packaging_id,ozon,wb,plan_day) VALUES(?,?,?,?,?)',('2026-01-31',package,'450','0','2026-01-31'))
            current=self.client.get('/api/dashboard',headers=self.admin).json()[0]
            self.assertEqual(float(current['forecast_current']),1700)
            self.assertEqual(float(current['forecast']),1250)
            self.assertEqual(current['forecast_date'],'2026-03-17')
            self.assertEqual(len(self.client.get('/api/plan-history',headers=self.admin).json()),2)

    def test_zero_plan_matches_absent_plan_in_dashboard_and_orders_export(self):
        package=self.package_and_product()
        with patch.object(app,'local_now',return_value=datetime(2026,12,21)):
            self.client.post('/api/stocktakes',headers=self.worker,json={'day':'2026-11-27','items':[{'packaging_id':package,'quantity':0}]})
            order=self.client.post('/api/orders',headers=self.admin,json={'packaging_id':package,'quantity':100,'day':'2026-11-27'}).json()['id']
            with app.database() as db:
                db.execute("UPDATE packaging SET monthly_consumption='6000' WHERE id=?",(package,))
            absent=self.client.get('/api/dashboard',headers=self.admin).json()[0]
            with app.database() as db:
                db.execute('INSERT INTO mp_plans(imported_at,packaging_id,ozon,wb,plan_day) VALUES(?,?,?,?,?)',('2026-12-01',package,'0','0','2026-12-01'))
            zero=self.client.get('/api/dashboard',headers=self.admin).json()[0]
            for key in ('forecast','forecast_current','forecast_date','stock_deadline','critical','coverage'):
                self.assertEqual(zero[key],absent[key],key)
            self.assertEqual(float(zero['forecast']),-4800)
            self.assertEqual(zero['forecast_date'],'2026-12-21')
            self.assertEqual(zero['stock_deadline'],'Уже не хватает')
            self.assertTrue(zero['critical'])
            export=self.client.post('/api/export/orders-selected.xlsx',headers=self.admin,json={'order_ids':[order],'fields':['forecast','deadline']})
            self.assertEqual(list(load_workbook(BytesIO(export.content)).active.values)[1],(-4800,'Уже не хватает'))
            with app.database() as db:
                db.execute("UPDATE mp_plans SET wb='1' WHERE packaging_id=?",(package,))
            positive=self.client.get('/api/dashboard',headers=self.admin).json()[0]
            self.assertEqual(positive['forecast_date'],'2027-01-15')
            self.assertEqual(float(positive['forecast']),-9800)

    def test_all_xlsx_exports_keep_user_text_as_text(self):
        day=date.today().isoformat()
        package=self.client.post('/api/packaging',headers=self.admin,json={'name':'=1+1'}).json()['id']
        order=self.client.post('/api/orders',headers=self.admin,json={'packaging_id':package,'quantity':10,'day':day,'note':'=2+2'}).json()['id']
        self.client.post('/api/deliveries',headers=self.worker,json={'day':day,'items':[{'order_id':order,'quantity':1,'price':'1.25'}]})
        self.client.post('/api/payments',headers=self.admin,json={'day':day,'amount':'1.50','note':'=3+3'})
        for kind,cell_ref,value,numeric_ref in [('orders','A2','=1+1','B2'),('deliveries','B2','=1+1','C2'),('payments','C2','=3+3','B2')]:
            with self.subTest(kind=kind):
                response=self.client.get(f'/api/export/{kind}.xlsx',headers=self.admin)
                sheet=load_workbook(BytesIO(response.content)).active
                self.assertEqual(sheet[cell_ref].value,value)
                self.assertEqual(sheet[cell_ref].data_type,'s')
                self.assertEqual(sheet[numeric_ref].data_type,'n')
        selected=self.client.post('/api/export/orders-selected.xlsx',headers=self.admin,json={'order_ids':[order],'fields':['packaging','quantity','note']})
        sheet=load_workbook(BytesIO(selected.content)).active
        self.assertEqual((sheet['A2'].value,sheet['A2'].data_type),('=1+1','s'))
        self.assertEqual((sheet['C2'].value,sheet['C2'].data_type),('=2+2','s'))

    def test_invoice_price_applies_by_date_and_rejects_stale_preview(self):
        package=self.package_and_product()
        invoice={'packaging_id':package,'day':date.today().isoformat(),'price':'2.50','expected_price':'0'}
        self.assertEqual(self.client.post('/api/prices/invoice',headers=self.worker,json=invoice).status_code,403)
        self.assertEqual(self.client.post('/api/prices/invoice',headers=self.admin,json=invoice).status_code,201)
        self.assertEqual(self.client.get('/api/dashboard',headers=self.admin).json()[0]['current_price'],'2.50')
        self.assertEqual(self.client.post('/api/prices/invoice',headers=self.admin,json=invoice).status_code,409)
        self.assertEqual(self.client.get('/api/prices',headers=self.admin).json()[0]['action'],'invoice')

    def test_batch_invoice_is_atomic_and_links_price_sources(self):
        first=self.package_and_product()
        second=self.client.post('/api/packaging',headers=self.admin,json={'name':'Другая коробка'}).json()['id']
        day=date.today().isoformat()
        payload={'day':day,'items':[{'packaging_id':first,'price':'2.50','expected_price':'0'},
                                   {'packaging_id':second,'price':'3.75','expected_price':'1'}]}
        self.assertEqual(self.client.post('/api/prices/invoices',headers=self.worker,json=payload).status_code,403)
        self.assertEqual(self.client.post('/api/prices/invoices',headers=self.admin,json=payload).status_code,409)
        self.assertFalse(any(x['action']=='invoice' for x in self.client.get('/api/prices',headers=self.admin).json()))
        payload['items'][1]['expected_price']='0'
        invoice=self.client.post('/api/prices/invoices',headers=self.admin,json=payload)
        self.assertEqual(invoice.status_code,201)
        invoice_id=invoice.json()['id']
        events=[x for x in self.client.get('/api/prices',headers=self.admin).json() if x['action']=='invoice']
        self.assertEqual(len(events),2)
        self.assertEqual({x['invoice_id'] for x in events},{invoice_id})
        dashboard={x['id']:x for x in self.client.get('/api/dashboard',headers=self.admin).json()}
        self.assertEqual(dashboard[first]['current_price'],'2.50')
        self.assertEqual(dashboard[second]['current_price'],'3.75')
        self.assertEqual(dashboard[first]['price_source']['document_id'],invoice_id)
        self.assertEqual(dashboard[first]['price_source']['day'],day)
        self.assertEqual(self.client.post('/api/prices/invoices',headers=self.admin,json=payload).status_code,409)
        self.assertEqual(self.client.post('/api/prices/invoices',headers=self.admin,json={'day':day,'items':[payload['items'][0]]*2}).status_code,422)

    def test_last_price_change_points_to_first_of_equal_price_documents(self):
        from datetime import timedelta
        package=self.package_and_product()
        earlier=(date.today()-timedelta(days=2)).isoformat()
        later=(date.today()-timedelta(days=1)).isoformat()
        for day,price,expected in [(earlier,'2','0'),(later,'2','2')]:
            result=self.client.post('/api/prices/invoices',headers=self.admin,json={'day':day,'items':[{'packaging_id':package,'price':price,'expected_price':expected}]})
            self.assertEqual(result.status_code,201)
            if day==earlier: first_invoice=result.json()['id']
        source=self.client.get('/api/dashboard',headers=self.admin).json()[0]['price_source']
        self.assertEqual((source['day'],source['document_id']),(earlier,first_invoice))

    def test_price_source_identifies_delivery_and_legacy_invoice(self):
        package=self.package_and_product()
        day=date.today().isoformat()
        order=self.client.post('/api/orders',headers=self.admin,json={'packaging_id':package,'quantity':10,'day':day}).json()['id']
        delivery=self.client.post('/api/deliveries',headers=self.worker,json={'day':day,'items':[{'order_id':order,'quantity':10,'price':'1.5'}]})
        self.assertEqual(delivery.status_code,201)
        source=self.client.get('/api/dashboard',headers=self.admin).json()[0]['price_source']
        self.assertEqual((source['kind'],source['document_id']),('delivery',delivery.json()['id']))
        old=self.client.post('/api/prices/invoice',headers=self.admin,json={'packaging_id':package,'day':day,'price':'2','expected_price':'1.5'})
        self.assertEqual(old.status_code,201)
        source=self.client.get('/api/dashboard',headers=self.admin).json()[0]['price_source']
        self.assertEqual(source['kind'],'invoice')
        self.assertIsNone(source['document_id'])
        self.assertIsNotNone(source['history_id'])

    def test_plans_use_only_sku_and_suggestions_require_explicit_assignment(self):
        first=self.package_and_product()
        second=self.client.post('/api/packaging',headers=self.admin,json={'name':'Другая коробка'}).json()['id']
        self.client.post('/api/products',headers=self.admin,json={'name':'Другой','sku':'456','packaging_id':second})
        settings={'opening_debt':'0','telegram_chat':'','telegram_time':'09:00','google_url':'https://docs.google.com/spreadsheets/d/example/edit'}
        self.client.put('/api/settings',headers=self.admin,json=settings)
        book=Workbook();sheet=book.active;sheet.title='план '
        sheet.append(['коробка','артикул','название товара','план озон','план вб','итого план'])
        sheet.append(['Коробка',999,'Товар',4,7,999])
        sheet.append(['Коробка',456,'Товар',5,0,999])
        sheet.append(['Коробка',777,'Нулевой план',0,0,0])
        data=workbook_bytes(book)
        class FakeResponse:
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def read(self,*args): return data
        with patch('urllib.request.urlopen',return_value=FakeResponse()):
            preview=self.client.post('/api/import/plans',headers=self.admin).json()
            changes={x['id']:x['total'] for x in preview['changes']}
            self.assertEqual(changes[first],'0')
            self.assertEqual(changes[second],'5')
            self.assertEqual(preview['matching']['sku'],1)
            self.assertEqual(len(preview['conflicts']),1)
            self.assertEqual(preview['conflicts'][0]['expected_packaging_id'],second)
            self.assertEqual(preview['conflicts'][0]['packaging_current'],'Другая коробка')
            self.assertEqual(preview['unmatched'][0]['sku'],'999')
            self.assertEqual(preview['unmatched'][0]['suggested_packaging_id'],first)
            self.assertEqual(preview['unmatched'][0]['suggestion_source'],'name')
            all_rows=self.client.post('/api/import/plans?include_all=true',headers=self.admin).json()['unmatched']
            self.assertIn('777',[x['sku'] for x in all_rows])
            assignment=[{'name':'Товар','sku':'999','packaging_id':first}]
            self.assertEqual(self.client.post('/api/products/assign-skus',headers=self.admin,json=assignment).status_code,200)
            self.assertEqual(self.client.post('/api/import/plans?apply=true&plan_day='+date.today().isoformat()+'&source_hash='+preview['source_hash'],headers=self.admin).status_code,409)
            preview=self.client.post('/api/import/plans',headers=self.admin).json()
            self.assertEqual(preview['unmatched'],[])
            self.assertEqual({x['id']:x['total'] for x in preview['changes']}[first],'11')
            move={'name':'Другой','sku':'456','packaging_id':first,'expected_packaging_id':second}
            wrong={**move,'expected_packaging_id':first}
            self.assertEqual(self.client.post('/api/products/assign-skus',headers=self.admin,json=[wrong]).status_code,409)
            self.assertEqual(self.client.post('/api/products/assign-skus',headers=self.admin,json=[move]).status_code,200)
            self.assertEqual(self.client.post('/api/import/plans?apply=true&plan_day='+date.today().isoformat()+'&source_hash='+preview['source_hash'],headers=self.admin).status_code,409)
            updated=self.client.post('/api/import/plans',headers=self.admin).json()
            self.assertEqual(updated['conflicts'],[])
            self.assertEqual({x['id']:x['total'] for x in updated['changes']}[first],'16')
            self.assertEqual(self.client.post('/api/import/plans?apply=true&plan_day=2026-01-05&source_hash='+updated['source_hash'],headers=self.admin).status_code,200)
            self.assertEqual(self.client.get('/api/plan-history',headers=self.admin).json()[0]['plan_day'],'2026-01-05')

    def test_conflicting_product_and_packaging_do_not_get_suggested(self):
        self.package_and_product()
        self.client.post('/api/packaging',headers=self.admin,json={'name':'Другая коробка'})
        self.client.put('/api/settings',headers=self.admin,json={'opening_debt':'0','telegram_chat':'','telegram_time':'09:00','google_url':'https://docs.google.com/spreadsheets/d/example/edit'})
        book=Workbook();sheet=book.active;sheet.title='план '
        sheet.append(['коробка','артикул','название товара','план озон','план вб','итого план'])
        sheet.append(['Другая коробка',999,'Товар',4,7,0]);data=workbook_bytes(book)
        class FakeResponse:
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def read(self,*args): return data
        with patch('urllib.request.urlopen',return_value=FakeResponse()):
            row=self.client.post('/api/import/plans',headers=self.admin).json()['unmatched'][0]
        self.assertIsNone(row['suggested_packaging_id'])
        self.assertIsNone(row['table_packaging_id'])
        self.assertIn('разные позиции',row['message'])

    def test_ambiguous_packaging_names_are_not_auto_suggested(self):
        self.client.post('/api/packaging',headers=self.admin,json={'name':'Коробка'})
        self.client.post('/api/packaging',headers=self.admin,json={'name':'коробка'})
        self.client.put('/api/settings',headers=self.admin,json={'opening_debt':'0','google_url':'https://docs.google.com/spreadsheets/d/example/edit'})
        book=Workbook(); sheet=book.active; sheet.title='план '
        sheet.append(['коробка','артикул','название товара','план озон','план вб','итого план'])
        sheet.append(['КОРОБКА',999,'Новый товар',1,0,1]); data=workbook_bytes(book)
        class FakeResponse:
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def read(self,*args): return data
        with patch('urllib.request.urlopen',return_value=FakeResponse()):
            row=self.client.post('/api/import/plans?include_all=true',headers=self.admin).json()['unmatched'][0]
        self.assertIsNone(row['table_packaging_id'])
        self.assertIsNone(row['suggested_packaging_id'])
        self.assertIn('Несколько активных упаковок',row['message'])

    def test_migration_reports_bad_cells_preserves_duplicate_sku_products_and_is_one_time(self):
        book=Workbook();book.remove(book.active)
        for name in ('Упаковка_Актив','Товары_и_Артикулы','История_Приходов','История_Оплат','История_Остатков'): book.create_sheet(name)
        ws=book['Упаковка_Актив'];ws.append([]);ws.append([]);ws.append([]);ws.append([]);ws.append(['Коробка',None,None,'bad',None,30,100,10,date.today(),0,None,None])
        ws=book['Товары_и_Артикулы'];ws.append([]);ws.append([]);ws.append([]);ws.append([]);ws.append([123,'Товар 1','Коробка',None]);ws.append([123,'Товар 2','Коробка',None])
        upload={'file':('migration.xlsx',workbook_bytes(book),'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')}
        preview=self.client.post('/api/import/migration',headers=self.admin,files=upload).json()
        self.assertEqual(preview['counts']['products'],2)
        self.assertEqual(len(preview['issues']),2)
        self.assertEqual(self.client.post('/api/import/migration?apply=true',headers=self.admin,files=upload).status_code,422)
        self.assertEqual(self.client.post('/api/import/migration?apply=true&allow_issues=true',headers=self.admin,files=upload).status_code,200)
        self.assertEqual(self.client.post('/api/import/migration?apply=true&allow_issues=true',headers=self.admin,files=upload).status_code,409)
        products=self.client.get('/api/dashboard',headers=self.admin).json()[0]['products']
        self.assertEqual(len(products),2)
        self.assertEqual(sum(p['sku'] is None for p in products),1)

    def test_migration_reports_future_stock_receipts_and_payments(self):
        book=Workbook();book.remove(book.active)
        for name in ('Упаковка_Актив','Товары_и_Артикулы','История_Приходов','История_Оплат','История_Остатков'): book.create_sheet(name)
        future=date(2026,1,11)
        book['Упаковка_Актив'].append([]);book['Упаковка_Актив'].append([]);book['Упаковка_Актив'].append([]);book['Упаковка_Актив'].append([])
        book['Упаковка_Актив'].append(['Коробка',None,None,1,None,30,100,10,future,20,future,None])
        for sheet,row in [('История_Приходов',[future,'Коробка',5,1,None,None,'']),('История_Оплат',[future,10,'']),('История_Остатков',[future,'Коробка',10,'',''])]:
            for _ in range(4): book[sheet].append([])
            book[sheet].append(row)
        upload={'file':('migration.xlsx',workbook_bytes(book),'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')}
        with patch.object(app,'local_now',return_value=datetime(2026,1,10)):
            preview=self.client.post('/api/import/migration',headers=self.admin,files=upload).json()
            date_issues=[x for x in preview['issues'] if 'будущем' in x['message']]
            self.assertEqual({x['sheet'] for x in date_issues},{'Упаковка_Актив','История_Приходов','История_Оплат','История_Остатков'})
            self.assertEqual(preview['counts']['orders'],1) # Future orders remain supported.
            self.assertEqual(self.client.post('/api/import/migration?apply=true',headers=self.admin,files=upload).status_code,422)
            self.assertEqual(self.client.post('/api/import/migration?apply=true&allow_issues=true',headers=self.admin,files=upload).status_code,200)
            self.assertEqual(self.client.get('/api/finance',headers=self.admin).json()['debt'],'0.00')

    def test_finance_excludes_existing_future_transactions_until_their_day(self):
        package=self.package_and_product()
        with app.database() as db:
            user=db.execute("SELECT id FROM users WHERE login='boss'").fetchone()['id']
            db.execute("UPDATE settings SET value='100' WHERE key='opening_debt'")
            db.execute("INSERT INTO payments(day,amount,note,author) VALUES('2026-01-11','50','',?)",(user,))
            receipt=db.execute("INSERT INTO deliveries(day,author,total_override) VALUES('2026-01-11',?,'80')",(user,)).lastrowid
            db.execute("INSERT INTO delivery_items(delivery_id,packaging_id,quantity,price) VALUES(?,?,'1','0')",(receipt,package))
        with patch.object(app,'local_now',return_value=datetime(2026,1,10)):
            finance=self.client.get('/api/finance',headers=self.admin).json()
            self.assertEqual((finance['debt'],finance['overdue']),('100.00','100.00'))
            self.assertEqual(len(finance['deliveries']),1)
            self.assertEqual(len(finance['payments']),1)
        with patch.object(app,'local_now',return_value=datetime(2026,1,11)):
            finance=self.client.get('/api/finance',headers=self.admin).json()
            self.assertEqual((finance['debt'],finance['overdue']),('130.00','50.00'))

    def test_password_change_revokes_sessions_and_keeps_last_admin(self):
        users=self.client.get('/api/users',headers=self.admin).json()
        worker=next(x for x in users if x['login']=='worker')
        boss=next(x for x in users if x['login']=='boss')
        self.assertEqual(self.client.put('/api/users/'+str(boss['id']),headers=self.admin,json={'role':'warehouse'}).status_code,409)
        self.assertEqual(self.client.put('/api/users/'+str(worker['id']),headers=self.admin,json={'role':'warehouse','password':'5678'}).status_code,200)
        self.assertEqual(self.client.get('/api/me',headers=self.worker).status_code,401)
        self.headers('worker','5678')

    def test_logout_revokes_only_current_session(self):
        second=self.headers('worker','1234')
        self.assertEqual(self.client.post('/api/logout',headers=self.worker).status_code,200)
        self.assertEqual(self.client.get('/api/me',headers=self.worker).status_code,401)
        self.assertEqual(self.client.get('/api/me',headers=second).status_code,200)

    def test_ingress_docs_follow_each_session_prefix(self):
        for suffix in ('first','second'):
            path='/api/hassio_ingress/'+suffix
            headers={'X-Ingress-Path':path}
            docs=self.client.get('/docs',headers=headers)
            self.assertEqual(docs.status_code,200)
            self.assertIn(path+'/swagger-ui/swagger-ui-bundle.js',docs.text)
            self.assertEqual(self.client.get('/openapi.json',headers=headers).json()['servers'],[{'url':path}])
            self.assertEqual(self.client.get('/static/app.js',headers=headers).status_code,200)
            self.assertEqual(self.client.get('/swagger-ui/swagger-ui-bundle.js',headers=headers).status_code,200)
        self.assertEqual(self.client.get('/swagger-ui/swagger-ui-bundle.js').status_code,200)

    def test_partial_correction_preserves_other_stocktake_items(self):
        first=self.package_and_product()
        second=self.client.post('/api/packaging',headers=self.admin,json={'name':'Вторая коробка'}).json()['id']
        body={'day':str(date.today()),'items':[{'packaging_id':first,'quantity':10},{'packaging_id':second,'quantity':20}]}
        stocktake=self.client.post('/api/stocktakes',headers=self.worker,json=body).json()['id']
        correction={'day':str(date.today()),'items':[{'packaging_id':first,'quantity':15}]}
        self.assertEqual(self.client.put('/api/stocktakes/'+str(stocktake),headers=self.worker,json=correction).status_code,200)
        items=next(x for x in self.client.get('/api/stocktakes',headers=self.worker).json() if x['id']==stocktake)['items']
        self.assertEqual({x['packaging_id']:x['quantity'] for x in items},{first:'15',second:'20'})

    def test_delivery_preview_rejects_stale_order_without_partial_write(self):
        pid=self.package_and_product()
        order=self.client.post('/api/orders',headers=self.admin,json={'packaging_id':pid,'quantity':100,'day':str(date.today())}).json()['id']
        body={'day':str(date.today()),'items':[{'order_id':order,'quantity':30,'price':'1','expected_remaining':100}]}
        self.assertEqual(self.client.post('/api/deliveries',headers=self.worker,json=body).status_code,201)
        self.assertEqual(self.client.post('/api/deliveries',headers=self.worker,json=body).status_code,409)
        self.assertEqual(len(self.client.get('/api/finance',headers=self.admin).json()['deliveries']),1)

    def test_edit_delivery_can_add_another_active_order(self):
        first=self.package_and_product()
        second=self.client.post('/api/packaging',headers=self.admin,json={'name':'Вторая упаковка'}).json()['id']
        day=str(date.today())
        first_order=self.client.post('/api/orders',headers=self.admin,json={'packaging_id':first,'quantity':100,'day':day}).json()['id']
        second_order=self.client.post('/api/orders',headers=self.admin,json={'packaging_id':second,'quantity':50,'day':day}).json()['id']
        first_item={'order_id':first_order,'quantity':10,'price':'1'}
        delivery=self.client.post('/api/deliveries',headers=self.worker,json={'day':day,'items':[first_item]}).json()['id']
        extra={'order_id':second_order,'quantity':20,'price':'2','expected_remaining':50}
        response=self.client.put('/api/deliveries/'+str(delivery),headers=self.worker,json={'day':day,'items':[first_item,extra]})
        self.assertEqual(response.status_code,200)
        remaining={o['id']:o['remaining'] for o in self.client.get('/api/orders',headers=self.admin).json()}
        self.assertEqual(remaining,{first_order:'90',second_order:'30'})

    def test_excel_exports_have_month_and_year_totals(self):
        pid=self.package_and_product()
        order=self.client.post('/api/orders',headers=self.admin,json={'packaging_id':pid,'quantity':10,'day':'2026-01-05'}).json()['id']
        self.client.post('/api/deliveries',headers=self.worker,json={'day':'2026-01-06','items':[{'order_id':order,'quantity':3,'price':'0.19'}]})
        self.client.post('/api/payments',headers=self.admin,json={'day':'2026-01-07','amount':'0.20'})
        for kind,expected in [('deliveries',0.68),('payments',0.2)]:
            response=self.client.get('/api/export/'+kind+'.xlsx',headers=self.admin)
            self.assertEqual(response.status_code,200)
            sheet=load_workbook(BytesIO(response.content),data_only=True)['Итоги']
            self.assertEqual(sheet['A2'].value,'2026-01')
            self.assertEqual(sheet['B2'].value,expected)
            self.assertEqual(sheet['A4'].value,'2026')
            self.assertEqual(sheet['B4'].value,expected)

    def test_delivery_export_rows_add_up_to_document_total(self):
        day='2026-01-05'
        items=[]
        for index in range(3):
            package=self.client.post('/api/packaging',headers=self.admin,json={'name':'Коробка '+str(index)}).json()['id']
            order=self.client.post('/api/orders',headers=self.admin,json={'packaging_id':package,'quantity':1,'day':day}).json()['id']
            items.append({'order_id':order,'quantity':1,'price':'0.01'})
        self.client.post('/api/deliveries',headers=self.worker,json={'day':day,'items':items})
        content=self.client.get('/api/export/deliveries.xlsx',headers=self.admin).content
        book=load_workbook(BytesIO(content),data_only=True)
        rows=list(book['История приходов'].iter_rows(min_row=2,values_only=True))
        self.assertAlmostEqual(sum(row[4] for row in rows),0.04)
        self.assertEqual(book['Итоги']['B2'].value,0.04)

    def test_delivery_ttn_amount_preview_edit_debt_and_export(self):
        day='2026-01-05'
        package=self.package_and_product()
        order=self.client.post('/api/orders',headers=self.admin,json={'packaging_id':package,'quantity':3,'day':day}).json()['id']
        body={'day':day,'items':[{'order_id':order,'quantity':3,'price':'0.19'}],'total_override':'0.67'}
        preview=self.client.post('/api/deliveries/calculate-total',headers=self.worker,json=body)
        self.assertEqual(preview.status_code,200)
        self.assertEqual(preview.json(),{'calculated_total':'0.68','total':'0.67','difference':'-0.01'})
        delivery=self.client.post('/api/deliveries',headers=self.worker,json=body)
        self.assertEqual(delivery.status_code,201)
        delivery_id=delivery.json()['id']
        finance=self.client.get('/api/finance',headers=self.admin).json()
        self.assertEqual(finance['debt'],'0.67')
        self.assertEqual(finance['deliveries'][0]['calculated_total'],'0.68')
        history_before=self.client.get('/api/prices',headers=self.admin).json()
        self.assertEqual(self.client.patch(f'/api/deliveries/{delivery_id}/total',headers=self.market,json={'total_override':'0.69'}).status_code,403)
        self.assertEqual(self.client.patch(f'/api/deliveries/{delivery_id}/total',headers=self.worker,json={'total_override':'0.691'}).status_code,422)
        self.assertEqual(self.client.patch(f'/api/deliveries/{delivery_id}/total',headers=self.worker,json={'total_override':'0.69'}).status_code,200)
        self.assertEqual(self.client.get('/api/finance',headers=self.admin).json()['debt'],'0.69')
        with patch.object(app,'local_now',return_value=datetime(2026,1,5)):
            calculation=self.client.get('/api/finance',headers=self.admin).json()
            self.assertEqual((calculation['daily_payment'],calculation['overdue']),('0.02','0.00'))
            restricted=self.client.get('/api/finance',headers=self.market).json()
            self.assertNotIn('daily_payment',restricted)
            with app.database() as db:
                db.execute("UPDATE settings SET value='10.00' WHERE key='opening_debt'")
            calculation=self.client.get('/api/finance',headers=self.admin).json()
            self.assertEqual((calculation['daily_payment'],calculation['overdue']),('10.02','10.00'))
            with app.database() as db:
                db.execute("UPDATE settings SET value='0' WHERE key='opening_debt'")
        self.assertEqual(self.client.get('/api/prices',headers=self.admin).json(),history_before)
        book=load_workbook(BytesIO(self.client.get('/api/export/deliveries.xlsx',headers=self.admin).content),data_only=True)
        rows=list(book['История приходов'].iter_rows(min_row=2,values_only=True))
        self.assertAlmostEqual(sum(row[4] for row in rows),0.69)
        self.assertEqual(rows[-1][1],'Корректировка суммы по ТТН')
        self.assertEqual(book['Итоги']['B2'].value,0.69)
        # Older clients omit the new field; they must not erase a saved amount.
        self.assertEqual(self.client.put(f'/api/deliveries/{delivery_id}',headers=self.worker,json={k:v for k,v in body.items() if k!='total_override'}).status_code,200)
        self.assertEqual(self.client.get('/api/finance',headers=self.admin).json()['debt'],'0.69')
        self.assertEqual(self.client.patch(f'/api/deliveries/{delivery_id}/total',headers=self.worker,json={'total_override':None}).status_code,200)
        self.assertEqual(self.client.get('/api/finance',headers=self.admin).json()['debt'],'0.68')


if __name__ == '__main__': unittest.main()
