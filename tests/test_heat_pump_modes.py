"""A room heat pump is switched between Heat and Off; its own setting is never written.

Synthetic thermostats, schedules and readings; no household replay data.
User requirement, 5 December 2026.
"""
from datetime import timedelta
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock

import test_heating_overrides as fixtures
from test_control_continuity import later
from test_controller import State
from shs_core.device_operations import heat_pump_by_mode
from shs_core.device_port import device_intent
from shs_core.grid_capacity import capped_intention
from shs_core.heating_overrides import active_heating

OWNER = fixtures.OWNER
OWN_SETTING = 25


class HeatPumpModeTests(IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.HeatingOverridesTests.asyncSetUp
    intent = fixtures.HeatingOverridesTests.intent

    def configure(self, *, mode='heat', heating=False, room_c=20, floor_c=18, load_type='inverter'):
        self.options['rooms'] = {'room-a': {'temperature_entity_id': 'sensor.room'}}
        self.options['device_control_mappings']['heater'].update(room_area_id='room-a')
        self.states['sensor.room'] = State(room_c, unit_of_measurement='°C')
        self.models[0].update(load_type=load_type)
        self.plan['room_members'] = {'room-a': ['heater']}
        native = self.states['climate.heater']
        native.state = mode
        native.attributes.update(temperature=OWN_SETTING, current_temperature=23, target_temp_step=1,
                                 hvac_action='heating' if mode == 'heat' else 'off')
        self.slot = {'start': self.clock.isoformat(),
                     'room_targets': {'room-a': {'mode': 'low-temp', 'target_c': floor_c}},
                     'room_control_targets': {'room-a': max(floor_c, 23)},
                     'device_commands': {'heater': {'type': 'heating_schedule', 'heating': heating}}}
        return native

    async def apply(self, cap=False):
        request = device_intent(OWNER, 'apply', self.plan, self.slot, configuration_revision=1, policy_revision=1)
        if cap:
            request = capped_intention(request, 0)
        return await self.physical.perform({**request, 'headroom_reserved': True})

    def heat(self, on):
        self.slot['device_commands']['heater']['heating'] = on

    def test_only_a_room_inverter_on_one_thermostat_is_switched_by_mode(self):
        mapping = {'control_type': 'setpoint', 'actuator_entity_ids': ['climate.heater']}
        model = {'category': 'heating', 'control_type': 'setpoint', 'load_type': 'inverter'}
        self.assertTrue(heat_pump_by_mode(model, mapping))
        for load_type in ('duty_cycle', 'fixed_full_load', None):
            self.assertFalse(heat_pump_by_mode({**model, 'load_type': load_type}, mapping))
        self.assertFalse(heat_pump_by_mode({**model, 'category': 'pool_heating'}, mapping))
        self.assertFalse(heat_pump_by_mode(model, {**mapping, 'actuator_entity_ids': ['number.heater']}))
        self.assertFalse(heat_pump_by_mode(model, {'control_type': 'switch_schedule',
                                                   'actuator_entity_ids': ['switch.heater']}))

    async def test_no_heat_is_off_and_heat_is_the_units_own_setting(self):
        native = self.configure(mode='heat', heating=False)
        result = await self.apply()
        self.assertIsNone(result['error'], result)
        self.assertEqual(result['result']['decision'], {'kind': 'setpoint', 'heating': False, 'mode': 'off'})
        self.assertEqual((native.state, native.attributes['temperature']), ('off', OWN_SETTING))
        self.assertEqual(self.calls, ['set_hvac_mode'])

        # Already Off: nothing is sent again.
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual(self.calls, ['set_hvac_mode'])

        self.heat(True)
        result = await self.apply()
        self.assertIsNone(result['error'], result)
        self.assertEqual(result['result']['decision'], {'kind': 'setpoint', 'heating': True, 'mode': 'heat'})
        self.assertNotIn('reverted_external_change', result['result'])
        self.assertEqual((native.state, native.attributes['temperature']), ('heat', OWN_SETTING))

        # Whatever the unit's own thermometer reads, its setting is left alone.
        for reading in (18, 24, 25, 30):
            native.attributes['current_temperature'] = reading
            self.assertIsNone((await self.apply())['error'])
        self.assertEqual(self.calls, ['set_hvac_mode', 'set_hvac_mode'])
        self.assertNotIn('set_temperature', self.calls)
        self.assertNotIn('climate.heater', self.physical.ownership.records[OWNER].get('last_commands', {}))

    async def test_planned_heat_runs_above_the_room_goal_until_the_schedule_ends(self):
        native = self.configure(mode='heat', heating=True, room_c=23.1)
        native.attributes['hvac_action'] = 'idle'
        for temperature in (23.1, 23.3, 24.5, 27):
            with self.subTest(temperature=temperature):
                self.states['sensor.room'].state = str(temperature)
                self.assertTrue(self.physical.room_heat_request(OWNER, self.options, self.plan, self.slot),
                                'capacity recovery must request the same uninterrupted run')
                self.assertIsNone((await self.apply())['error'])
                self.assertEqual(native.state, 'heat', 'the unit owns modulation inside its planned run')
        self.assertFalse(self.calls)
        self.heat(False)
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual(native.state, 'off')
        self.assertEqual(native.attributes['temperature'], OWN_SETTING)
        self.assertEqual(self.calls, ['set_hvac_mode'])

    async def test_planned_heat_holds_when_the_room_observation_or_policy_is_missing(self):
        native = self.configure(mode='heat', heating=True, room_c=27)
        self.states['sensor.room'].state = 'unavailable'
        self.assertIsNotNone((await self.apply())['error'])
        self.assertEqual(native.state, 'heat')
        self.assertFalse(self.calls)
        self.states['sensor.room'].state = '27'
        self.slot['room_control_targets'] = {}
        self.assertIsNotNone((await self.apply())['error'])
        self.assertEqual(native.state, 'heat')
        self.assertFalse(self.calls)

    async def test_heat_starts_only_after_the_house_admits_its_demand(self):
        native = self.configure(mode='off', heating=True, room_c=27)
        self.physical.external_ready = Mock(return_value=False)
        self.assertIsNotNone((await self.apply())['error'])
        self.assertEqual((self.calls, native.state), ([], 'off'))
        self.physical.external_ready.return_value = True
        started = await self.apply()
        self.assertIsNone(started['error'], started)
        self.assertNotIn('reverted_external_change', started['result'])
        self.assertEqual((self.calls, native.state), (['set_hvac_mode'], 'heat'))
        record = self.physical.ownership.records[OWNER]
        self.assertEqual((record['original_hvac_modes'], record['originals']),
                         ({'climate.heater': 'off'}, {'climate.heater': OWN_SETTING}))

    async def test_the_users_own_setting_is_followed_and_never_switched_back(self):
        native = self.configure(mode='heat', heating=True)
        self.assertIsNone((await self.apply())['error'])
        native.attributes['temperature'] = 22  # Changed on the unit or its remote.
        for on in (True, False, True):
            self.heat(on)
            result = await self.apply()
            self.assertIsNone(result['error'], result)
            self.assertNotIn('reverted_external_change', result['result'])
            self.assertEqual(native.attributes['temperature'], 22)
        self.assertNotIn('set_temperature', self.calls)

    async def test_the_room_floor_switches_the_unit_by_the_room_thermometer(self):
        native = self.configure(mode='off', heating=False, room_c=17.5, floor_c=18)
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual(native.state, 'heat')
        # In Heat it carries on through the deadband, whatever its compressor reports.
        native.attributes['hvac_action'] = 'idle'
        self.states['sensor.room'].state = '18.1'
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual(native.state, 'heat')
        self.states['sensor.room'].state = '18.3'
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual(native.state, 'off')
        self.assertEqual(native.attributes['temperature'], OWN_SETTING)
        self.assertNotIn('set_temperature', self.calls)

    async def test_import_relief_pauses_by_off_and_resumes_heat(self):
        native = self.configure(mode='heat', heating=True)
        self.assertIsNone((await self.apply())['error'])
        self.capacity.scheduled_heat_shed.return_value = True
        limited = await self.apply()
        self.assertTrue(limited['result']['heating_curtailed'])
        self.assertEqual((native.state, native.attributes['temperature']), ('off', OWN_SETTING))
        self.assertEqual(self.physical.ownership.records[OWNER]['heating_suspended'], 'climate.heater')
        self.assertNotIn('heating_pause', self.physical.ownership.records[OWNER])
        # Still limited: it stays Off without another command.
        calls = list(self.calls)
        self.assertTrue((await self.apply())['result']['heating_curtailed'])
        self.assertEqual(self.calls, calls)

        self.capacity.scheduled_heat_shed.return_value = False
        resumed = await self.apply()
        self.assertIsNone(resumed['error'], resumed)
        self.assertNotIn('reverted_external_change', resumed['result'])
        self.assertEqual(native.state, 'heat')
        self.assertNotIn('heating_suspended', self.physical.ownership.records[OWNER])
        self.assertNotIn('set_temperature', self.calls)

    async def test_a_pause_that_ends_with_no_heat_wanted_leaves_the_unit_off(self):
        native = self.configure(mode='heat', heating=True)
        self.capacity.scheduled_heat_shed.return_value = True
        self.assertTrue((await self.apply())['result']['heating_curtailed'])
        self.capacity.scheduled_heat_shed.return_value = False
        self.heat(False)
        calls = list(self.calls)
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual((native.state, self.calls), ('off', calls))
        record = self.physical.ownership.records[OWNER]
        self.assertNotIn('heating_suspended', record)
        self.assertEqual(record['mode_commands'], {'climate.heater': 'off'})

    async def test_making_room_for_an_override_switches_a_running_unit_off(self):
        native = self.configure(mode='heat', heating=True)
        self.capacity.heating_cap = lambda owner: {'thermostat': True}
        self.assertIsNone((await self.apply(cap=True))['error'])
        self.assertEqual((native.state, native.attributes['temperature']), ('off', OWN_SETTING))
        self.assertEqual(self.calls, ['set_hvac_mode'])
        # While the room is still being made, the pause is kept and nothing more is sent.
        self.assertIsNone((await self.apply(cap=True))['error'])
        self.assertEqual(self.physical.ownership.records[OWNER]['heating_suspended'], 'climate.heater')
        self.assertEqual(self.calls, ['set_hvac_mode'])
        self.capacity.heating_cap = lambda owner: None
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual((native.state, native.attributes['temperature']), ('heat', OWN_SETTING))
        self.assertNotIn('heating_suspended', self.physical.ownership.records[OWNER])

    async def test_a_mode_changed_outside_shs_starts_the_device_override(self):
        # 11 December 2026: switching the aircon by hand during the schedule
        # was switched back 1.5 seconds later. It is now held as set.
        native = self.configure(mode='heat', heating=False)
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual(native.state, 'off')
        later(self, 2)  # Past the moments in which SHS's own write may still be landing.
        native.state = 'heat'  # Switched on with its remote.
        held = await self.apply()
        self.assertIsNone(held['error'], held)
        self.assertEqual(held['result']['state'], 'manual')
        self.assertEqual(held['result']['manual_override']['changed'], {'climate.heater': 'heat'})
        self.assertEqual([row['name'] for row in held['deadlines']], ['manual_override'])
        self.assertEqual(native.state, 'heat', 'held as set')
        first = held['result']['manual_override']['expires_at']

        later(self, 10)
        native.state = 'cool'  # A further change starts the time again.
        held = await self.apply()
        self.assertEqual(held['result']['manual_override']['changed'], {'climate.heater': 'cool'})
        self.assertGreater(held['result']['manual_override']['expires_at'], first)
        self.assertEqual(native.state, 'cool')
        calls = list(self.calls)

        later(self, 69)
        self.assertEqual((await self.apply())['result']['state'], 'manual')
        self.assertEqual(self.calls, calls)
        # When the time runs out, a unit left in another mode is switched Off and the plan resumes.
        later(self, 71)
        resumed = await self.apply()
        self.assertIsNone(resumed['error'], resumed)
        self.assertEqual(native.state, 'off')
        self.assertNotIn('manual_override', self.physical.ownership.records[OWNER])
        self.heat(True)
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual((native.state, native.attributes['temperature']), ('heat', OWN_SETTING))
        self.assertNotIn('set_temperature', self.calls)

    async def test_switching_a_heating_unit_off_by_hand_is_held_off(self):
        native = self.configure(mode='off', heating=True)
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual(native.state, 'heat')
        later(self, 2)
        native.state = 'off'
        held = await self.apply()
        self.assertEqual(held['result']['state'], 'manual')
        self.assertEqual(native.state, 'off', 'not switched back on')
        record = self.physical.ownership.records[OWNER]
        self.assertEqual(record['original_hvac_modes'], {'climate.heater': 'off'}, 'not a release')

    async def test_another_mode_is_left_to_its_owner(self):
        native = self.configure(mode='heat', heating=False)
        for mode in ('cool', 'dry', 'fan_only', 'heat_cool'):
            native.state = mode
            for on in (False, True):
                self.heat(on)
                self.assertIsNotNone((await self.apply())['error'])
        self.assertEqual((self.calls, native.state), ([], 'heat_cool'))
        native.state = 'heat'
        native.attributes['hvac_modes'] = ['heat', 'cool']  # Cannot be switched Off.
        self.assertEqual((await self.apply())['error']['kind'], 'plan')
        self.assertEqual(self.calls, [])

    async def test_release_returns_the_captured_mode_and_writes_no_setting(self):
        native = self.configure(mode='heat', heating=False)
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual(native.state, 'off')
        native.attributes['temperature'] = 22  # The user's own change while SHS had the unit Off.
        await self.physical.load()
        result = await self.physical.perform(self.intent('release'))
        self.assertIsNone(result['error'], result)
        self.assertEqual([(c['service'], c['data'].get('hvac_mode')) for c in result['diagnostics']['commands']],
                         [('set_hvac_mode', 'heat')])
        self.assertEqual((native.state, native.attributes['temperature']), ('heat', 22))
        self.assertNotIn(OWNER, self.physical.ownership.records)

    async def test_release_of_a_unit_captured_off_leaves_it_off(self):
        native = self.configure(mode='off', heating=True)
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual(native.state, 'heat')
        result = await self.physical.perform(self.intent('release'))
        self.assertIsNone(result['error'], result)
        self.assertEqual((native.state, native.attributes['temperature']), ('off', OWN_SETTING))
        self.assertNotIn('set_temperature', self.calls)

    async def test_release_returns_a_setting_an_earlier_version_wrote(self):
        # Before this requirement the ambient-following target was written to heat pumps too.
        native = self.configure(mode='heat', heating=True, load_type='duty_cycle')
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual(native.attributes['temperature'], 25)
        native.attributes['current_temperature'] = 25
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual(native.attributes['temperature'], 27)
        self.models[0]['load_type'] = 'inverter'
        self.heat(False)
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual((native.state, native.attributes['temperature']), ('off', 27))
        result = await self.physical.perform(self.intent('release'))
        self.assertIsNone(result['error'], result)
        self.assertEqual((native.state, native.attributes['temperature']), ('heat', OWN_SETTING))

    async def test_a_room_override_switches_the_unit_and_leaves_its_setting(self):
        native = self.configure(mode='off', heating=False, room_c=20)
        await self.book.change({'owner': 'room:room-a', 'field': 'target', 'value': 22}, self.options,
                               ({OWNER: ['climate.heater']}, None, None), set())
        manual = active_heating(self.book.value, self.options, OWNER, self.clock)
        request = device_intent(OWNER, 'heat', self.plan, self.slot, configuration_revision=1,
                                policy_revision=1, heating=manual)
        result = await self.physical.perform(request)
        self.assertIsNone(result['error'], result)
        self.assertEqual((native.state, native.attributes['temperature']), ('heat', OWN_SETTING))
        self.states['sensor.room'].state = '22.5'
        self.assertIsNone((await self.physical.perform({**request, 'request_id': 'second'}))['error'])
        self.assertEqual((native.state, native.attributes['temperature']), ('off', OWN_SETTING))
        self.assertNotIn('set_temperature', self.calls)

    async def test_a_floor_thermostat_keeps_heat_and_its_ambient_following_setpoint(self):
        native = self.configure(mode='heat', heating=False, load_type='duty_cycle')
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual(native.state, 'heat')
        self.assertLess(native.attributes['temperature'], 23)
        self.assertEqual(self.calls, ['set_temperature'])


class HeatPumpVerificationTests(IsolatedAsyncioTestCase):
    def setUp(self):
        import test_verification
        test_verification.VerificationTests.setUp(self)

    async def test_verification_models_heat_and_handover_by_mode_without_writes(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        import test_device_commands
        from shs_core.controller import ScheduledController
        test_device_commands.DeviceExecutionTests.setUp(self)
        self.controller.verification = self.journal
        self.controller.confirm = ScheduledController.confirm.__get__(self.controller)
        self.options['device_modes']['heater'] = 'control_verification'
        self.options['rooms'] = {'room-a': {'temperature_entity_id': 'sensor.room'}}
        self.options['device_control_mappings']['heater'].update(control_type='setpoint',
            actuator_entity_ids=['climate.room'], room_area_id='room-a')
        models = [{'key': 'heater', 'category': 'heating', 'control_type': 'setpoint', 'load_type': 'inverter'}]
        self.coordinator.optimisation_plan['device_models'] = models
        self.coordinator.optimisation_plan['room_members'] = {'room-a': ['heater']}
        self.coordinator.async_cached_device_configuration = AsyncMock(return_value=models)
        self.hass.config = SimpleNamespace(units=SimpleNamespace(temperature_unit='°C'))
        self.states['sensor.room'] = State(27, unit_of_measurement='°C')
        self.states['climate.room'] = State('off', min_temp=5, max_temp=30, target_temp_step=1,
            hvac_modes=['off', 'heat'], temperature=OWN_SETTING, current_temperature=18, hvac_action='off')
        self.slot['device_commands']['heater'] = {'type': 'heating_schedule', 'heating': True}
        self.slot['room_targets'] = {'room-a': {'mode': 'low-temp', 'target_c': 18}}
        self.slot['room_control_targets'] = {'room-a': 23}
        await self.controller.async_start()
        attempt = self.journal.attempts[0]
        self.assertEqual(attempt['outcome'], 'verified', attempt)
        self.assertEqual([(c['phase'], c['service'], c['value']) for c in attempt['commands'] if c['would_call']],
                         [('plan', 'set_hvac_mode', 'heat'), ('handover', 'set_hvac_mode', 'off')])
        self.assertEqual((self.states['climate.room'].state, self.states['climate.room'].attributes['temperature']),
                         ('off', OWN_SETTING))
        self.assertFalse(self.calls)
        self.assertFalse(self.controller.ownership.records)
        self.assertIsNone(self.store.saved)
