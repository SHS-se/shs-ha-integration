"""A day at home is forecast from days at home (docs/vacation-mode.md, home_days.py).

Every figure here is synthetic: a house that draws 1000 W when lived in and
200 W when empty, and a heater that draws 400 W and 40 W.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.append(str(Path(__file__).parents[1] / 'custom_components' / 'shs_energy'))
from shs_core.const import OPTIMISATION_HORIZON_HOURS, OPTIMISATION_PROFILE_DAYS
from shs_core.home_days import HomeDays, days_at_home, is_away, stretches
from shs_core.optimisation import (boiler_daily_energy_forecast, build_base_load_model,
                                   build_device_load_model, utc_slots)
from shs_core.planning_warnings import planning_warning, warning_attention

# A Monday morning, on the quarter.
LEFT = datetime(2026, 11, 2, 8, 0, tzinfo=timezone.utc)
QUARTER = timedelta(minutes=15)
HOME_KWH, EMPTY_KWH = 0.25, 0.05
HEATER_HOME_KWH, HEATER_EMPTY_KWH = 0.1, 0.01
CATEGORIES = {category: [] for category in (
    'total_consumption', 'grid_import', 'grid_export', 'solar_production', 'battery_charge',
    'battery_discharge', 'ev_charging', 'pool_heating', 'heating', 'hot_water')}


def iso(at):
    return at.isoformat()


def record(*, enabled=False, start=None, end=None, since=None, away=()):
    return {'revision': 1, 'enabled': enabled, 'start': start and iso(start), 'end': end and iso(end),
            'since': since and iso(since), 'away': [[iso(a), iso(b)] for a, b in away]}


def window(now, spans=(), days=OPTIMISATION_PROFILE_DAYS):
    """What Home Assistant still has: the last ten days, lived in except inside `spans`."""
    end = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)
    starts = [end - QUARTER * index for index in range(days * 96, 0, -1)]
    empty = lambda at: any(a <= at < b for a, b in spans)
    return ([{'start': iso(at), 'total_load_kwh': EMPTY_KWH if empty(at) else HOME_KWH} for at in starts],
            [{'start': iso(at), 'device_energy_kwh': {'heater': HEATER_EMPTY_KWH if empty(at) else HEATER_HOME_KWH}}
             for at in starts])


class Store:
    def __init__(self, value=None, fails=False):
        self.value, self.saves, self.fails = value, 0, fails

    async def async_load(self):
        if self.fails:
            raise OSError('disk')
        return self.value

    async def async_save(self, value):
        if self.fails:
            raise OSError('disk')
        self.value, self.saves = value, self.saves + 1


class StretchTests(unittest.TestCase):
    def test_the_stretch_in_force_runs_from_when_it_began_until_now(self):
        now = LEFT + timedelta(days=3)
        spans = stretches(record(enabled=True, start=LEFT - timedelta(days=1), end=LEFT + timedelta(days=9), since=LEFT), now)
        # Switched on after its start: empty from when it was switched on.
        self.assertEqual(spans, [(LEFT, now)])
        self.assertTrue(is_away(spans, LEFT))
        self.assertFalse(is_away(spans, now))

    def test_a_vacation_set_ahead_has_not_emptied_the_home_yet(self):
        self.assertEqual(stretches(record(enabled=True, start=LEFT + timedelta(days=2), end=LEFT + timedelta(days=9),
                                          since=LEFT), LEFT + timedelta(days=1)), [])

    def test_a_vacation_past_its_end_but_not_yet_switched_off_ended_at_its_end(self):
        end = LEFT + timedelta(days=9)
        spans = stretches(record(enabled=True, end=end, since=LEFT), end + timedelta(minutes=2))
        self.assertEqual(spans, [(LEFT, end)])

    def test_earlier_stretches_are_read_merged_and_unreadable_ones_ignored(self):
        value = record(away=[(LEFT, LEFT + timedelta(days=2)), (LEFT + timedelta(days=1), LEFT + timedelta(days=4))])
        value['away'] += [['never', 'either'], [iso(LEFT + timedelta(days=9)), iso(LEFT + timedelta(days=8))], 7]
        self.assertEqual(stretches(value, LEFT + timedelta(days=30)), [(LEFT, LEFT + timedelta(days=4))])

    def test_a_record_from_an_older_gateway_labels_nothing(self):
        old = {'revision': 3, 'enabled': True, 'start': iso(LEFT), 'end': None}
        self.assertEqual(stretches(old, LEFT + timedelta(days=3)), [])
        self.assertEqual(stretches(None, LEFT), [])

    def test_the_clock_that_ages_a_day_at_home_stands_still_while_the_home_is_empty(self):
        spans = [(LEFT, LEFT + timedelta(days=21))]
        back = LEFT + timedelta(days=23)
        self.assertEqual(days_at_home(spans, LEFT - timedelta(days=4), back), 6)
        self.assertEqual(days_at_home(spans, LEFT + timedelta(days=5), back), 2)
        self.assertEqual(days_at_home([], LEFT - timedelta(days=4), back), 27)
        self.assertEqual(days_at_home(spans, back, LEFT), 0)


class KeeperTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_home_that_was_never_empty_is_read_as_it_always_was(self):
        store = Store()
        totals, devices = window(LEFT)
        self.assertIsNone(await HomeDays(store).evidence(totals, devices, record(), LEFT, 10))
        self.assertIsNone(await HomeDays(store).evidence(totals, devices, None, LEFT, 10))
        self.assertEqual(store.saves, 0)

    async def test_the_last_days_at_home_are_kept_once_as_the_vacation_begins(self):
        store, keeper = Store(), HomeDays(Store())
        keeper.store = store
        on = record(enabled=True, end=LEFT + timedelta(days=21), since=LEFT)
        now = LEFT + timedelta(hours=1)
        first = await keeper.evidence(*window(now, [(LEFT, now)]), on, now, 10)
        self.assertEqual(store.saves, 1)
        # Ten days, less the hour already inside the vacation.
        self.assertEqual((len(first.totals), first.left_out, first.remembered), (956, 4, 0))
        self.assertEqual({row['total_load_kwh'] for row in first.totals}, {HOME_KWH})
        # The same quarters later in the vacation: nothing new to keep.
        later = LEFT + timedelta(days=3)
        second = await keeper.evidence(*window(later, [(LEFT, later)]), on, later, 10)
        self.assertEqual(store.saves, 1)
        self.assertEqual((len(second.totals), second.left_out, second.remembered), (956, 288, 284))

    async def test_three_weeks_away_the_days_at_home_are_still_there_and_new_ones_replace_them(self):
        store = Store()
        keeper = HomeDays(store)
        end = LEFT + timedelta(days=21)
        on = record(enabled=True, end=end, since=LEFT)
        await keeper.evidence(*window(LEFT + QUARTER, [(LEFT, end)]), on, LEFT + QUARTER, 10)
        # A restart during the vacation loses nothing.
        keeper = HomeDays(store)
        late = LEFT + timedelta(days=20)
        away = await keeper.evidence(*window(late, [(LEFT, end)]), on, late, 10)
        self.assertEqual((len(away.totals), away.left_out, away.remembered), (959, 960, 959))
        self.assertEqual({row['total_load_kwh'] for row in away.totals}, {HOME_KWH})
        self.assertEqual({row['device_energy_kwh']['heater'] for row in away.devices}, {HEATER_HOME_KWH})
        self.assertEqual(away.elapsed_days(LEFT - timedelta(days=2), late), 2)
        # Home again: each new day at home replaces the oldest kept one.
        off = record(away=[(LEFT, end)])
        back = end + timedelta(days=3)
        home = await keeper.evidence(*window(back, [(LEFT, end)]), off, back, 10)
        self.assertEqual((len(home.totals), home.left_out, home.remembered), (960, 672, 672))
        self.assertEqual(store.saves, 1)
        # After ten days at home Home Assistant has them all, and the kept ones are let go.
        settled = end + timedelta(days=10, minutes=15)
        totals, devices = window(settled, [(LEFT, end)])
        last = await keeper.evidence(totals, devices, off, settled, 10)
        self.assertEqual((last.left_out, last.remembered), (0, 0))
        # Home Assistant's own rows, untouched.
        self.assertIs(last.totals, totals)
        self.assertIs(last.devices, devices)
        self.assertEqual((store.saves, store.value['starts']), (2, []))

    async def test_a_record_that_does_not_say_when_the_home_was_empty_touches_nothing_kept(self):
        store = Store()
        keeper = HomeDays(store)
        on = record(enabled=True, end=LEFT + timedelta(days=21), since=LEFT)
        await keeper.evidence(*window(LEFT + QUARTER), on, LEFT + QUARTER, 10)
        kept = store.value
        much_later = LEFT + timedelta(days=40)
        # Before the gateway has reported, and from a gateway that does not label.
        for unknown in (None, {'revision': 1, 'enabled': False, 'start': None, 'end': None}):
            self.assertIsNone(await keeper.evidence(*window(much_later), unknown, much_later, 10))
        self.assertEqual((store.saves, store.value), (1, kept))

    async def test_a_store_that_cannot_be_read_or_written_never_fails_the_forecast(self):
        keeper = HomeDays(Store(fails=True))
        on = record(enabled=True, end=LEFT + timedelta(days=21), since=LEFT)
        now = LEFT + timedelta(days=2)
        with self.assertLogs('shs_core.home_days', 'WARNING'):
            found = await keeper.evidence(*window(now, [(LEFT, now)]), on, now, 10)
        self.assertEqual({row['total_load_kwh'] for row in found.totals}, {HOME_KWH})
        # What was written by something else is no memory at all.
        self.assertIsNone(await HomeDays(Store({'version': 1, 'starts': ['x'], 'total': [1], 'devices': {}}))
                          .evidence(*window(LEFT), record(), LEFT, 10))


class EstimatorTests(unittest.TestCase):
    def test_days_at_home_keep_their_weight_however_long_the_home_was_empty(self):
        """Without the home clock a kept day would count for almost nothing after a long vacation."""
        back = LEFT + timedelta(days=28)
        spans = [(LEFT, back)]
        # Two days at home from before, one busy day since.
        rows = [{'start': iso(LEFT - timedelta(days=2) + QUARTER * index), 'total_load_kwh': HOME_KWH}
                for index in range(192)]
        rows += [{'start': iso(back + QUARTER * index), 'total_load_kwh': 3 * HOME_KWH} for index in range(96)]
        now = back + timedelta(days=1)
        aged = build_base_load_model(rows, 'UTC', minimum_samples=1, now=now,
                                     elapsed_days=lambda when, reference: days_at_home(spans, when, reference))
        clock = build_base_load_model(rows, 'UTC', minimum_samples=1, now=now)
        # A Wednesday, which none of the three days is: the shape every day shares.
        quarter = lambda model: model['by_weekday'][2][40]['median_w']
        # Three days at home a few days apart: the middle of them is an ordinary day.
        self.assertEqual(quarter(aged), 1000)
        # By the clock the two older days weigh a quarter of the new one, and it alone decides.
        self.assertEqual(quarter(clock), 3000)

    def test_hot_water_is_sized_from_days_at_home(self):
        end = LEFT + timedelta(days=21)
        home = [{'start': iso(LEFT - timedelta(days=3, hours=8) + QUARTER * index),
                 'device_energy_kwh': {'boiler': 0.1}} for index in range(3 * 96)]
        empty = [{'start': iso(end - timedelta(days=10, hours=8) + QUARTER * index),
                  'device_energy_kwh': {'boiler': 0.0}} for index in range(10 * 96)]
        reference = end - timedelta(hours=8)
        profile = build_device_load_model(home, 'boiler', 'UTC', allow_partial=True)['by_weekday']
        spans = [(LEFT, end)]
        sized = boiler_daily_energy_forecast(home, 'boiler', 'UTC', reference, profile,
                                             lambda when, at: days_at_home(spans, when, at))
        self.assertEqual({round(value, 3) for value in sized.values()}, {9.6})
        # As it was: ten empty days say no hot water is needed on the day the household returns.
        as_it_was = boiler_daily_energy_forecast(empty, 'boiler', 'UTC', reference, profile)
        self.assertEqual(set(as_it_was.values()), {0.0})


class SnapshotTests(unittest.IsolatedAsyncioTestCase):
    """The real snapshot, from synthetic quarters, across one three-week vacation."""

    END = LEFT + timedelta(days=21)

    def setUp(self):
        from household_fixture import Rig
        self.rig = Rig(now=LEFT - timedelta(hours=1))
        h = self.h = self.rig.household
        h._refresh_counter_bounds = AsyncMock()
        h._boiler_running_power_w = AsyncMock(return_value={})
        h._supplier_price_catalog = lambda: {'configuration': {'price_area': 'synthetic'},
                                             'issued_at': self.rig.now.isoformat()}
        h.tariff_catalog = {'synthetic': True}
        self.mappings = {'heater': {'control_type': 'setpoint', 'power': 'sensor.power',
                                    'actuator_entity_ids': ['climate.room']}}

    async def snapshot(self, now, vacation):
        self.rig.now, self.h.vacation = now, vacation
        self.h._planning_actual_quarters = AsyncMock(return_value=window(now, [(LEFT, self.END)]))
        horizon = utc_slots(now, OPTIMISATION_HORIZON_HOURS)
        prices = {start: {'import': 1.0, 'export': 0.5} for start in horizon}
        grid = [{'start': iso(start), 'import_price_sek_per_kwh': 0.2, 'export_price_sek_per_kwh': 0.1}
                for start in horizon]
        inventory = [{'key': 'heater', 'statistic_id': 'sensor.energy', 'name': 'Synthetic heater',
                      'category': 'heating', 'control_type': 'setpoint', 'planning_role': 'controllable',
                      'suggested_load_type': 'duty_cycle', 'load_type': 'duty_cycle', 'mapping_status': 'ready',
                      'active_power_w': None, 'profile_sample_count': 0, 'inference': {'method': 'synthetic'}}]
        options = {'planning_mode': 'live', 'grid_import_limit_w': 11000, 'grid_export_limit_w': 11000,
                   'device_control_mappings': self.mappings}
        with patch('shs_core.household.supplier_price_forecast', return_value=prices), \
                patch('shs_core.household.grid_price_forecast', return_value=grid):
            return await self.h._build_optimisation_snapshot(options, CATEGORIES, [], {}, inventory)

    @staticmethod
    def base(snapshot):
        return [slot['base_load_forecast_w'] for slot in snapshot['slots']]

    @staticmethod
    def heater(snapshot):
        return next(model for model in snapshot['device_models'] if model['key'] == 'heater')['forecast_w_by_slot']

    @staticmethod
    def note(snapshot):
        return [w for w in snapshot.get('planning_warnings', []) if w['code'] == 'home_days_forecast']

    async def test_a_three_week_vacation_from_leaving_to_ten_days_after_coming_home(self):
        on = record(enabled=True, end=self.END, since=LEFT)
        # The heater's own share is taken out of the household's: 1000 W less 400 W, 200 W less 40 W.
        at_home, empty = 600.0, 160.0

        before = await self.snapshot(LEFT - timedelta(hours=1), record())
        self.assertEqual(set(self.base(before)), {at_home})
        self.assertEqual(before['vacation'], {'revision': 1, 'enabled': False, 'start': None, 'end': None, 'changed': False})
        self.assertEqual(self.note(before), [])

        # Just left: the house as it has been is still the house at home, and nothing is said.
        leaving = await self.snapshot(LEFT + timedelta(minutes=30), on)
        self.assertEqual(set(self.base(leaving)), {at_home})
        self.assertEqual(leaving['vacation']['away'], [[iso(LEFT), iso(LEFT + timedelta(minutes=30))]])
        # Switched on since this backend's last plan: the planner moves the air conditioners at once.
        self.assertTrue(leaving['vacation']['changed'])
        self.h.vacation_submitted = f"on|None|{iso(self.END)}"
        self.assertFalse((await self.snapshot(LEFT + timedelta(minutes=45), on))['vacation']['changed'])
        self.assertEqual(self.note(leaving), [])

        # Two days before the end. Home Assistant has only empty days left.
        late = self.END - timedelta(days=2)
        ending = await self.snapshot(late, on)
        inside = [start < self.END for start in utc_slots(late, OPTIMISATION_HORIZON_HOURS)]
        self.assertEqual(sum(inside), 192)
        self.assertEqual({w for w, away in zip(self.base(ending), inside) if away}, {empty})
        self.assertEqual({w for w, away in zip(self.base(ending), inside) if not away}, {at_home})
        self.assertEqual({w for w, away in zip(self.heater(ending), inside) if away}, {40.0})
        self.assertEqual({w for w, away in zip(self.heater(ending), inside) if not away}, {400.0})
        note = self.note(ending)[0]
        self.assertEqual(note['scope'], 'home')
        self.assertEqual(note['consequence'], '10 days measured during the vacation are left out of them; '
                         '10 days at home from before it are remembered until new days at home replace them.')
        # What the plan does for a vacation is said, never raised.
        self.assertEqual(warning_attention([note]), [])

        # The evening the household is back: a day at home, from the first plan.
        off = record(away=[(LEFT, self.END)])
        home = await self.snapshot(self.END + timedelta(hours=2), off)
        self.assertEqual(set(self.base(home)), {at_home})
        self.assertEqual(set(self.heater(home)), {400.0})
        self.assertEqual(home['vacation']['away'], [[iso(LEFT), iso(self.END)]])
        self.assertEqual(len(self.note(home)), 1)
        learned = next(model for model in home['device_models'] if model['key'] == 'heater')['inference']
        self.assertEqual({round(value, 2) for value in learned['daily_energy_kwh_by_weekday'].values()}, {9.6})

        # Ten days on Home Assistant has ten days at home again and nothing is remembered or said.
        settled = await self.snapshot(self.END + timedelta(days=10, hours=1), off)
        self.assertEqual(set(self.base(settled)), {at_home})
        self.assertEqual(self.note(settled), [])
        self.assertEqual(len(settled['vacation']['away']), 1)
        # Long after, the stretch is too old to say anything to the website.
        much_later = await self.snapshot(self.END + timedelta(days=41), off)
        self.assertEqual(much_later['vacation']['away'], [])

    async def test_a_label_that_cannot_be_worked_out_never_fails_the_plan(self):
        self.h._home_days.evidence = AsyncMock(side_effect=RuntimeError('synthetic defect'))
        with self.assertLogs('shs_core.household', 'ERROR'):
            home = await self.snapshot(self.END + timedelta(hours=2), record(away=[(LEFT, self.END)]))
        # Planned from the last ten days as they were, as before the label existed.
        self.assertEqual(set(self.base(home)), {160.0})
        self.assertEqual(self.note(home), [])

    async def test_without_the_label_the_first_plan_at_home_expects_an_empty_house(self):
        """What the label is for: the same evening read from Home Assistant's ten days alone."""
        unlabelled = {'revision': 1, 'enabled': False, 'start': None, 'end': None}
        home = await self.snapshot(self.END + timedelta(hours=2), unlabelled)
        self.assertEqual(set(self.base(home)), {160.0})
        self.assertNotIn('away', home['vacation'])


class NoteTests(unittest.TestCase):
    def test_the_note_is_routine_and_a_real_fault_beside_it_is_still_raised(self):
        note = planning_warning('home_days_forecast', 'home', 'Days at home are forecast from days at home.', 'Said.')
        fault = planning_warning('baseline_unavailable', 'comparison', 'Comparison failed', 'Savings unavailable')
        self.assertEqual([item['key'] for item in warning_attention([note, fault])],
                         ['planning-warning:comparison:baseline_unavailable'])


if __name__ == '__main__':
    unittest.main()
