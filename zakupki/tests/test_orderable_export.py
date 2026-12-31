import io
import sys
import unittest
from pathlib import Path
from openpyxl import load_workbook
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import stock_export
import monitor


class OrderableExportTests(unittest.TestCase):
    def test_only_uncovered_products_and_real_location_deviations(self):
        def product(name, uncovered, deviation):
            return {'name': name, 'article': '=123', 'recommendation': {'status': 'Требуется закупка', 'uncovered': uncovered,
                                                                      'deficits': [{'region_id': 1, 'uncovered': uncovered}]},
                    'regions': [{'id': 1, 'name': 'Минск', 'norm': 5, 'places': [{'id': 2, 'name': 'Магазин', 'deviation': deviation},
                                                                       {'id': 3, 'name': 'Склад', 'deviation': None}]}]}
        snapshot = {'detailed': True, 'products': [product('Потребность', 3, -4), product('Покрыто', 0, -2)]}
        ws = load_workbook(io.BytesIO(stock_export.orderable_workbook(snapshot))).active
        self.assertEqual(list(ws.values), [('Артикул 1С', 'Наименование товара', 'Минск · Магазин', 'Минск · Склад',
                                            'Минск · не покрыто', 'Всего не покрыто'),
                                           ('=123', 'Потребность', -4, None, 3, 3)])
        self.assertEqual(ws['A2'].data_type, 's')
        unconfigured = product('Без регионального норматива', 3, None)
        unconfigured['regions'][0]['norm'] = None
        ws = load_workbook(io.BytesIO(stock_export.orderable_workbook({'detailed': True, 'products': [unconfigured]}))).active
        self.assertIsNone(ws['E2'].value)
        self.assertEqual(ws['F2'].value, 3)
        with self.assertRaises(ValueError):
            stock_export.orderable_workbook({'detailed': False, 'products': []})

    def test_defaults_and_editor_permissions(self):
        from unittest.mock import patch
        with patch.dict(monitor.OPTIONS, {}, clear=True):
            self.assertFalse(monitor.notification_enabled('stock_alerts_enabled'))
            self.assertTrue(monitor.notification_enabled('goal_alerts_enabled'))
        with patch.dict(monitor.OPTIONS, {'stock_alerts_enabled': True}, clear=True):
            self.assertTrue(monitor.notification_enabled('stock_alerts_enabled'))
        self.assertIn('stock_reports_save_all', monitor.EDITOR_ACTIONS)
        self.assertIn('stock_report_retry', monitor.EDITOR_ACTIONS)

