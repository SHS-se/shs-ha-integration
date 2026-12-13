"""Synthetic current schedules and observations; no household replay data."""
from datetime import timedelta
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import Mock
import test_heating_overrides as fixtures
OWNER = fixtures.OWNER
from test_controller import State
from shs_core.device_port import device_intent
from shs_core.heating_overrides import active_heating
from shs_core.room_targets import current_room_temperature, requested_heat, room_target
from shs_core.grid_capacity import capped_intention


class RoomTargetTests(TestCase):
    def test_floor_preheat_override_and_modes(self):
        plan = {'room_members': {'room-a': ['heater', 'relay']}}
        for mode, target in [('off', 11), ('low-temp', 17), ('high-temp', 21)]:
            slot = {'room_targets': {'room-a': {'mode': mode, 'target_c': target}}, 'room_control_targets': {'room-a': target + 3}}
            self.assertEqual(room_target(plan, slot, 'room-a', 'relay').target_c, target + 3)
            self.assertEqual(room_target(plan, slot, 'room-a', 'relay').floor_c, target)
            self.assertTrue(requested_heat(target - .1, target))
            self.assertFalse(requested_heat(target + .3, target))
            self.assertTrue(requested_heat(target + 2, target + 3, floor=target, economic=True))
            self.assertFalse(requested_heat(target + 3.3, target + 3, floor=target, economic=True, previous=True))
            self.assertFalse(requested_heat(target + 2, target, economic=False))
            self.assertFalse(requested_heat(target - 1, target, curtailed=True))
        with self.assertRaises(ValueError):
            room_target(plan, {}, 'room-a', 'heater')

    def test_malformed_room_metadata_is_local_and_never_uses_an_equipment_target(self):
        for plan, slot in [({'room_members':[]}, {}), ({'room_members':{'a':None}}, {}),
                           ({'room_members':{'a':['heater']}}, {'room_targets':[]}),
                           ({'room_members':{'a':['heater']}}, {'room_targets':{'a':{'mode':'low-temp','target_c':None}}})]:
            with self.assertRaises(ValueError):
                room_target(plan, slot, 'a', 'heater')

    def test_missing_or_malformed_control_goal_isolated_from_other_rooms(self):
        plan = {'room_members': {'a':['heater'], 'b':['other']}}
        floors = {'a':{'mode':'low-temp','target_c':18}, 'b':{'mode':'high-temp','target_c':21}}
        for goals in [None, [], {}, {'a':float('nan')}, {'a':17}, {'a':True}]:
            slot = {'room_targets':floors, 'room_control_targets':goals}
            with self.assertRaises(ValueError):
                room_target(plan,slot,'a','heater')
            slot['room_control_targets'] = {**(goals if isinstance(goals,dict) else {}), 'b':22.1}
            self.assertEqual(room_target(plan,slot,'b','other').target_c,22.1)

    def test_group_uses_configured_scale_and_current_values(self):
        states = {'sensor.primary':State(18, unit_of_measurement='°C'), 'sensor.secondary':State(17, unit_of_measurement='°C')}
        group = {'reference':'sensor.primary', 'sources': {'sensor.primary': {'step_c':.1, 'state':'measuring'},
            'sensor.secondary': {'step_c':1, 'offset_c':-1, 'spread_c':.1, 'state':'ready'}}}
        self.assertEqual(current_room_temperature('sensor.primary', states.get, '°C', group), 18)
        with self.assertRaises(ValueError):
            current_room_temperature('sensor.secondary', states.get, '°C', group)
        states['sensor.primary'].state = 'unavailable'
        states['sensor.secondary'].state = '17.5'
        self.assertEqual(current_room_temperature('sensor.primary', states.get, '°C', group), 18.5)
        states['sensor.secondary'].state = 'unavailable'
        with self.assertRaises(ValueError):
            current_room_temperature('sensor.primary', states.get, '°C', group)

    def test_a_source_found_not_following_the_room_is_set_aside_but_never_as_the_last(self):
        from datetime import datetime, timezone
        at = datetime(2026, 3, 1, tzinfo=timezone.utc)
        states = {'sensor.primary':State(18, unit_of_measurement='°C'), 'sensor.secondary':State(15, unit_of_measurement='°C')}
        for state in states.values():
            state.last_changed = at
        group = {'reference':'sensor.primary', 'at':at.isoformat(), 'sources': {'sensor.primary': {'step_c':.1, 'state':'measuring'},
            'sensor.secondary': {'step_c':.1, 'offset_c':-1, 'spread_c':.1, 'state':'lagging'}}}
        # Two degrees apart they would disagree; the one that stopped following is left out instead.
        self.assertEqual(current_room_temperature('sensor.primary', states.get, '°C', group), 18)
        # With no other source it is used as before.
        states['sensor.primary'].state = 'unavailable'
        self.assertEqual(current_room_temperature('sensor.primary', states.get, '°C', group), 16)
        # Once it reports again it counts as any other source.
        states['sensor.primary'].state = '18'
        states['sensor.secondary'].state, states['sensor.secondary'].last_changed = '17', at.replace(hour=1)
        self.assertEqual(current_room_temperature('sensor.primary', states.get, '°C', group), 18)
        states['sensor.secondary'].state = '15'
        with self.assertRaises(ValueError):
            current_room_temperature('sensor.primary', states.get, '°C', group)


