"""Vacation mode: the durable record and its Home Assistant controls (docs/vacation-mode.md)."""
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

sys.path.append(str(Path(__file__).parents[1] / 'custom_components' / 'shs_energy'))
from shs_core.vacation import AWAY_KEPT, VacationMode, began, empty, moment, planned_for, planning_key, snapshot_value, vacation_active
from test_execution_mode_select import load_adapter

NOW = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)


class Store:
    def __init__(self, value=None):
        self.value, self.saves = value, 0

    async def async_load(self):
        return self.value

    async def async_save(self, value):
        self.value, self.saves = dict(value), self.saves + 1


def iso(hours):
    return (NOW + timedelta(hours=hours)).isoformat()


class RecordTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now, self.changes, self.store = NOW, 0, Store()
        self.record = VacationMode(self.store, self.changed, now=lambda: self.now)
        await self.record.load()
        self.addCleanup(self.record.close)

    def changed(self):
        self.changes += 1

    async def test_a_home_that_never_set_one_has_no_vacation(self):
        self.assertEqual(self.record.value, empty())
        self.assertFalse(self.record.active)
        self.assertEqual(planning_key(self.record.value), 'off')
        self.assertEqual(self.store.saves, 0)

    async def test_the_switch_alone_is_a_vacation_from_now_until_switched_off(self):
        await self.record.change('enabled', True)
        self.assertTrue(self.record.active)
        self.assertEqual(self.record.value['revision'], 1)
        self.assertEqual(self.changes, 1)
        await self.record.change('enabled', False)
        self.assertFalse(self.record.active)
        self.assertEqual(planning_key(self.record.value), 'off')

    async def test_a_vacation_set_ahead_is_scheduled_and_not_yet_active(self):
        await self.record.change('start', iso(24))
        await self.record.change('end', iso(24 * 15))
        await self.record.change('enabled', True)
        self.assertFalse(self.record.active)
        self.assertEqual(planning_key(self.record.value), f'on|{iso(24)}|{iso(24 * 15)}')
        self.now = NOW + timedelta(hours=25)
        self.assertTrue(self.record.active)
        self.now = NOW + timedelta(hours=24 * 15)
        self.assertFalse(self.record.active)

    async def test_moments_are_stored_in_utc_whatever_zone_they_were_given_in(self):
        await self.record.change('end', '2026-12-28T18:00:00+01:00')
        self.assertEqual(self.record.value['end'], '2026-12-28T17:00:00+00:00')

    async def test_it_switches_itself_off_once_the_end_has_passed_and_keeps_the_moments(self):
        await self.record.change('end', iso(2))
        await self.record.change('enabled', True)
        self.now = NOW + timedelta(hours=3)
        changes = self.changes
        await self.record.elapse(notify=True)
        self.assertFalse(self.record.value['enabled'])
        self.assertEqual(self.record.value['end'], iso(2))
        self.assertEqual(self.changes, changes + 1)

    async def test_a_vacation_that_ended_while_home_assistant_was_stopped_is_off_on_load(self):
        store = Store({'revision': 4, 'enabled': True, 'start': iso(-48), 'end': iso(-1)})
        record = VacationMode(store, self.changed, now=lambda: NOW)
        await record.load()
        self.addCleanup(record.close)
        self.assertFalse(record.value['enabled'])
        self.assertEqual(record.value['revision'], 5)
        self.assertEqual(store.value, record.value)

    def test_a_plan_already_plans_for_a_vacation_that_ran_to_its_end(self):
        key = f"on|{iso(-24)}|{iso(0)}"
        self.assertTrue(planned_for(key, 'off', NOW))
        self.assertTrue(planned_for(key, key, NOW))
        self.assertFalse(planned_for(key, 'off', NOW - timedelta(minutes=1)), "switched off early")
        self.assertFalse(planned_for('off', key, NOW), "switched on")
        self.assertFalse(planned_for(f"on|{iso(-24)}|None", 'off', NOW), "no end: it never runs out")
        self.assertFalse(planned_for(key, f"on|{iso(-24)}|{iso(5)}", NOW), "moved")

    async def test_it_remembers_when_the_home_was_empty(self):
        """Forecasts for a day at home are learned from days at home (home_days.py)."""
        # Start set for yesterday, switched on now: empty from now.
        await self.record.change('start', iso(-24))
        await self.record.change('end', iso(72))
        await self.record.change('enabled', True)
        self.assertEqual((self.record.value['since'], self.record.value['away']), (iso(0), []))
        self.assertEqual(began(self.record.value), NOW)
        # Home early: it ended when it was switched off.
        self.now = NOW + timedelta(hours=30)
        await self.record.change('enabled', False)
        self.assertEqual((self.record.value['since'], self.record.value['away']), (None, [[iso(0), iso(30)]]))
        # The next one runs to its end.
        await self.record.change('start', iso(48))
        await self.record.change('end', iso(96))
        await self.record.change('enabled', True)
        self.now = NOW + timedelta(hours=97)
        await self.record.elapse()
        self.assertEqual(self.record.value['away'], [[iso(0), iso(30)], [iso(48), iso(96)]])
        self.assertIsNone(self.record.value['since'])

    async def test_a_vacation_that_never_began_emptied_nothing(self):
        await self.record.change('start', iso(24))
        await self.record.change('end', iso(72))
        await self.record.change('enabled', True)
        await self.record.change('enabled', False)
        self.assertEqual(self.record.value['away'], [])
        # Moved into the future while in force: empty until the moment it was moved.
        await self.record.change('start', iso(-1))
        await self.record.change('enabled', True)
        self.now = NOW + timedelta(hours=5)
        await self.record.change('start', iso(24))
        self.assertEqual(self.record.value['away'], [[iso(0), iso(5)]])
        self.assertFalse(self.record.active)

    async def test_only_the_last_dozen_stretches_are_kept(self):
        for index in range(AWAY_KEPT + 3):
            self.now = NOW + timedelta(days=index)
            await self.record.change('enabled', True)
            self.now += timedelta(hours=1)
            await self.record.change('enabled', False)
        self.assertEqual(len(self.record.value['away']), AWAY_KEPT)
        self.assertEqual(self.record.value['away'][-1][1], (NOW + timedelta(days=AWAY_KEPT + 2, hours=1)).isoformat())

    async def test_a_record_saved_before_it_remembered_is_kept_and_begins_remembering(self):
        store = Store({'revision': 4, 'enabled': True, 'start': iso(-48), 'end': iso(24)})
        record = VacationMode(store, self.changed, now=lambda: self.now)
        await record.load()
        self.addCleanup(record.close)
        self.assertTrue(record.active)
        self.assertEqual((record.value['since'], record.value['away'], store.saves), (None, [], 0))
        self.now = NOW + timedelta(hours=25)
        await record.elapse()
        # Nothing says when it was switched on, so it is taken at its word: from its start.
        self.assertEqual(record.value['away'], [[iso(-48), iso(24)]])

    async def test_a_vacation_that_cannot_be_meant_is_refused_and_nothing_is_saved(self):
        await self.record.change('start', iso(48))
        await self.record.change('end', iso(24))  # Allowed while off: the moments of an earlier one.
        saves = self.store.saves
        with self.assertRaisesRegex(ValueError, 'end after it starts'):
            await self.record.change('enabled', True)
        await self.record.change('end', iso(-1))
        with self.assertRaisesRegex(ValueError, 'end in the future'):
            await self.record.change('enabled', True)
        with self.assertRaisesRegex(ValueError, 'date and time'):
            await self.record.change('start', '2026-12-20T09:00:00')  # No zone.
        with self.assertRaisesRegex(ValueError, 'on or off'):
            await self.record.change('enabled', 1)
        with self.assertRaisesRegex(ValueError, 'Invalid vacation control'):
            await self.record.change('revision', 9)
        self.assertFalse(self.record.value['enabled'])
        self.assertEqual(self.store.saves, saves + 1)

    async def test_setting_the_same_value_again_changes_nothing(self):
        await self.record.change('enabled', True)
        saved = (self.store.saves, self.changes, self.record.value['revision'])
        await self.record.change('enabled', True)
        self.assertEqual((self.store.saves, self.changes, self.record.value['revision']), saved)

    async def test_it_survives_a_restart(self):
        await self.record.change('end', iso(72))
        await self.record.change('enabled', True)
        reopened = VacationMode(self.store, self.changed, now=lambda: self.now)
        await reopened.load()
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.value, self.record.value)
        self.assertTrue(reopened.active)

    async def test_an_unreadable_stored_record_is_no_vacation(self):
        record = VacationMode(Store({'enabled': True}), self.changed, now=lambda: NOW)
        await record.load()
        self.addCleanup(record.close)
        self.assertEqual(record.value, empty())
        self.assertFalse(vacation_active(None, NOW))
        self.assertIsNone(moment('not a moment'))

    async def test_a_snapshot_carries_the_record_and_nothing_from_an_older_gateway(self):
        await self.record.change('end', iso(72))
        await self.record.change('enabled', True)
        self.assertEqual(snapshot_value({**self.record.value, 'extra': 1}),
            {'revision': 2, 'enabled': True, 'start': None, 'end': iso(72)})
        self.assertIsNone(snapshot_value(None))

    async def test_it_wakes_at_the_start_and_at_the_end(self):
        clock = SimpleNamespace(now=NOW)
        record = VacationMode(Store(), self.changed, now=lambda: clock.now)
        await record.load()
        await record.change('start', (NOW + timedelta(seconds=.02)).isoformat())
        await record.change('end', (NOW + timedelta(seconds=.04)).isoformat())
        await record.change('enabled', True)
        changes = self.changes
        clock.now = NOW + timedelta(seconds=.03)
        await asyncio.sleep(.03)
        self.assertEqual(self.changes, changes + 1)
        self.assertTrue(record.value['enabled'] and record.active)
        clock.now = NOW + timedelta(seconds=.05)
        await asyncio.sleep(.03)
        self.assertFalse(record.value['enabled'])
        self.assertEqual(self.changes, changes + 2)
        record.close()


