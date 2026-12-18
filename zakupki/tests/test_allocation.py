import unittest

from allocation import allocate, calculate


class AllocationTests(unittest.TestCase):
    def test_multiple_stores_do_not_reuse_stock_and_store_precedes_warehouse(self):
        places = [
            dict(id=1, region_id=1, kind='warehouse', stock=5, norm=4),
            dict(id=2, region_id=1, kind='store', stock=0, norm=4),
            dict(id=3, region_id=1, kind='store', stock=0, norm=4),
        ]
        result = allocate(places)
        self.assertEqual([x['quantity'] for x in result['transfers']], [4, 1])
        self.assertEqual(result['uncovered'], 7)
        self.assertEqual(result['transfers'][-1]['after'], 0)

    def test_local_source_first_and_zero_norm_is_uncontrolled(self):
        places = [
            dict(id=1, region_id=2, kind='warehouse', stock=5, norm=None),
            dict(id=2, region_id=1, kind='warehouse', stock=2, norm=0),
            dict(id=3, region_id=1, kind='store', stock=0, norm=4),
            dict(id=4, region_id=1, kind='store', stock=0, norm=0),
        ]
        result = allocate(places)
        self.assertEqual([x['source'] for x in result['transfers']], [2, 1])
        self.assertEqual(result['total_need'], 4)

    def test_unknown_stock_is_rejected(self):
        with self.assertRaises(ValueError):
            allocate([dict(id=1, region_id=1, kind='store', stock=None, norm=1)])

    def test_pooled_region_cannot_cover_itself_and_its_norm_is_protected(self):
        regions = [
            dict(id=1, name='А', mode='region', norm=5, places=[
                dict(id=1, name='А склад', kind='warehouse', stock=8, norm=None)]),
            dict(id=2, name='Б', mode='region', norm=6, places=[
                dict(id=2, name='Б склад', kind='warehouse', stock=2, norm=None)]),
        ]
        result = calculate(dict(article='1', regions=regions))
        self.assertEqual(result['total_need'], 4)
        self.assertEqual(result['uncovered'], 1)
        self.assertEqual([(t['source'], t['destination_region'], t['quantity']) for t in result['transfers']], [(1, 2, 3)])

    def test_store_priority_can_create_source_region_deficit(self):
        regions = [
            dict(id=1, name='А', mode='region', norm=5, places=[
                dict(id=1, name='А склад', kind='warehouse', stock=5, norm=None)]),
            dict(id=2, name='Б', mode='locations', norm=4, places=[
                dict(id=2, name='Б магазин', kind='store', stock=0, norm=4)]),
        ]
        result = calculate(dict(article='1', regions=regions))
        self.assertEqual(result['total_need'], 8)
        self.assertEqual(result['uncovered'], 4)
        self.assertEqual(result['transfers'][0]['after'], 1)
        self.assertEqual(result['transfers'][0]['source_region_norm'], 5)

    def test_unavailable_details_and_unclassified_stock_do_not_claim_success(self):
        regions = [dict(id=1, name='А', mode='locations', norm=1, places=[
            dict(id=1, name='Место', kind='unknown', stock=1, norm=1)])]
        self.assertEqual(calculate(dict(article='1', regions=regions), detailed=False)['status'], 'Нет актуальных остатков')
        self.assertEqual(calculate(dict(article='1', regions=regions))['status'], 'Нет расчёта')
        self.assertEqual(calculate(dict(article=None, regions=regions))['status'], 'Нет актуальных остатков')


if __name__ == '__main__':
    unittest.main()
