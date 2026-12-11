"""A change made outside SHS starts a timed override of that one device.

User requirement, 11 December 2026 (docs/control-continuity.md): whoever makes
the change (a person, the unit's remote, another automation or Node-RED), the
device is held exactly as set for its override time. A further change starts
the time again. When it ends, or End override is pressed, the plan resumes from
the device as it was left. It is not a release.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock
import asyncio
import unittest

import test_heating_overrides as heating_fixtures
from test_controller import State
import test_control_continuity as continuity
from test_control_continuity import Continuity, later
from shs_core.gateway_service import GatewayService
from shs_core.heating_overrides import DEFAULT_MINUTES


class SwitchedDeviceTests(Continuity):
    """A heater on a permit/inhibit switch; SHS holds it Off."""
    start = continuity.GenericDeviceTests.start
    status = continuity.GenericDeviceTests.status

    def setUp(self):
        super().setUp()
        self.states['switch.heater'] = State('on')
        self.options['device_control_mappings']['heater'] = {
            'control_type': 'permit_inhibit', 'actuator_entity_ids': ['switch.heater'], 'max_inhibit_slots': 2}
        self.options['device_modes']['heater'] = 'controlling'
        self.coordinator.optimisation_plan.update(schema_version=7, device_models=[
            {'key': 'heater', 'control_type': 'permit_inhibit'}])
        self.coordinator.async_cached_device_configuration = AsyncMock(return_value=[
            {'key': 'heater', 'control_type': 'permit_inhibit'}])
        self.slot['device_commands'] = {'heater': {'type': 'permit_inhibit', 'permitted': False}}

    async def test_an_outside_change_is_held_as_set_until_the_override_time_ends(self):
        await self.start()
        later(self, 2)
        self.states['switch.heater'] = State('on')
        await self.controller.async_tick()
        status = self.status()
        self.assertEqual(status['state'], 'manual', status)
        self.assertEqual(status['manual_override']['changed'], {'switch.heater': 'on'})
        self.assertEqual(self.calls, [], 'held as set, not switched back')
        record = self.controller.ownership.records['device:heater']
        self.assertEqual(record['originals'], {'switch.heater': 'on'}, 'not a release')
        started = datetime.fromisoformat(status['manual_override']['started_at'])
        ends = datetime.fromisoformat(status['manual_override']['expires_at'])
        self.assertEqual(ends - started, timedelta(minutes=DEFAULT_MINUTES))

        later(self, 61)
        await self.controller.async_tick()
        self.assertEqual(self.calls, [], 'still within the override time')
        later(self, 63)
        await self.controller.async_tick()
        self.assertEqual(self.calls, [('switch.heater', 'off')], 'the plan resumes')
        self.assertEqual(self.status()['state'], 'commanded', self.status())
        self.assertNotIn('manual_override', self.controller.ownership.records['device:heater'])

    async def test_a_further_change_starts_the_time_again(self):
        await self.start()
        later(self, 2)
        self.states['switch.heater'] = State('on')
        await self.controller.async_tick()
        first = self.status()['manual_override']['expires_at']
        later(self, 30)
        self.states['switch.heater'] = State('off')
        await self.controller.async_tick()
        self.assertGreater(self.status()['manual_override']['expires_at'], first)
        self.assertEqual(self.status()['manual_override']['changed'], {'switch.heater': 'off'})
        later(self, 31)
        self.states['switch.heater'] = State('on')
        await self.controller.async_tick()
        later(self, 89)
        await self.controller.async_tick()
        self.assertEqual(self.calls, [], 'the last change set the time')
        self.assertEqual(self.states['switch.heater'].state, 'on')

    async def test_a_mismatch_moments_after_shss_own_write_is_still_switched_back(self):
        await self.start()
        self.states['switch.heater'] = State('on')
        await self.controller.async_tick()
        self.assertEqual(self.calls, [('switch.heater', 'off')])
        self.assertNotEqual(self.status()['state'], 'manual')

    async def test_an_unavailable_switch_never_starts_an_override(self):
        await self.start()
        later(self, 2)
        self.states['switch.heater'] = State('unavailable')
        await self.controller.async_tick()
        self.assertNotIn('manual_override', self.controller.ownership.records['device:heater'])

    async def test_the_override_survives_a_restart(self):
        await self.start()
        later(self, 2)
        self.states['switch.heater'] = State('on')
        await self.controller.async_tick()
        await self.controller.async_stop()
        controller = self.restarted()
        await controller.async_start()
        self.assertEqual(self.calls, [], 'a restart does not end the override')
        self.assertEqual(self.status(controller)['state'], 'manual')
        later(self, 63)
        await controller.async_tick()
        self.assertEqual(self.calls, [('switch.heater', 'off')])

    async def test_verification_relinquishes_an_overridden_device_as_it_is(self):
        await self.start()
        later(self, 2)
        self.states['switch.heater'] = State('on')
        await self.controller.async_tick()
        self.options['device_modes']['heater'] = 'control_verification'
        await self.controller.async_tick()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.states['switch.heater'].state, 'on')


class PoolOverrideTests(Continuity):
    def setUp(self):
        super().setUp()
        self.options['device_modes']['$pool'] = 'controlling'

    async def test_the_pool_relay_switched_by_hand_is_held(self):
        await self.controller.async_start()
        self.assertEqual(self.states['switch.pool'].state, 'on')
        self.calls.clear()
        later(self, 2)
        self.states['switch.pool'] = State('off')
        await self.controller.async_tick()
        status = self.controller.status['pool']
        self.assertEqual(status['state'], 'manual', status)
        self.assertEqual(status['requested_switch_state'], 'off', 'reports the relay as it is')
        self.assertEqual(self.calls, [])
        later(self, 63)
        await self.controller.async_tick()
        self.assertIn(('switch.pool', 'on'), self.calls)


class ThermostatOverrideTests(IsolatedAsyncioTestCase):
    """A floor thermostat on a room setpoint, executed through the HA gateway."""
    asyncSetUp = heating_fixtures.HeatingOverridesTests.asyncSetUp
    intent = heating_fixtures.HeatingOverridesTests.intent
    edit = heating_fixtures.HeatingOverridesTests.edit

    async def apply(self):
        return await self.physical.perform(self.intent('apply'))

    async def test_a_setpoint_changed_by_hand_uses_the_rooms_override_time(self):
        await self.edit('minutes', 45)
        self.assertIsNone((await self.apply())['error'])
        native = self.states['climate.heater']
        self.assertEqual(native.attributes['temperature'], 19)
        later(self, 2)
        native.attributes['temperature'] = 23
        held = await self.apply()
        self.assertEqual(held['result']['state'], 'manual', held)
        override = held['result']['manual_override']
        self.assertEqual(datetime.fromisoformat(override['expires_at']) - datetime.fromisoformat(override['started_at']),
                         timedelta(minutes=45))
        self.assertEqual(native.attributes['temperature'], 23)
        later(self, 48)
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual(native.attributes['temperature'], 19, 'the plan resumes from where it was left')

    async def test_switching_the_thermostat_off_by_hand_is_held_off(self):
        self.assertIsNone((await self.apply())['error'])
        self.calls.clear()
        native = self.states['climate.heater']
        later(self, 2)
        native.state = 'off'
        held = await self.apply()
        self.assertEqual(held['result']['state'], 'manual', held)
        self.assertEqual(held['result']['manual_override']['changed'], {'climate.heater': 'off'})
        self.assertEqual(native.state, 'off')
        self.assertEqual(self.calls, [])
        # When the time runs out the plan takes it from Off; no new override follows.
        native.attributes.update(current_temperature=17, hvac_action='off')
        later(self, 63)
        resumed = await self.apply()
        self.assertIsNone(resumed['error'], resumed)
        self.assertNotEqual(resumed['result']['state'], 'manual')
        later(self, 65)
        again = await self.apply()
        self.assertNotEqual(again['result']['state'], 'manual', again)
        self.assertNotIn('manual_override', self.physical.ownership.records['device:heater'])
        self.assertEqual((native.state, native.attributes['temperature']), ('heat', 19), 'the plan heats again')


class EndOverrideTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.record = {'options': {}, 'originals': {'switch.heater': 'on'},
                       'manual_override': {'started_at': '2026-12-11T14:25:00+00:00',
                                           'expires_at': (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat(),
                                           'readings': {'switch.heater': 'on'}, 'changed': {'switch.heater': 'on'}}}
        self.ownership = SimpleNamespace(records={'device:heater': self.record}, save=AsyncMock())
        self.physical = SimpleNamespace(ownership=self.ownership, lock=asyncio.Lock())
        self.projection = SimpleNamespace(async_update_listeners=Mock())
        source = SimpleNamespace(options=lambda: {}, projection=self.projection,
                                 heating_waiting=SimpleNamespace(clear=Mock()))
        self.service = GatewayService(SimpleNamespace(listeners=set()), {}, source)
        self.service.active = True
        self.service.physical = self.physical

    async def test_end_override_expires_it_and_wakes_the_app(self):
        self.assertIsNotNone(self.service.device_override('device:heater'))
        await self.service.end_device_override('device:heater')
        self.ownership.save.assert_awaited_once()
        self.assertLessEqual(datetime.fromisoformat(self.record['manual_override']['expires_at']),
                             datetime.now(timezone.utc), 'the next evaluation ends it with its own authority')
        self.assertIsNone(self.service.device_override('device:heater'), 'the controls hide at once')
        self.assertEqual(self.service.updates['heating'], 1)

    async def test_ending_a_device_without_an_override_is_refused(self):
        self.record.pop('manual_override')
        with self.assertRaises(ValueError):
            await self.service.end_device_override('device:heater')
        self.assertEqual(self.service.updates['heating'], 0)

    async def test_setting_the_time_moves_the_end_and_zero_ends_it(self):
        await self.service.set_device_override_minutes('device:heater', 90)
        ends = datetime.fromisoformat(self.record['manual_override']['expires_at'])
        self.assertAlmostEqual((ends - datetime.now(timezone.utc)).total_seconds(), 90 * 60, delta=5)
        self.assertEqual(self.service.updates['heating'], 1)
        await self.service.set_device_override_minutes('device:heater', 0)
        self.assertIsNone(self.service.device_override('device:heater'))
        self.assertEqual(self.service.updates['heating'], 2)
        with self.assertRaises(ValueError):
            await self.service.set_device_override_minutes('device:heater', 30)

    def test_an_expired_override_is_not_shown(self):
        self.record['manual_override']['expires_at'] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.assertIsNone(self.service.device_override('device:heater'))


class OverrideEntityTests(IsolatedAsyncioTestCase):
    """The controls sit on the device's own page and show only while it is overridden."""

    def setUp(self):
        from test_execution_mode_select import load_adapter, load_equipment
        equipment = load_equipment()
        self.ends = (datetime.now(timezone.utc) + timedelta(minutes=40)).isoformat()
        self.overrides = {}
        self.service = SimpleNamespace(device_override=lambda owner: self.overrides.get(owner),
                                       set_device_override_minutes=AsyncMock(),
                                       device_override_duration=lambda owner: 60,
                                       set_device_override_duration=AsyncMock())
        devices = [
            {'key': 'aircon', 'name': 'Living room aircon', 'planned': True, 'category': 'heating',
             'room_area_id': 'living_room', 'room_name': 'Living Room',
             'permission': {'controller_id': 'device:aircon'}},
            {'key': '$pool', 'name': 'Pool heater', 'planned': True, 'permission': {'controller_id': 'pool'}},
            {'key': '$battery', 'name': 'House battery', 'planned': True, 'permission': {'controller_id': 'battery'}},
            {'key': 'old', 'name': 'Unplanned', 'planned': False, 'permission': {'controller_id': 'device:old'}},
        ]
        self.entry = SimpleNamespace(entry_id='home', data={'device_token_id': 'token'}, runtime_data=SimpleNamespace(
            service=self.service, online=True, catalogue={'devices': devices}))
        self.module = load_adapter('override_entities.py', {
            'callback': lambda fn: fn, 'HomeAssistantError': RuntimeError,
            'AdmissionPending': RuntimeError, 'GatewayConflict': RuntimeError,
            'equipment_device_info': equipment.equipment_device_info, 'DOMAIN': 'shs_energy',
            'NumberEntity': object, 'SensorEntity': object, 'ceil': __import__('math').ceil,
            'SensorDeviceClass': SimpleNamespace(TIMESTAMP='timestamp'),
            'NumberDeviceClass': SimpleNamespace(DURATION='duration'), 'NumberMode': SimpleNamespace(BOX='box'),
            'EntityCategory': SimpleNamespace(CONFIG='config'),
            'datetime': datetime, 'timedelta': timedelta})

    def test_only_executed_devices_other_than_the_battery_get_controls(self):
        self.assertEqual(set(self.module.overridable_devices(self.entry)), {'device:aircon', 'pool'})

    def test_a_heater_names_itself_on_its_rooms_page(self):
        row = self.module.overridable_devices(self.entry)['device:aircon']
        ends = self.module.DeviceOverrideEnds(self.entry, 'device:aircon', row)
        time = self.module.DeviceOverrideTime(self.entry, 'device:aircon', row)
        self.assertEqual((ends._attr_translation_key, time._attr_translation_key),
                         ('heater_override_ends', 'heater_override_time'))
        self.assertEqual(ends._attr_translation_placeholders, {'device': 'Living room aircon'})
        self.assertEqual(ends._attr_device_info['name'], 'Living Room')
        pool = self.module.DeviceOverrideTime(self.entry, 'pool', self.module.overridable_devices(self.entry)['pool'])
        self.assertEqual(pool._attr_translation_key, 'override_time')

    async def test_the_controls_show_only_while_overridden(self):
        row = self.module.overridable_devices(self.entry)['device:aircon']
        ends = self.module.DeviceOverrideEnds(self.entry, 'device:aircon', row)
        time = self.module.DeviceOverrideTime(self.entry, 'device:aircon', row)
        self.assertFalse(ends.available or time.available)
        self.assertIsNone(ends.native_value)
        self.assertIsNone(time.native_value)
        self.overrides['device:aircon'] = {'expires_at': self.ends, 'started_at': self.ends,
                                           'changed': {'climate.living_room_aircon': 'heat'}}
        self.assertTrue(ends.available and time.available)
        self.assertEqual(ends.native_value, datetime.fromisoformat(self.ends))
        self.assertEqual(time.native_value, 40)
        await time.async_set_native_value(0)
        self.service.set_device_override_minutes.assert_awaited_once_with('device:aircon', 0)
        self.entry.runtime_data.online = False
        self.assertFalse(ends.available)

    async def test_the_override_duration_is_always_available_and_defaults_to_an_hour(self):
        row = self.module.overridable_devices(self.entry)['device:aircon']
        duration = self.module.DeviceOverrideDuration(self.entry, 'device:aircon', row)
        self.assertEqual(duration._attr_translation_key, 'heater_override_duration')
        self.assertEqual(duration._attr_entity_category, 'config')
        self.assertTrue(duration.available, 'a setting, not an override')
        self.assertEqual(duration.native_value, 60)
        await duration.async_set_native_value(90)
        self.service.set_device_override_duration.assert_awaited_once_with('device:aircon', 90)


