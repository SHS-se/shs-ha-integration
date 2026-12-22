"""Billing uses authoritative tariff totals and matching supplier coverage."""
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.append(str(Path(__file__).parents[1] / 'custom_components' / 'shs_energy'))
from shs_core.electricity_cost import (
    BridgedGridEnergy, HourlyGridReadings, bridged_supplier_costs, grid_cost_history, electricity_cost_history)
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


def local_hour(day, hour):
    return datetime(2026, 11, day, hour, tzinfo=TZ).astimezone(timezone.utc)


class BridgedGapTests(unittest.TestCase):
    """A meter unreadable for some hours whose counter carried the energy across.

    Synthetic: on 2 November the meter has no readings from 12:00 to 16:00 and
    reads 0.8 kWh more once it is back.
    """

    def setUp(self):
        self.prices = catalog(config())
        self.gap = [local_hour(2, hour) for hour in range(12, 16)]
        self.whole = hourly_readings(date(2026, 11, 1), date(2026, 11, 3), imports={(date(2026, 11, 2), 9): 2.0})
        self.measured = [row for row in self.whole if row.start not in self.gap]
        self.carried = BridgedGridEnergy(self.gap[0], local_hour(2, 16), import_kwh=0.8)
        self.hourly_prices = {row.start: {'import': 1.0, 'export': 0.5} for row in self.whole}
        self.supplier = [supplier_day('2026-11-01'), supplier_day('2026-11-02', hours=20), supplier_day('2026-11-03')]

    def estimates(self):
        return bridged_supplier_costs([self.carried], self.hourly_prices,
                                      [row.start for row in self.measured], TZ)

    def test_carried_energy_is_billed_and_the_day_is_marked_as_an_estimate(self):
        grid = grid_cost_history(self.prices, self.measured, [self.carried])
        every_hour_measured = grid_cost_history(self.prices, hourly_readings(
            date(2026, 11, 1), date(2026, 11, 3),
            imports={(date(2026, 11, 2), 9): 2.0, **{(date(2026, 11, 2), hour): 0.2 for hour in range(12, 16)}}))
        self.assertEqual([row['grid_cost_sek'] for row in grid],
                         [row['grid_cost_sek'] for row in every_hour_measured])
        self.assertEqual([row['missing_grid_days'] for row in grid], [[], [], []])
        self.assertEqual([row['estimated_grid_days'] for row in grid], [[], ['2026-11-02'], ['2026-11-02']])

        result = electricity_cost_history(grid, self.supplier, TZ, self.estimates())
        self.assertEqual(result[-1]['missing_days'], [])
        self.assertEqual(result[-1]['estimated_days'], ['2026-11-02'])
        self.assertNotIn('estimated_days', result[0])
        self.assertEqual(result[-1]['supplier_cost_sek'], round(3 * 98 + 0.8, 2))
        self.assertEqual(result[-1]['variable_cost_sek'],
                         round(result[-1]['grid_variable_cost_sek'] + 3 * 98 + 0.8, 2))
        sensor = lambda rows: ShsVariableElectricityCostSensor(SimpleNamespace(
            entry=SimpleNamespace(entry_id='home'), electricity_cost_history=rows, data={}))
        self.assertEqual(sensor(result).native_value, result[-1]['variable_cost_sek'])
        self.assertEqual(sensor(result).extra_state_attributes['estimated_days'], ['2026-11-02'])
        self.assertEqual(sensor(result[:1]).extra_state_attributes['estimated_days'], [])

    def test_carried_energy_is_valued_at_the_dearest_hour_of_the_gap(self):
        """When inside the gap it was used is unknown, so the estimate must not be too cheap."""
        self.hourly_prices[self.gap[2]] = {'import': 3.0, 'export': 0.9}
        self.hourly_prices[self.gap[1]] = {'import': 0.1, 'export': 0.2}
        both = bridged_supplier_costs(
            [self.carried, BridgedGridEnergy(self.gap[0], local_hour(2, 16), export_kwh=0.4)],
            self.hourly_prices, [row.start for row in self.measured], TZ)['2026-11-02']
        self.assertEqual(both['hours'], 4)
        self.assertAlmostEqual(both['import_kwh'], 0.8)
        self.assertAlmostEqual(both['import_cost_sek'], 0.8 * 3.0)
        self.assertAlmostEqual(both['export_credit_sek'], 0.4 * 0.2)

    def test_a_gap_over_midnight_shares_its_energy_between_the_days(self):
        carried = BridgedGridEnergy(local_hour(2, 22), local_hour(3, 2), import_kwh=0.8)
        measured = [row for row in self.whole if not local_hour(2, 22) <= row.start < local_hour(3, 2)]
        grid = grid_cost_history(self.prices, measured, [carried])
        self.assertEqual(grid[-1]['estimated_grid_days'], ['2026-11-02', '2026-11-03'])
        estimates = bridged_supplier_costs([carried], self.hourly_prices, [row.start for row in measured], TZ)
        self.assertEqual({day: (value['hours'], round(value['import_kwh'], 3)) for day, value in estimates.items()},
                         {'2026-11-02': (2, 0.4), '2026-11-03': (2, 0.4)})

    def test_a_gap_nothing_carried_energy_across_is_still_missing(self):
        """Unchanged: a day whose energy is not known has no figure, and neither has its month."""
        grid = grid_cost_history(self.prices, self.measured)
        self.assertEqual(grid[-1]['missing_grid_days'], ['2026-11-02'])
        self.assertEqual(grid[-1]['estimated_grid_days'], [])
        result = electricity_cost_history(grid, self.supplier, TZ)
        self.assertIsNone(result[-1]['variable_cost_sek'])
        self.assertNotIn('estimated_days', result[-1])

    def test_carried_energy_without_a_price_leaves_the_day_missing(self):
        del self.hourly_prices[self.gap[1]]
        grid = grid_cost_history(self.prices, self.measured, [self.carried])
        result = electricity_cost_history(grid, self.supplier, TZ, self.estimates())
        self.assertEqual(result[-1]['missing_days'], ['2026-11-02'])
        self.assertNotIn('estimated_days', result[-1])
        self.assertIsNone(result[-1]['variable_cost_sek'])

    def test_a_supplier_day_short_of_hours_the_gap_does_not_explain_is_still_missing(self):
        self.supplier[1] = supplier_day('2026-11-02', hours=19)
        grid = grid_cost_history(self.prices, self.measured, [self.carried])
        result = electricity_cost_history(grid, self.supplier, TZ, self.estimates())
        self.assertEqual(result[-1]['missing_days'], ['2026-11-02'])
        self.assertIsNone(result[-1]['variable_cost_sek'])

    def test_an_hour_one_meter_measured_is_not_counted_twice(self):
        """Two import meters: one read every hour, the other carried energy across the gap."""
        grid = grid_cost_history(self.prices, self.whole, [self.carried])
        self.assertEqual(grid[-1]['estimated_grid_days'], ['2026-11-02'])
        estimates = bridged_supplier_costs([self.carried], self.hourly_prices,
                                           [row.start for row in self.whole], TZ)
        self.assertEqual(estimates['2026-11-02']['hours'], 0)
        self.supplier[1] = supplier_day('2026-11-02')
        result = electricity_cost_history(grid, self.supplier, TZ, estimates)
        self.assertEqual(result[-1]['missing_days'], [])
        self.assertEqual(result[-1]['supplier_cost_sek'], round(3 * 98 + 0.8, 2))


