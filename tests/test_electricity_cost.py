"""Billing uses authoritative tariff totals and matching supplier coverage."""
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.append(str(Path(__file__).parents[1] / 'custom_components' / 'shs_energy'))
from shs_core.electricity_cost import grid_cost_history, electricity_cost_history
from shs_core.entity_views import ShsVariableElectricityCostSensor
from shs_core.tariff import calculate_month, display_components
from test_tariff import TZ, catalog, config, hourly_readings


def supplier_day(day, cost=100, credit=2, hours=24):
    return dict(date=day, import_cost_sek=cost, export_credit_sek=credit, priced_hours=hours)


class ElectricityCostTests(unittest.TestCase):
    def test_graph_uses_coverage_dates_and_matches_monthly_calculation(self):
        prices = catalog(config(include_vat=True))
        readings = hourly_readings(date(2026, 11, 1), date(2026, 11, 30))
        grid = grid_cost_history(prices, readings)
        result = electricity_cost_history(grid, [supplier_day(f'2026-11-{day:02}')
            for day in range(1, 31)], TZ)
        invoice = calculate_month(prices, readings, '2026-11-01')
        fixed = sum(row['amount_sek'] for row in display_components(invoice)
                    if row['category'] == 'fixed_fee')
        self.assertEqual(len(result), 30)
        self.assertEqual(result[-1]['date'], '2026-11-30')
        self.assertEqual(result[-1]['supplier_cost_sek'], 2940)
        self.assertEqual(result[-1]['variable_cost_sek'], round(invoice['total_amount_sek'] - fixed + 2940, 2))
        self.assertEqual(result[-1]['total_cost_sek'], round(invoice['total_amount_sek'] + 2940, 2))

    def test_month_reset_retains_previous_month_and_does_not_carry_supplier_spend(self):
        prices = catalog(config(include_vat=True))
        readings = hourly_readings(date(2026, 11, 1), date(2026, 12, 2))
        supplier = [supplier_day(f'2026-11-{day:02}') for day in range(1, 31)]
        supplier += [supplier_day('2026-12-01', cost=10), supplier_day('2026-12-02', cost=20)]
        result = electricity_cost_history(grid_cost_history(prices, readings), supplier, TZ)
        self.assertEqual(result[-3]['date'], '2026-11-30')
        self.assertEqual(result[-2]['supplier_cost_sek'], 8)
        self.assertEqual(result[-1]['supplier_cost_sek'], 26)
        self.assertEqual(result[-1]['billing_month'], '2026-12-01')

    def test_missing_supplier_day_or_hours_does_not_understate_total_and_repairs(self):
        grid = grid_cost_history(catalog(config()), hourly_readings(date(2026, 11, 1), date(2026, 11, 3)))
        for middle in ([], [supplier_day('2026-11-02', hours=23)]):
            supplier = [supplier_day('2026-11-01'), supplier_day('2026-11-03'), *middle]
            result = electricity_cost_history(grid, supplier, TZ)
            self.assertIsNone(result[-1]['variable_cost_sek'])
            self.assertEqual(result[-1]['missing_days'], ['2026-11-02'])
        result = electricity_cost_history(grid, [supplier_day(f'2026-11-{day:02}') for day in range(1, 4)], TZ)
        self.assertEqual(result[-1]['supplier_cost_sek'], 294)
        self.assertEqual(result[-1]['missing_days'], [])

    def test_missing_grid_day_is_reported_without_hiding_supplier_charge(self):
        readings = hourly_readings(date(2026, 11, 1), date(2026, 11, 3))
        readings = [row for row in readings if row.start.astimezone(TZ).day != 2]
        grid = grid_cost_history(catalog(config()), readings)
        result = electricity_cost_history(grid, [supplier_day(f'2026-11-{day:02}') for day in range(1, 4)], TZ)
        self.assertEqual(result[-1]['missing_days'], ['2026-11-02'])
        self.assertIsNone(result[-1]['variable_cost_sek'])

    def test_dst_day_accepts_25_priced_hours(self):
        readings = hourly_readings(date(2026, 10, 1), date(2026, 10, 25))
        grid = grid_cost_history(catalog(config()), readings)
        supplier = [supplier_day(f'2026-10-{day:02}', hours=25 if day == 25 else 24) for day in range(1, 26)]
        result = electricity_cost_history(grid, supplier, TZ)
        self.assertEqual(result[-1]['missing_days'], [])
        self.assertEqual(result[-1]['supplier_cost_sek'], 2450)

    def test_incomplete_first_grid_day_does_not_make_a_complete_month(self):
        readings = hourly_readings(date(2026, 11, 1), date(2026, 11, 3))[1:]
        result = electricity_cost_history(grid_cost_history(catalog(config()), readings),
            [supplier_day(f'2026-11-{day:02}') for day in range(1, 4)], TZ)
        self.assertEqual(result[-1]['missing_days'], ['2026-11-01'])
        self.assertIsNone(result[-1]['variable_cost_sek'])

    def test_export_and_negative_prices_are_not_clamped(self):
        grid = grid_cost_history(catalog(config()), hourly_readings(date(2026, 11, 1), date(2026, 11, 1)))
        result = electricity_cost_history(grid, [supplier_day('2026-11-01', cost=-5, credit=10)], TZ)
        self.assertEqual(result[-1]['supplier_cost_sek'], -15)
        self.assertLess(result[-1]['variable_cost_sek'], 0)

    def test_sensor_exposes_the_same_total_and_dated_history(self):
        history = electricity_cost_history(
            grid_cost_history(catalog(config()), hourly_readings(date(2026, 11, 1), date(2026, 11, 1))),
            [supplier_day('2026-11-01')], TZ)
        sensor = ShsVariableElectricityCostSensor(SimpleNamespace(
            entry=SimpleNamespace(entry_id='home'), electricity_cost_history=history, data={}))
        self.assertEqual(sensor.native_value, history[-1]['variable_cost_sek'])
        self.assertEqual(sensor.extra_state_attributes['history'], history)
        self.assertEqual(sensor.extra_state_attributes['coverage_end'], '2026-11-01')


class DurableElectricityCostTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_history_fetches_tariffs_before_status_cache_is_ready(self):
        from household_fixture import Rig
        household = Rig().household
        household.client.tariff = AsyncMock(return_value=catalog(config(include_vat=True)))
        household._hourly_grid_readings = AsyncMock(return_value=
            hourly_readings(date(2026, 11, 1), date(2026, 12, 2)))
        with patch('shs_core.household.datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 3, 12, tzinfo=TZ)
            calculations, _, attempted = await household._tariff_calculations(
                {'grid_import': ['sensor.grid']}, 1, {})
        self.assertTrue(attempted)
        self.assertEqual(calculations[-1]['coverage_end'], '2026-12-02')
        self.assertEqual(household._billing_grid_history[-1]['date'], '2026-12-02')
        household.client.tariff.assert_awaited_once()

    async def test_failed_startup_tariff_download_is_not_successful_empty_history(self):
        from household_fixture import Rig
        from shs_core.api import ShsApiError
        household = Rig().household
        household.client.tariff = AsyncMock(side_effect=ShsApiError('offline'))
        with self.assertRaisesRegex(ShsApiError, 'offline'):
            await household._tariff_calculations({'grid_import': ['sensor.grid']}, 1, {})

    async def test_local_costs_survive_failed_upload_and_restart(self):
        from household_fixture import Rig
        from shs_core.api import ShsApiError
        rig = Rig(now=datetime(2026, 11, 2, 12, tzinfo=timezone.utc))
        household = rig.household
        grid = grid_cost_history(catalog(config()),
            hourly_readings(date(2026, 11, 1), date(2026, 11, 1)))
        household._daily_changes = AsyncMock(return_value={})
        async def tariffs(*args):
            household._billing_grid_history = grid
            return [], 'catalog-hash', True
        household._tariff_calculations = AsyncMock(side_effect=tariffs)
        household._supplier_daily_costs = AsyncMock(return_value=[supplier_day('2026-11-01')])
        household.client.push_readings = AsyncMock(side_effect=ShsApiError('offline'))
        await household.async_push_days(1)
        saved = rig.records.saved['electricity_cost_history']
        self.assertEqual(saved, household.electricity_cost_history)
        self.assertEqual(saved[-1]['supplier_cost_sek'], 98)
        restarted = Rig(stored=rig.records.saved).household
        restarted._daily_changes = AsyncMock(return_value={})
        restarted._tariff_calculations = AsyncMock(return_value=([], None, False))
        restarted._supplier_daily_costs = AsyncMock(side_effect=ShsApiError('offline'))
        await restarted.async_push_days(1)
        self.assertEqual(restarted.electricity_cost_history, saved)


if __name__ == '__main__':
    unittest.main()
