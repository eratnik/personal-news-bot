import os
import tempfile
import unittest
from datetime import date
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
import sqlite3

_temporary = tempfile.TemporaryDirectory()
os.environ['PACKAGING_DATA'] = _temporary.name
import app
from fastapi.testclient import TestClient


class WorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app.app)
        with app.database() as db:
            db.execute('INSERT INTO users(login,password_hash,role) VALUES(?,?,?)',('boss',app.passwords.hash('securepassword'),'admin'))
            db.execute('INSERT INTO users(login,password_hash,role) VALUES(?,?,?)',('worker',app.passwords.hash('securepassword'),'warehouse'))
        cls.admin = cls.auth('boss')
        cls.worker = cls.auth('worker')

    @classmethod
    def auth(cls, login):
        response = cls.client.post('/api/login',json={'login':login,'password':'securepassword'})
        return {'Authorization':'Bearer '+response.json()['access_token']}

    def test_delivery_correction_reopens_order_and_roles(self):
        c, admin, worker = self.client, self.admin, self.worker
        self.assertEqual(c.post('/api/packaging',headers=worker,json={'name':'x'}).status_code,403)
        package = c.post('/api/packaging',headers=admin,json={'name':'Коробка'}).json()['id']
        order = c.post('/api/orders',headers=admin,json={'packaging_id':package,'quantity':100,'day':str(date.today())}).json()['id']
        body={'day':str(date.today()),'items':[{'order_id':order,'quantity':30,'price':'1.00','force_closed':True}]}
        delivery = c.post('/api/deliveries',headers=worker,json=body).json()['id']
        self.assertEqual(c.get('/api/orders',headers=worker).json()[0]['status'],'completed')
        body['items'][0]['force_closed'] = False
        self.assertEqual(c.put('/api/deliveries/'+str(delivery),headers=admin,json=body).status_code,200)
        self.assertEqual(c.get('/api/orders',headers=worker).json()[0]['remaining'],'70')
        self.assertEqual(c.delete('/api/deliveries/'+str(delivery),headers=admin).status_code,200)
        self.assertEqual(c.get('/api/orders',headers=worker).json()[0]['remaining'],'100')

    def test_delivery_recorded_after_same_day_stocktake_increases_forecast(self):
        c, admin, worker = self.client, self.admin, self.worker
        package = c.post('/api/packaging',headers=admin,json={'name':'Проверка времени'}).json()['id']
        order = c.post('/api/orders',headers=admin,json={'packaging_id':package,'quantity':40,'day':str(date.today())}).json()['id']
        self.assertEqual(c.post('/api/stocktakes',headers=worker,json={'day':str(date.today()),'items':[{'packaging_id':package,'quantity':10}]}).status_code,201)
        self.assertEqual(c.post('/api/deliveries',headers=worker,json={'day':str(date.today()),'items':[{'order_id':order,'quantity':7,'price':'2'}]}).status_code,201)
        row=next(x for x in c.get('/api/dashboard',headers=worker).json() if x['id']==package)
        self.assertEqual(row['forecast'],'17')

    def test_notification_repeats_for_critical_item_with_active_order(self):
        c, admin = self.client, self.admin
        package = c.post('/api/packaging',headers=admin,json={'name':'Уведомления'}).json()['id']
        with app.database() as db:
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('telegram_token','fake-token')")
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('telegram_chat','123')")
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('telegram_topic_id','42')")
        moment=datetime(2026,1,1,12,tzinfo=timezone.utc)
        item={'id':package,'name':'Уведомления','critical':True,'orders':[],'forecast':'3','monthly_consumption':'30'}
        class FakeResponse:
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def read(self,*args): return b'{"ok":true}'
        with patch.object(app,'dashboard',return_value=[item]), patch.object(app,'local_now',return_value=moment) as clock, patch('urllib.request.urlopen',return_value=FakeResponse()) as send:
            app.check_notifications()
            app.check_notifications()
            app.check_notifications(daily=True)
            self.assertEqual(send.call_count,1)
            from urllib.parse import parse_qs
            self.assertEqual(parse_qs(send.call_args.args[0].data.decode())['message_thread_id'],['42'])
            with app.database() as db:
                db.execute("UPDATE settings SET value='' WHERE key='telegram_topic_id'")
            clock.return_value=moment+timedelta(days=1)
            app.check_notifications(daily=True)
            self.assertEqual(send.call_count,2)
            self.assertNotIn('message_thread_id',parse_qs(send.call_args.args[0].data.decode()))
            item['orders']=[{'remaining':'10','day':'2026-01-01'}]
            clock.return_value=moment+timedelta(days=2)
            app.check_notifications(daily=True)
            self.assertEqual(send.call_count,3)
            self.assertIn('Заявка: 10 шт. от 2026-01-01',parse_qs(send.call_args.args[0].data.decode())['text'][0])
        with app.database() as db:
            db.execute("DELETE FROM settings WHERE key IN ('telegram_token','telegram_chat','telegram_topic_id')")

    def test_backup_is_consistent_sqlite_database(self):
        app.backup_database()
        backups=list((app.DATA/'backups').glob('packaging-*.sqlite3'))
        self.assertTrue(backups)
        with sqlite3.connect(backups[-1]) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            self.assertGreater(db.execute('SELECT COUNT(*) FROM users').fetchone()[0],0)

    def test_scheduler_checks_new_shortages_before_daily_time(self):
        with app.database() as db:
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('telegram_time','09:00')")
        morning=datetime(2026,1,1,8,0,tzinfo=timezone.utc)
        with patch.object(app.stop_scheduler,'wait',side_effect=[False,False,True]), patch.object(app,'local_now',side_effect=[morning,morning+timedelta(hours=1)]), patch.object(app,'backup_database'), patch.object(app,'check_notifications') as check:
            app.scheduler_loop()
        self.assertEqual(check.call_count,3)
        self.assertEqual(check.call_args_list[1].kwargs,{'daily':False})
        self.assertEqual(check.call_args_list[2].kwargs,{'daily':True})


if __name__ == '__main__':
    unittest.main()