class RoomFloorExecutionTests(IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.HeatingOverridesTests.asyncSetUp
    intent = fixtures.HeatingOverridesTests.intent

    def configure(self, kind='setpoint'):
        self.options['rooms'] = {'room-a': {'temperature_entity_id':'sensor.room'}}
        mapping = self.options['device_control_mappings']['heater']
        mapping.update(room_area_id='room-a', temperature_entity_id='sensor.room', control_type=kind)
        self.states['sensor.room'] = State(17, unit_of_measurement='°C')
        if kind == 'switch_schedule':
            mapping['actuator_entity_ids'] = ['switch.heater']
            self.states['switch.heater'].state = 'off'
            async def write(domain, service, data, blocking):
                self.calls.append(service)
                self.states[data['entity_id']].state = service.removeprefix('turn_')
            self.hass.services.async_call = write
        self.models[0].update(control_type=kind, load_type='fixed_full_load')
        self.plan['room_members'] = {'room-a':['heater']}
        self.states['climate.heater'].attributes.update(current_temperature=23, hvac_action='idle')
        self.slot = {'start': self.clock.isoformat(), 'room_targets': {'room-a': {'mode':'low-temp','target_c':18}}, 'room_control_targets': {'room-a':21.4},
            'device_commands': {'heater': {'type':'heating_schedule','heating':False} if kind == 'setpoint'
                else {'type':'switch_schedule','on_seconds':0}}}

    async def apply(self, cap=False):
        request = device_intent(OWNER, 'apply', self.plan, self.slot, configuration_revision=1, policy_revision=1)
        if cap: request = capped_intention(request, 0)
        return await self.physical.perform({**request,'headroom_reserved':True})

    async def test_off_thermostat_starts_for_room_floor_using_native_ambient_and_admission(self):
        self.configure()
        native = self.states['climate.heater']; native.state = 'off'
        self.physical.external_ready = Mock(return_value=False)
        self.assertIsNotNone((await self.apply())['error'])
        self.assertEqual(self.calls, [])
        self.physical.external_ready.return_value = True
        result = await self.apply()
        self.assertIsNone(result['error'], result)
        self.assertEqual(native.state, 'heat')
        self.assertGreater(native.attributes['temperature'], 24)
        self.assertIn('sensor.room', result['reads'])
        self.states['sensor.room'].state = '18.5'
        self.assertIsNone((await self.apply())['error'])
        self.assertLess(native.attributes['temperature'], 22)
        self.slot['device_commands']['heater']['heating'] = True
        self.assertIsNone((await self.apply())['error'])
        self.assertGreater(native.attributes['temperature'], 24)

    async def test_relay_sustains_floor_and_capacity_curtails_after_resolution(self):
        self.configure('switch_schedule')
        for temperature, expected in [(17.9,'on'),(18.1,'on'),(18.3,'off'),(17.5,'on')]:
            self.states['sensor.room'].state = str(temperature)
            result = await self.apply()
            self.assertIsNone(result['error'], result)
            self.assertEqual(self.states['switch.heater'].state, expected)
        self.assertIsNone((await self.apply(cap=True))['error'])
        self.assertEqual(self.states['switch.heater'].state, 'off')
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual(self.states['switch.heater'].state, 'on')
        calls = list(self.calls)
        self.states['sensor.room'].state = 'unavailable'
        result = await self.apply()
        self.assertEqual(result['error']['kind'], 'observation')
        self.assertEqual(self.calls, calls)
        self.states['sensor.room'].state = '19'
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual(self.states['switch.heater'].state, 'off')

    async def test_economic_preheat_stops_at_its_finite_goal_and_restarts_below_it(self):
        self.configure('switch_schedule')
        self.slot['device_commands']['heater']['on_seconds'] = 900
        for temperature, expected in [(20.9,'on'),(21.5,'on'),(21.7,'off'),(21.3,'on')]:
            self.states['sensor.room'].state = str(temperature)
            self.assertIsNone((await self.apply())['error'])
            self.assertEqual(self.states['switch.heater'].state, expected)
        calls = list(self.calls)
        self.assertTrue(self.physical.room_heat_request(OWNER, self.options, self.plan, self.slot))
        self.assertEqual(self.calls, calls, 'reading room demand cannot write equipment')

    async def test_missing_policy_holds_sent_setting_until_a_current_policy_returns(self):
        self.configure('switch_schedule')
        self.assertIsNone((await self.apply())['error'])
        calls = list(self.calls)
        saved = self.slot.pop('room_targets')
        result = await self.apply()
        self.assertEqual(result['error']['kind'], 'plan')
        self.assertEqual(self.calls, calls)
        self.assertEqual(self.states['switch.heater'].state, 'on')
        self.slot['room_targets'] = saved
        self.states['sensor.room'].state = '20'
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual(self.states['switch.heater'].state, 'off')

    async def test_override_replaces_preheat_then_expiry_uses_current_schedule(self):
        self.configure('switch_schedule')
        self.slot['device_commands']['heater']['on_seconds'] = 900
        await self.book.change({'owner':'room:room-a','field':'target','value':16}, self.options,
            ({OWNER:['switch.heater','sensor.room']},None,None), set())
        manual = active_heating(self.book.value, self.options, OWNER, self.clock)
        result = await self.physical.perform(self.intent('heat', manual))
        self.assertIsNone(result['error'], result)
        self.assertEqual(self.states['switch.heater'].state, 'off')
        self.clock += timedelta(minutes=61)
        self.assertIsNone(active_heating(self.book.value, self.options, OWNER, self.clock))
        self.slot['room_targets']['room-a'] = {'mode':'high-temp','target_c':21}
        self.slot['room_control_targets']['room-a'] = 21
        self.slot['device_commands']['heater']['on_seconds'] = 0
        self.states['sensor.room'].state = '20'
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual(self.states['switch.heater'].state, 'on')

    async def test_simultaneous_overrides_reduce_preheat_while_increases_wait_for_capacity(self):
        from copy import deepcopy
        self.configure()
        self.states['sensor.room'].state = '22'
        self.states['climate.heater'].attributes['temperature'] = 26
        self.slot['device_commands']['heater']['heating'] = True
        second = 'device:second'
        self.options['rooms']['room-b'] = {'temperature_entity_id':'sensor.other'}
        self.options['device_control_mappings']['second'] = {
            **deepcopy(self.options['device_control_mappings']['heater']),
            'room_area_id':'room-b', 'temperature_entity_id':'sensor.other',
            'actuator_entity_ids':['climate.second']}
        self.options['device_modes']['second'] = 'controlling'
        self.models.append({'key':'second','category':'heating','control_type':'setpoint','load_type':'fixed_full_load'})
        self.states['sensor.other'] = State(16, unit_of_measurement='°C')
        self.states['climate.second'] = State('heat', temperature=17, current_temperature=19,
            min_temp=5, max_temp=35, target_temp_step=.5, hvac_modes=['off','heat'])
        self.physical.external_ready = Mock(return_value=False)
        self.capacity.lowers_heating_target.side_effect = lambda entity, value: (
            self.states[entity].state == 'heat' and value <= self.states[entity].attributes['temperature'])
        for room, bindings in [('room-a',{OWNER:['climate.heater']}),('room-b',{second:['climate.second']})]:
            await self.book.change({'owner':'room:'+room,'field':'target','value':18}, self.options,
                (bindings,None,None), set())
        lower = active_heating(self.book.value, self.options, OWNER, self.clock)
        result = await self.physical.perform(self.intent('heat', lower))
        self.assertIsNone(result['error'], result)
        self.assertFalse(result['result']['decision']['heating'])
        self.assertLess(self.states['climate.heater'].attributes['temperature'], 22)
        self.physical.external_ready.assert_not_called()
        self.capacity.make_heating_room.assert_not_awaited()

        higher = active_heating(self.book.value, self.options, second, self.clock)
        request = device_intent(second,'heat',self.plan,self.slot,configuration_revision=1,
            policy_revision=1,heating=higher)
        result = await self.physical.perform(request)
        self.assertEqual(result['error']['kind'], 'heating')
        self.assertEqual(self.states['climate.second'].attributes['temperature'], 17)
        self.capacity.make_heating_room.assert_awaited_once()

    async def test_relay_override_stops_preheat_without_import_capacity(self):
        self.configure('switch_schedule')
        self.states['switch.heater'].state = 'on'
        self.states['sensor.room'].state = '22'
        self.slot['device_commands']['heater']['on_seconds'] = 900
        self.physical.external_ready = Mock(return_value=False)
        await self.book.change({'owner':'room:room-a','field':'target','value':18}, self.options,
            ({OWNER:['switch.heater','sensor.room']},None,None), set())
        manual = active_heating(self.book.value, self.options, OWNER, self.clock)
        result = await self.physical.perform(self.intent('heat',manual))
        self.assertIsNone(result['error'],result)
        self.assertEqual(self.states['switch.heater'].state,'off')
        self.physical.external_ready.assert_not_called()
        self.capacity.make_heating_room.assert_not_awaited()