class OverrideDurationTests(IsolatedAsyncioTestCase):
    """One Override duration per device, 60 minutes unless set; it survives restarts."""

    async def asyncSetUp(self):
        from shs_core.heating_overrides import HeatingOverrides
        self.HeatingOverrides = HeatingOverrides
        self.store = heating_fixtures.Store()
        self.clock = datetime.now(timezone.utc)
        self.changed = Mock()
        self.book = HeatingOverrides(self.store, self.changed, now=lambda: self.clock)
        self.addCleanup(self.book.close)

    async def test_the_default_is_an_hour_and_a_set_duration_is_kept_across_a_restart(self):
        self.assertEqual(self.book.duration(['device:aircon']), DEFAULT_MINUTES)
        await self.book.set_duration(['device:aircon'], 90)
        self.changed.assert_called()
        restarted = self.HeatingOverrides(self.store, Mock(), now=lambda: self.clock)
        self.addCleanup(restarted.close)
        await restarted.load()
        self.assertEqual(restarted.duration(['device:aircon']), 90)
        await restarted.set_duration(['device:aircon'], DEFAULT_MINUTES)
        self.assertNotIn('device:aircon', restarted.value.get('durations', {}))

    async def test_a_room_override_lasts_its_heaters_longest_duration(self):
        await self.book.set_duration(['device:floor'], 30)
        await self.book.set_duration(['device:towel'], 120)
        self.assertEqual(self.book.duration(['device:floor', 'device:towel']), 120)
        self.assertEqual(self.book.duration(['device:floor']), 30)

    async def test_a_duration_outside_a_week_or_not_whole_is_refused(self):
        for value in (0, 10081, 1.5, float('nan')):
            with self.assertRaises(ValueError):
                await self.book.set_duration(['device:aircon'], value)


if __name__ == '__main__':
    unittest.main()
