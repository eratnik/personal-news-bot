import unittest
from decimal import Decimal as D
from pricing import Offer, Rule, calculate_price, select_offer


class PricingTests(unittest.TestCase):
    def test_selection_and_priority(self):
        offers = [Offer(1, 1, 0, D('100'), D('3')),
                  Offer(2, 2, 1, D('96'), D('0')),
                  Offer(3, 3, 2, D('114'), D('2'), vat_included=True, vat_rate=D('.2'))]
        selected, base, reasons = select_offer(offers)
        self.assertEqual((selected.id, base), (3, D('95')))
        self.assertIn(2, reasons)
        self.assertEqual(select_offer(offers, strict_priority=True)[0].id, 1)

    def test_markup_margin_and_boundary(self):
        rules = [Rule(1, 0, upper=D('100'), percent=D('.1')),
                 Rule(2, 0, lower=D('100'), percent=D('.15'))]
        self.assertEqual(calculate_price(D('100'), rules, {})[0], D('115'))
        self.assertEqual(calculate_price(D('100'), rules, {}, min_margin=D('.2'))[0], D('125'))

    def test_conflict_blocks(self):
        with self.assertRaisesRegex(ValueError, 'Конфликт'):
            calculate_price(D('100'), [Rule(1, 1, percent=D('.1')), Rule(2, 1, percent=D('.2'))], {})

    def test_rounding_does_not_break_floor(self):
        price, _ = calculate_price(D('100'), [Rule(1, 0)], {}, floor=D('100.01'), step=D('.05'))
        self.assertEqual(price, D('100.05'))

    def test_optional_margin_distinguishes_unset_from_zero(self):
        rules = [Rule(1, 0, fixed=D('80'))]
        self.assertEqual(calculate_price(D('100'), rules, {})[0], D('80'))
        self.assertEqual(calculate_price(D('100'), rules, {}, min_margin=D('0'))[0], D('100'))
        self.assertEqual(calculate_price(D('100'), rules, {}, min_margin=D('.2'))[0], D('125'))

    def test_missing_rate_and_stale_are_excluded(self):
        offers = [Offer(1, 1, 0, D('1'), D('1'), rate_to_byn=None),
                  Offer(2, 2, 0, D('1'), D('1'), fresh=False)]
        selected, _, reasons = select_offer(offers)
        self.assertIsNone(selected)
        self.assertEqual(set(reasons), {1, 2})


if __name__ == '__main__':
    unittest.main()