class Entity:
    hass = object()
    writes = 0

    def async_write_ha_state(self):
        self.writes += 1


class HomeAssistantError(Exception):
    pass


class ControlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.record = VacationMode(Store(), lambda: None, now=lambda: NOW)
        await self.record.load()
        self.addCleanup(self.record.close)

        async def change_vacation(field, value):
            return await self.record.change(field, value)

        self.listeners, self.unloads, self.added = [], [], []
        self.entry = SimpleNamespace(entry_id='entry', async_on_unload=self.unloads.append, runtime_data=SimpleNamespace(
            service=SimpleNamespace(vacation=self.record, change_vacation=change_vacation),
            async_add_listener=lambda listener: self.listeners.append(listener) or (lambda: None)))
        from shs_core.gateway_journal import GatewayConflict
        self.base = load_adapter('vacation_entities.py', dict(
            timedelta=timedelta, callback=lambda function: function, HomeAssistantError=HomeAssistantError,
            async_track_time_interval=lambda hass, action, interval: (lambda: None),
            home_device_info=lambda entry: {'identifiers': {('shs_energy', 'home')}},
            GatewayConflict=GatewayConflict, moment=moment))

    def platform(self, filename, **bases):
        return load_adapter(filename, dict(VacationEntity=self.base.VacationEntity,
            setup_vacation_entities=self.base.setup_vacation_entities, **bases))

    async def test_the_switch_the_two_moments_and_the_sensor_are_one_record(self):
        switch = self.platform('switch.py', SwitchEntity=Entity)
        moments = self.platform('datetime.py', DateTimeEntity=Entity)
        sensor = self.platform('binary_sensor.py', BinarySensorEntity=Entity)
        for module in (switch, moments, sensor):
            await module.async_setup_entry(None, self.entry, self.added.extend)
        toggle, start, end, active = self.added
        self.assertEqual([entity._attr_unique_id for entity in self.added],
            ['entry_vacation_enabled', 'entry_vacation_start', 'entry_vacation_end', 'entry_vacation_active'])
        self.assertEqual([entity._attr_translation_key for entity in self.added],
            ['vacation_enabled', 'vacation_start', 'vacation_end', 'vacation_active'])
        self.assertTrue(all(entity.available for entity in self.added))
        self.assertEqual((toggle.is_on, start.native_value, end.native_value, active.is_on), (False, None, None, False))

        await start.async_set_value(NOW + timedelta(hours=1))
        await end.async_set_value(NOW + timedelta(days=14))
        await toggle.async_turn_on()
        self.assertTrue(toggle.is_on)
        self.assertFalse(active.is_on)  # Scheduled, not yet started.
        self.assertEqual(start.native_value, NOW + timedelta(hours=1))
        self.assertEqual(toggle.extra_state_attributes,
            {'start': NOW + timedelta(hours=1), 'end': NOW + timedelta(days=14), 'active': False})
        await start.async_set_value(NOW - timedelta(hours=1))
        self.assertTrue(active.is_on)
        await toggle.async_turn_off()
        self.assertFalse(active.is_on)

        for listener in self.listeners:
            listener()
        self.assertTrue(all(entity.writes == 1 for entity in self.added))

    async def test_a_refused_change_is_shown_to_the_person_who_made_it(self):
        switch = self.platform('switch.py', SwitchEntity=Entity)
        moments = self.platform('datetime.py', DateTimeEntity=Entity)
        await switch.async_setup_entry(None, self.entry, self.added.extend)
        await moments.async_setup_entry(None, self.entry, self.added.extend)
        toggle, _start, end = self.added
        await end.async_set_value(NOW - timedelta(hours=1))
        with self.assertRaisesRegex(HomeAssistantError, 'end in the future'):
            await toggle.async_turn_on()
        self.assertFalse(toggle.is_on)

    async def test_the_controls_are_unavailable_before_the_gateway_has_opened(self):
        switch = self.platform('switch.py', SwitchEntity=Entity)
        self.entry.runtime_data.service = None
        await switch.async_setup_entry(None, self.entry, self.added.extend)
        self.assertFalse(self.added[0].available)
        self.assertIsNone(self.added[0].is_on)
        self.assertIsNone(self.added[0].extra_state_attributes)


if __name__ == '__main__':
    unittest.main()
