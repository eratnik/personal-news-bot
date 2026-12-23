import unittest
from datetime import date, datetime, timezone
from decimal import Decimal as D

from domain import Movement, allocated_delivery_totals, consumption, debt, delivery_total, deviation, forecast, plan_forecast, stock_deadline, order_remaining, daily_payment


class DomainTests(unittest.TestCase):
    def test_zero_plan_matches_absent_plan_and_is_calculated_today(self):
        measured=date(2026,11,27); today=date(2026,12,21); plan_day=date(2026,12,1)
        zero=plan_forecast(D(0),measured,[],D(6000),today,plan_day,D(0))
        missing=plan_forecast(D(0),measured,[],D(6000),today,None,D(0))
        self.assertEqual(zero,missing)
        self.assertEqual(zero['forecast'],D(-4800))
        self.assertEqual(zero['target'],today)
        positive=plan_forecast(D(0),measured,[],D(6000),today,plan_day,D(1))
        self.assertEqual(positive['target'],date(2027,1,15))
        self.assertEqual(positive['forecast'],D(-9800))

    def test_plan_forecast_uses_larger_rate_once_over_45_days(self):
        start=date(2026,1,1); today=date(2026,1,16)
        result=plan_forecast(D(1000),start,[],D(600),today,start,D(1350))
        self.assertEqual(result['current'],D(550))
        self.assertEqual(result['forecast'],D(-350))
        self.assertEqual(result['target'],date(2026,2,15))
        self.assertEqual(stock_deadline(result['current'],today,result['daily_rate'],result['plan_end'],D(600)),'2026-02-03')
        lower=plan_forecast(D(1000),start,[],D(600),today,start,D(720))
        self.assertEqual(lower['current'],D(700))
        self.assertEqual(lower['forecast'],D(100))

    def test_plan_forecast_stock_dates_deliveries_expiration_and_missing_plan(self):
        now=date(2026,2,20)
        result=plan_forecast(D(2000),date(2025,12,22),[Movement(date(2026,1,10),D(100)),Movement(date(2026,3,1),D(500))],D(300),now,date(2026,1,1),D(900))
        self.assertEqual(result['current'],D(1050)) # 10 days before, 45 during, 5 after
        self.assertEqual(result['forecast'],D(1050))
        self.assertEqual(result['target'],now)
        unplanned=plan_forecast(D(2000),date(2025,12,22),[],D(300),now,None,D(900))
        self.assertEqual(unplanned['forecast'],D(1400))
        self.assertEqual(stock_deadline(D(100),date(2026,2,10),D(20),date(2026,2,15),D(300)),'2026-02-15')

    def test_forecast_details_use_the_same_movements_and_rates(self):
        measured=date(2026,1,1); now=date(2026,1,10)
        noon=datetime(2026,1,1,12,tzinfo=timezone.utc)
        movements=[Movement(measured,D(10),datetime(2026,1,1,9,tzinfo=timezone.utc)),
                   Movement(measured,D(20),datetime(2026,1,1,18,tzinfo=timezone.utc)),
                   Movement(measured,D(30)),Movement(date(2026,1,5),D(100)),Movement(date(2026,1,11),D(200))]
        result=plan_forecast(D(1000),measured,movements,D(300),now,date(2026,1,4),D(900),noon,True)
        details=result['details']
        self.assertEqual(details['included'],[movements[1],movements[3]])
        self.assertEqual((details['incoming'],details['past_usage'],result['current']), (D(120),D(150),D(970)))
        self.assertEqual((details['past']['baseline_days'],details['past']['plan_days']),(3,6))
        self.assertEqual((result['future_usage'],result['forecast'],result['target']),(D(780),D(190),date(2026,2,18)))
        self.assertEqual((details['future']['baseline_days'],details['future']['plan_days']),(0,39))
        expired=plan_forecast(D(2000),date(2025,12,22),[],D(300),date(2026,2,20),date(2026,1,1),D(900),include_details=True)
        self.assertEqual((expired['details']['past']['baseline_days'],expired['details']['past']['plan_days']),(15,45))
        self.assertEqual(expired['forecast'],D(950))
        zero=plan_forecast(D(2000),measured,[],D(300),now,measured,D(0),include_details=True)
        self.assertIsNone(zero['details']['plan_rate'])
        self.assertEqual(zero['target'],now)

    def test_forecast_does_not_count_delivery_on_stock_date_or_future(self):
        movements = [Movement(date(2026, 1, 1), D(100)), Movement(date(2026, 1, 5), D(7)), Movement(date(2026, 2, 1), D(50))]
        self.assertEqual(forecast(D(10), date(2026, 1, 1), movements, D(60), date(2026, 1, 11)), D(-3))

    def test_same_day_delivery_uses_recorded_order_when_known(self):
        morning=datetime(2026,1,1,9,tzinfo=timezone.utc)
        noon=datetime(2026,1,1,12,tzinfo=timezone.utc)
        evening=datetime(2026,1,1,18,tzinfo=timezone.utc)
        movements=[Movement(date(2026,1,1),D(10),morning),Movement(date(2026,1,1),D(20),evening),Movement(date(2026,1,1),D(99))]
        self.assertEqual(forecast(D(100),date(2026,1,1),movements,D(0),date(2026,1,1),noon),D(120))

    def test_deviation_and_missing_samples(self):
        samples = [Movement(date(2026, 1, 1), D(100)), Movement(date(2026, 1, 31), D(40))]
        self.assertEqual(deviation(samples, [], D(50), date(2026, 1, 31)), D(20))
        self.assertIsNone(deviation(samples[:1], [], D(50), date(2026, 1, 31)))
        self.assertIsNone(deviation(samples, [], D(0), date(2026, 1, 31)))

    def test_orders_recompute_and_forced_completion(self):
        self.assertEqual(order_remaining(D(100), [(D(30), False), (D(20), False)]), D(50))
        self.assertEqual(order_remaining(D(100), [(D(30), True)]), D(0))
        self.assertEqual(order_remaining(D(100), [(D(130), False)]), D(0))

    def test_money(self):
        total = delivery_total([(D(3), D('0.19'))])
        self.assertEqual(total, D('0.68'))
        self.assertEqual(debt(D('10.00'), [total], [D('2.00')]), D('8.68'))

    def test_daily_payment_allocates_oldest_and_keeps_overdue_separate(self):
        today=date(2026,3,3)
        deliveries=[(date(2026,1,1),D(100)),(date(2026,2,15),D(420)),(date(2026,1,31),D(210)),(date(2026,4,1),D(999))]
        payments=[(date(2026,2,1),D(120)),(date(2026,4,1),D(999))]
        overdue,daily=daily_payment(D(50),deliveries,payments,today)
        self.assertEqual(overdue,D('30.00'))
        self.assertEqual(daily,D('23.98'))

    def test_daily_payment_due_today_prepayment_and_opening_credit(self):
        today=date(2026,3,2)
        self.assertEqual(daily_payment(D(50),[(date(2026,1,1),D(100))],[],today),(D('50.00'),D('100.00')))
        self.assertEqual(daily_payment(D(-10),[(date(2026,1,1),D(100))],[(today,D(200))],today),(D('0.00'),D('0.00')))

    def test_delivery_line_rounding_matches_document_total(self):
        lines=[(D(1),D('0.005')) for _ in range(100)]
        allocated=allocated_delivery_totals(lines)
        self.assertEqual(sum(allocated),delivery_total(lines))
        self.assertTrue(all(x>=0 for x in allocated))

    def test_consumption_linear_percentile(self):
        self.assertEqual(consumption([D(0), D(10), D(20), D(30)]), D('18.75'))


if __name__ == '__main__':
    unittest.main()
