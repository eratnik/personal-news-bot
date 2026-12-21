import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
import registry_store
import registry_export


def item(number):
    return {'record': number, 'title': number + '. Холодильник A123', 'measure': 'Запрет',
            'url': 'https://danger.gskp.by/products-registry?year_number=' + number}


class RegistryIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.paths = patch.multiple(app, DATABASE=root/'registry.sqlite3', BATCH_EXPORT=root/'all.csv',
                                    PUBLIC_DATA=root/'share'/'records.json')
        self.paths.start()
        self.options = patch.dict(app.OPTIONS, {}, clear=True)
        self.options.start()
        self.compare = patch.object(app, 'compare_with_catalog', return_value='Сверка завершена.')
        self.compare.start()

    def tearDown(self):
        self.compare.stop()
        self.options.stop()
        self.paths.stop()
        self.tmp.cleanup()

    def test_partial_run_does_not_change_successful_baseline(self):
        filters = [('name', 'холодильник'), ('name', 'плита')]
        with patch.object(app, 'fetch_rows', side_effect=[([item('1')], 1), ([item('2')], 1)]):
            app.run_batch(filters)
        with registry_store.database(app.DATABASE) as db:
            self.assertEqual(len(registry_store.records(db)), 2)
            self.assertEqual(registry_store.pending(db), [])
        with patch.object(app, 'fetch_rows', side_effect=[([item('3')], 1), ValueError('ошибка страницы')]):
            app.run_batch(filters)
        with registry_store.database(app.DATABASE) as db:
            self.assertEqual(len(registry_store.records(db)), 2)
            self.assertEqual(registry_store.pending(db), [])
        with patch.object(app, 'fetch_rows', side_effect=[([item('1'), item('3')], 2), ([item('2')], 1)]):
            app.run_batch(filters)
        with registry_store.database(app.DATABASE) as db:
            self.assertEqual([x['record'] for x in registry_store.pending(db)], ['3'])
        public = json.loads(app.PUBLIC_DATA.read_text(encoding='utf8'))
        self.assertEqual(len(public['records']), 3)

    def test_failed_delivery_stays_queued_and_success_does_not_repeat(self):
        with registry_store.database(app.DATABASE) as db:
            registry_store.store_complete(db, [item('1')], now=10)
            registry_store.store_complete(db, [item('1'), item('2')], now=20)
        app.OPTIONS.update(registry_telegram_token='123:' + 'a'*25, registry_telegram_chat='-100123',
                           registry_telegram_topic_id=42)
        def fail(*args):
            raise OSError('network')
        with self.assertRaises(OSError):
            app.deliver_pending(send=fail)
        with registry_store.database(app.DATABASE) as db:
            self.assertEqual(len(registry_store.pending(db)), 1)
        delivered = []
        app.deliver_pending(send=lambda *args: delivered.append(args))
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0][1:3], ('-100123', 42))
        self.assertIn('year_number=2', delivered[0][3])
        self.assertEqual(app.deliver_pending(send=lambda *args: delivered.append(args)), 0)
        self.assertEqual(len(delivered), 1)

    def test_partial_delivery_resumes_without_repeating_successes(self):
        with registry_store.database(app.DATABASE) as db:
            registry_store.store_complete(db, [item('1')], now=10)
            registry_store.store_complete(db, [item('1'), item('2'), item('3')], now=20)
        app.OPTIONS.update(registry_telegram_token='123:' + 'a'*25, registry_telegram_chat='-100123',
                           registry_telegram_topic_id=42)
        delivered = []
        def partial_send(token, chat, topic, message):
            if 'year_number=3' in message:
                raise OSError('network')
            delivered.append(message)
        with self.assertRaises(OSError):
            app.deliver_pending(send=partial_send)
        with registry_store.database(app.DATABASE) as db:
            self.assertEqual([entry['record'] for entry in registry_store.pending(db)], ['3'])
        self.assertEqual(app.deliver_pending(send=lambda *args: delivered.append(args[3])), 1)
        self.assertEqual(len(delivered), 2)
        self.assertIn('year_number=2', delivered[0])
        self.assertIn('year_number=3', delivered[1])

    def test_missing_topic_keeps_pending_notifications(self):
        with registry_store.database(app.DATABASE) as db:
            registry_store.store_complete(db, [item('1')], now=10)
            registry_store.store_complete(db, [item('2')], now=20)
        app.OPTIONS.update(registry_telegram_token='123:' + 'a'*25, registry_telegram_chat='-100123')
        self.assertEqual(app.deliver_pending(send=lambda *_: self.fail('unexpected delivery')), 0)
        with registry_store.database(app.DATABASE) as db:
            self.assertEqual([entry['record'] for entry in registry_store.pending(db)], ['2'])

    def test_test_message_uses_configured_topic(self):
        app.OPTIONS.update(registry_telegram_token='123:' + 'a'*25, registry_telegram_chat='-100123',
                           registry_telegram_topic_id=42)
        with patch.object(app, 'send_telegram') as send:
            self.assertIn('42', app.test_telegram())
            self.assertEqual(send.call_args.args[1:3], ('-100123', 42))
            self.assertIn('тестовое уведомление', send.call_args.args[3])

    def test_personal_alert_retries_and_deduplicates_an_active_error(self):
        app.OPTIONS.update(registry_telegram_token='123:' + 'a'*25, registry_telegram_error_chat='123456')
        app.operation_error('Проверка реестра', 'ошибка страницы')
        with patch.object(app, 'send_telegram', side_effect=ValueError('network')):
            with self.assertRaises(ValueError):
                app.deliver_error_alerts()
        with patch.object(app, 'send_telegram') as send:
            app.deliver_error_alerts()
            app.operation_error('Проверка реестра', 'ошибка страницы')
            app.deliver_error_alerts()
            send.assert_called_once()
            self.assertEqual(send.call_args.args[1:3], ('123456', None))
            self.assertIn('ошибка страницы', send.call_args.args[3])
            app.operation_error('Проверка реестра')
            app.operation_error('Проверка реестра', 'ошибка страницы')
            app.deliver_error_alerts()
            self.assertEqual(send.call_count, 2)

    def test_scheduler_uses_last_success_across_restarts(self):
        with patch.object(app, 'start_batch') as start, patch.object(app.time, 'time', return_value=100000):
            with patch.object(app.time, 'sleep', side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    app.scheduler()
            start.assert_called_once_with()
            start.reset_mock()
            with registry_store.database(app.DATABASE) as db:
                registry_store.store_complete(db, [item('1')], now=99000)
            with patch.object(app.time, 'sleep', side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    app.scheduler()
            start.assert_not_called()
            with registry_store.database(app.DATABASE) as db:
                registry_store.store_complete(db, [item('1')], now=10000)
            with patch.object(app.time, 'sleep', side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    app.scheduler()
            start.assert_called_once_with()

    def test_empty_result_requires_registry_grid(self):
        header = '<input id="searchProduct" name="name" value="missing">'
        empty = '<div class="cards-empty"><p>Записи не найдены</p></div>'
        with self.assertRaises(ValueError):
            registry_export.collect(lambda url: header + empty, 'https://danger.gskp.by/products-registry', 'name', 'missing', None)
        content = header + '<div id="cardsGrid">' + empty + '</div>'
        self.assertEqual(registry_export.collect(lambda url: content, 'https://danger.gskp.by/products-registry', 'name', 'missing', None), ([], 0))
        no_grid = header + empty + '<footer role="contentinfo"></footer>'
        self.assertEqual(registry_export.collect(lambda url: no_grid, 'https://danger.gskp.by/products-registry', 'name', 'missing', None), ([], 0))

    def test_pagination_must_be_complete_and_consistent(self):
        def page(start, end, total, records):
            cards = ''.join(f'<article class="rc" aria-label="{number}. Model A123">'
                            '<dd class="rc-field-value--measure">Запрет</dd></article>' for number in records)
            return ('<input id="searchProduct" name="name" value="test"><div id="cardsGrid">'
                    + cards + '</div><div id="pageInfo">Показано '
                    + f'{start} - {end} из {total}</div>')
        first = page(1, 10, 11, range(1, 11))
        last = page(11, 11, 11, [11])
        pages = [first, last]
        rows, total = registry_export.collect(lambda url: pages.pop(0),
            'https://danger.gskp.by/products-registry', 'name', 'test', None)
        self.assertEqual((len(rows), total), (11, 11))
        pages = [first, page(11, 11, 12, [11])]
        with self.assertRaises(ValueError):
            registry_export.collect(lambda url: pages.pop(0),
                'https://danger.gskp.by/products-registry', 'name', 'test', None)


if __name__ == '__main__':
    unittest.main()