class DurableElectricityCostTests(unittest.IsolatedAsyncioTestCase):
    async def test_upload_keeps_measured_hours_only_while_local_billing_counts_carried_energy(self):
        """The website is sent what was measured; the estimate stays in the app."""
        from household_fixture import Rig
        household = Rig().household
        household.client.tariff = AsyncMock(return_value=catalog(config(include_vat=True)))
        gap = [local_hour(2, hour) for hour in range(12, 16)]
        measured = [row for row in hourly_readings(date(2026, 11, 1), date(2026, 11, 3)) if row.start not in gap]
        household._hourly_grid_readings = AsyncMock(return_value=HourlyGridReadings(
            measured, [BridgedGridEnergy(gap[0], local_hour(2, 16), import_kwh=0.8)]))
        with patch('shs_core.household.datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 4, 12, tzinfo=TZ)
            calculations, _, _ = await household._tariff_calculations({'grid_import': ['sensor.grid']}, 1, {})
        self.assertEqual(calculations[-1]['missing_days'], ['2026-11-02'])
        self.assertEqual(calculations[-1]['grid_import_kwh'], 0)
        self.assertEqual(household._billing_grid_history[-1]['missing_grid_days'], [])
        self.assertEqual(household._billing_grid_history[-1]['estimated_grid_days'], ['2026-11-02'])

    async def test_supplier_upload_rows_leave_carried_energy_out(self):
        from household_fixture import Rig
        household = Rig().household
        start, end = local_hour(2, 11), local_hour(2, 17)
        household._hourly_grid_readings = AsyncMock(return_value=HourlyGridReadings(
            [SimpleNamespace(start=start, import_kwh=2, export_kwh=0),
             SimpleNamespace(start=local_hour(2, 16), import_kwh=1, export_kwh=0)],
            [BridgedGridEnergy(local_hour(2, 12), local_hour(2, 16), import_kwh=0.8)]))
        hours = [start + index * (local_hour(2, 12) - start) for index in range(6)]
        payload = {'configuration': {}, 'terms_valid_from': '2026-01-01'}
        household.client.prices = AsyncMock(return_value=payload)
        with patch('shs_core.household.validate_supplier_prices'), \
                patch('shs_core.household.hourly_supplier_price_means',
                      return_value={hour: {'import': 1.5, 'export': 0.5} for hour in hours}):
            rows = await household._supplier_daily_costs({}, start, end)
        self.assertEqual(rows, [{'date': '2026-11-02', 'import_kwh': 3, 'import_cost_sek': 4.5,
                                 'export_kwh': 0, 'export_credit_sek': 0, 'priced_hours': 2}])
        estimate = household._billing_supplier_estimates['2026-11-02']
        self.assertEqual(estimate['hours'], 4)
        self.assertAlmostEqual(estimate['import_cost_sek'], 1.2)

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
