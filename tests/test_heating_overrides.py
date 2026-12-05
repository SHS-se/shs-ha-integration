"""Manual targets use the native owner and retain normal handover semantics."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

import test_gateway_metadata as metadata
from shs_core.device_operations import ControlDeadlineError, HeatingDeferred

from test_controller import State, Store
import test_device_commands as device_fixtures
from test_device_gateway import MemoryOperations
from test_execution_mode_select import load_adapter, load_equipment
from command_fixture import controller_inputs
from shs_core.device_gateway import DeviceGateway
from shs_core.device_port import device_intent
from shs_core.gateway_service import GatewayService
from shs_core.heating_overrides import (HeatingOverrides, active_heating, heating_binding,
    heating_members, relay_heat, room_temperature)
from shs_core.grid_capacity import capacity_bound, dispatch_capacity, empty_capacity, finish_capacity, observe_capacity, prepare_capacity


OWNER = 'device:heater'


class HeatingEntityTimerTests(IsolatedAsyncioTestCase):
    async def test_timer_refresh_runs_on_home_assistants_event_loop(self):
        def callback(action):
            action.in_event_loop = True
            return action

        timers = []
        platform = SimpleNamespace(async_add_entities=AsyncMock())
        adapter = load_adapter('heating_entities.py', {
            'callback': callback, 'timedelta': timedelta,
            'async_get_current_platform': lambda: platform,
            'async_track_time_interval': lambda hass, action, interval: timers.append(action),
        })
        row = {'minutes': 60}
        entity = SimpleNamespace(row=row, async_write_ha_state=Mock())
        coordinator = SimpleNamespace(online=True, async_add_listener=Mock(),
            service=SimpleNamespace(heating_controls=lambda: {'zones': {OWNER: row}}))
        tasks = []
        def background(hass, work, name):
            task = asyncio.create_task(work, name=name)
            tasks.append(task)
            return task
        entry = SimpleNamespace(runtime_data=coordinator, async_on_unload=Mock(),
                                async_create_background_task=background)
        await adapter.setup_heating_entities(None, entry, lambda *args: [entity])
        self.assertTrue(getattr(timers[0], 'in_event_loop', False))
        row = {'minutes': 59}
        timers[0](datetime.now(timezone.utc))
        await tasks[0]
        self.assertEqual(entity.row, row)
        entity.async_write_ha_state.assert_called_once()


class HeatingOverridesTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        device_fixtures.DeviceExecutionTests.setUp(self)
        self.hass.config = SimpleNamespace(units=SimpleNamespace(temperature_unit='°C'))
        self.states['climate.heater'] = State('heat', temperature=20, min_temp=5, max_temp=35,
                                             target_temp_step=.5, hvac_modes=['off', 'heat'])
        self.options['device_control_mappings']['heater'].update(
            control_type='setpoint', actuator_entity_ids=['climate.heater'])
        self.models = [{'key':'heater', 'category':'heating', 'control_type':'setpoint'}]
        self.plan = {'device_models': self.models}
        self.clock = datetime.now(timezone.utc)
        self.book = HeatingOverrides(Store(), Mock(), now=lambda:self.clock)
        self.addCleanup(self.book.close)
        self.capacity = SimpleNamespace(
            make_heating_room=AsyncMock(return_value=False),
            capacity_intention=AsyncMock(side_effect=lambda intent:intent),
            capacity_condition=lambda *args:None,
            claim_import=Mock(return_value=True),
            clear_import_claim=Mock(),
            heating_cap=lambda owner:None,
            heating_cap_current=lambda cap:True,
            heating_effects=lambda:{},
            describe_import=lambda *args:{},
            admit_import=Mock(),
            lowers_heating_target=Mock(return_value=False),
            scheduled_heat_shed=Mock(return_value=False),
            priority_sources=lambda: (),
            priority_condition=lambda *args: None,
            priority_recheck=lambda owner: None,
        )
        self.physical = DeviceGateway(controller_inputs(self.hass), self.controller.options, self.store,
            self.controller.native_executor, authorize=lambda intent:None, before_external=lambda *args, **kwargs:True,
            operations=MemoryOperations(), capacity=self.capacity, heating=self.book)
        await self.physical.load()

        async def thermostat(domain, service, data, blocking):
            self.calls.append(service)
            state = self.states[data['entity_id']]
            if service == 'set_hvac_mode':
                state.state = data['hvac_mode']
            else:
                state.attributes['temperature'] = data['temperature']
        self.hass.services.async_call = thermostat

    async def edit(self, field, value):
        return await self.book.change(dict(owner=OWNER, field=field, value=value), self.options,
            (heating_binding(self.options, OWNER), 5, 35), {OWNER})

    def intent(self, operation, row=None):
        slot = dict(start=datetime.now(timezone.utc).isoformat(),
                    device_commands={'heater': {'type':'setpoint', 'target_c':19, 'minimum_c':18, 'maximum_c':22}})
        request = device_intent(OWNER, operation, self.plan, slot, configuration_revision=1,
                                policy_revision=1, heating=row)
        return {**request, 'headroom_reserved': True}

    async def test_scheduled_charging_keeps_the_rooms_accepted_target(self):
        native = self.states['climate.heater']
        native.attributes.update(temperature=18, current_temperature=19.6, hvac_action='idle', target_temp_step=1)
        slot = dict(start=datetime.now(timezone.utc).isoformat(), charge_setback=True,
                    device_commands={'heater': {'type':'setpoint', 'target_c':19, 'minimum_c':18, 'maximum_c':22}})
        request = device_intent(OWNER, 'apply', self.plan, slot, configuration_revision=1, policy_revision=1)
        self.physical.external_ready = Mock(return_value=True)
        result = await self.physical.perform(request)
        self.assertIsNone(result['error'])
        self.assertEqual(native.attributes['temperature'], 19)
        self.assertEqual(native.state, 'heat')
        self.physical.external_ready.assert_called_with(
            OWNER, entity='climate.heater', value=19.0, require_battery_release=False)

    async def test_scheduled_relay_regulates_and_defers_or_sheds_without_manual_relief(self):
        self.options['device_control_mappings']['heater'].update(
            control_type='switch_schedule', actuator_entity_ids=['switch.heater'],
            room_area_id='room', temperature_entity_id='sensor.room')
        self.options['house_consumption_power_entity'] = 'sensor.house'
        self.models[0]['control_type'] = 'switch_schedule'
        self.states['switch.heater'] = State('off')
        self.states['sensor.room'] = State('19.9', unit_of_measurement='°C')
        self.capacity.priority_sources = lambda: ('sensor.battery', 'sensor.house')
        self.capacity.scheduled_heat_shed = Mock(return_value=True)

        async def send(domain, service, data, blocking):
            self.calls.append(service)
            self.states['switch.heater'].state = service.removeprefix('turn_')
        self.hass.services.async_call = send

        def admit(device, entity, value, **kwargs):
            if self.capacity.scheduled_heat_shed.return_value:
                raise ControlDeadlineError('Waiting for house import capacity')
            return True
        self.physical.external_ready = admit
        slot = dict(start=datetime.now(timezone.utc).isoformat(),
                    device_commands={'heater': {'type':'room_relay', 'room_key':'room', 'target_c':20}})

        async def apply():
            intent = device_intent(OWNER, 'apply', self.plan, slot, configuration_revision=1, policy_revision=1)
            return await self.physical.perform({**intent, 'headroom_reserved': True})

        # Live priority gives this relay no share: it waits without a start.
        denied = await apply()
        self.assertTrue(denied['result']['heating_curtailed'])
        self.assertEqual(self.calls, [])
        self.assertTrue({'sensor.room', 'sensor.house', 'sensor.battery'} <= set(denied['reads']))
        self.capacity.scheduled_heat_shed.assert_called_with(OWNER)

        self.capacity.scheduled_heat_shed.return_value = False
        self.assertIsNone((await apply())['error'])
        self.assertEqual(self.calls, ['turn_on'])

        self.states['sensor.room'].state = '20.1'
        self.assertTrue((await apply())['result']['decision']['on'])
        self.capacity.scheduled_heat_shed.return_value = True
        self.assertTrue((await apply())['result']['heating_curtailed'])
        self.assertEqual(self.calls, ['turn_on', 'turn_off'])

        self.states['sensor.room'].state = '19.8'
        self.capacity.scheduled_heat_shed.return_value = False
        self.assertIsNone((await apply())['error'])
        self.assertEqual(self.calls, ['turn_on', 'turn_off', 'turn_on'])

        self.states['sensor.room'].state = 'unavailable'
        self.assertEqual((await apply())['error']['kind'], 'observation')
        self.assertEqual(self.states['switch.heater'].state, 'on')

        slot['device_commands']['heater']['room_key'] = 'different_room'
        self.assertEqual((await apply())['error']['kind'], 'plan')
        self.assertEqual(self.calls, ['turn_on', 'turn_off', 'turn_on'])
        self.capacity.make_heating_room.assert_not_awaited()

    def scheduled_thermostat(self, **attributes):
        native = self.states['climate.heater']
        native.attributes.update(target_temp_step=1, **attributes)
        slot = dict(start=datetime.now(timezone.utc).isoformat(), device_commands={'heater': {
            'type': 'setpoint', 'target_c': 22, 'room_target_c': 22, 'minimum_c': 5, 'maximum_c': 35}})

        async def apply():
            request = device_intent(OWNER, 'apply', self.plan, slot, configuration_revision=1, policy_revision=1)
            return await self.physical.perform({**request, 'headroom_reserved': True})
        return native, apply

    def scheduled_room(self, slot, target=12, area='synthetic-room'):
        self.options['device_control_mappings']['heater']['room_area_id'] = area
        self.options['rooms'] = {area: {'temperature_entity_id':'sensor.required_room'}}
        self.states['sensor.required_room'] = State(20, unit_of_measurement='°C')
        self.plan['room_members'] = {area:['heater']}
        slot['room_targets'] = {area:{'mode':'low-temp','target_c':target}}
        slot['room_control_targets'] = {area:max(target, 24)}

    async def test_interval_heat_targets_follow_live_ambient_and_not_a_planner_temperature(self):
        self.models[0]['load_type'] = 'duty_cycle'
        native = self.states['climate.heater']
        native.attributes.update(current_temperature=19.5, target_temp_step=.5)
        slot = dict(start=datetime.now(timezone.utc).isoformat(),
                    device_commands={'heater': {'type':'heating_schedule', 'heating':True}})
        self.scheduled_room(slot)
        async def apply():
            request = device_intent(OWNER, 'apply', self.plan, slot, configuration_revision=1, policy_revision=1)
            return await self.physical.perform({**request, 'headroom_reserved':True})
        self.assertIsNone((await apply())['error'])
        self.assertEqual(native.attributes['temperature'], 21)
        native.attributes['current_temperature'] = 22
        self.assertIsNone((await apply())['error'])
        self.assertEqual(native.attributes['temperature'], 23.5)
        slot['device_commands']['heater']['heating'] = False
        self.assertIsNone((await apply())['error'])
        self.assertEqual(native.attributes['temperature'], 20.5)
        self.assertEqual(native.state, 'heat')
        calls = list(self.calls)
        native.attributes['current_temperature'] = None
        self.assertEqual((await apply())['error']['kind'], 'observation')
        self.assertEqual(self.calls, calls)
        self.assertEqual(native.attributes['temperature'], 20.5)
        native.attributes['current_temperature'] = 'unknown'
        self.assertEqual((await apply())['error']['kind'], 'observation')
        self.assertEqual(self.calls, calls)
        native.attributes['current_temperature'] = 34
        slot['device_commands']['heater']['heating'] = True
        self.assertEqual((await apply())['error']['kind'], 'plan')
        self.assertEqual(self.calls, calls)

    async def test_full_quarter_relay_reports_live_import_curtailment_and_resumes(self):
        self.options['device_control_mappings']['heater'].update(control_type='switch_schedule',
            actuator_entity_ids=['switch.heater'])
        self.models[0].update(control_type='switch_schedule',load_type='fixed_full_load')
        slot = dict(start=datetime.now(timezone.utc).isoformat(),
                    device_commands={'heater':{'type':'switch_schedule','on_seconds':900}})
        async def write(domain, service, data, blocking):
            self.calls.append(service)
            self.states[data['entity_id']].state = service.removeprefix('turn_')
        self.hass.services.async_call = write
        self.scheduled_room(slot)
        async def apply():
            request = device_intent(OWNER, 'apply', self.plan, slot, configuration_revision=1, policy_revision=1)
            return await self.physical.perform({**request,'headroom_reserved':True})
        self.capacity.scheduled_heat_shed.return_value = True
        limited = await apply()
        self.assertIsNone(limited['error'])
        self.assertEqual(limited['result']['state'], 'limited')
        self.assertTrue(limited['result']['heating_curtailed'])
        self.assertEqual(self.states['switch.heater'].state, 'off')
        self.capacity.scheduled_heat_shed.return_value = False
        self.assertIsNone((await apply())['error'])
        self.assertEqual(self.states['switch.heater'].state, 'on')

    async def test_interval_heating_off_never_activates_an_off_thermostat(self):
        self.models[0]['load_type'] = 'fixed_full_load'
        native = self.states['climate.heater']; native.state = 'off'
        native.attributes.update(current_temperature=20, target_temp_step=1)
        slot = dict(start=datetime.now(timezone.utc).isoformat(),
                    device_commands={'heater': {'type':'heating_schedule', 'heating':False}})
        self.scheduled_room(slot)
        request = device_intent(OWNER, 'apply', self.plan, slot, configuration_revision=1, policy_revision=1)
        self.assertIsNone((await self.physical.perform({**request,'headroom_reserved':True}))['error'])
        self.assertFalse(self.calls)
        self.assertEqual(native.state, 'off')

    async def test_explicit_room_override_activates_off_only_after_capacity_admission(self):
        native, _ = self.scheduled_thermostat(temperature=25, current_temperature=18, hvac_action='off')
        native.state = 'off'
        await self.book.change({'owner': OWNER, 'field': 'target', 'value': 22}, self.options,
                               (['climate.heater'], 5, 35), set())
        manual = active_heating(self.book.value, self.options, OWNER, self.clock)
        self.physical.external_ready = Mock(return_value=False)
        blocked = await self.physical.perform(self.intent('heat', manual))
        self.assertIsNotNone(blocked['error'])
        self.assertEqual(self.calls, [])
        self.physical.external_ready.return_value = True
        result = await self.physical.perform(self.intent('heat', manual))
        self.assertIsNone(result['error'], result)
        self.assertEqual(self.calls, ['set_hvac_mode', 'set_temperature'])
        self.assertEqual((native.state, native.attributes['temperature']), ('heat', 22))
        self.physical.external_ready.assert_any_call(OWNER, entity='climate.heater', value='heat',
                                                     priority=True)
        record = self.physical.ownership.records[OWNER]
        self.assertEqual(record['original_hvac_modes'], {'climate.heater': 'off'})
        self.assertEqual(record['originals'], {'climate.heater': 25})
        await self.book.change({'owner': OWNER, 'field': 'resume', 'value': None}, self.options,
                               (['climate.heater'], 5, 35), set())
        self.models[0]['load_type'] = 'inverter'
        slot = dict(start=self.clock.isoformat(), device_commands={
            'heater': {'type': 'heating_schedule', 'heating': False}})
        self.scheduled_room(slot)
        request = device_intent(OWNER, 'apply', self.plan, slot, configuration_revision=1, policy_revision=1)
        self.assertIsNone((await self.physical.perform({**request, 'headroom_reserved': True}))['error'])
        # A heat pump's no heat is Off; its setting is not moved (5 December 2026).
        self.assertEqual((native.state, native.attributes['temperature']), ('off', 22))
        self.assertEqual(self.calls, ['set_hvac_mode', 'set_temperature', 'set_hvac_mode'])

    async def test_explicit_override_preserves_other_modes_and_non_room_equipment(self):
        native, _ = self.scheduled_thermostat(temperature=25, current_temperature=18)
        await self.book.change({'owner': OWNER, 'field': 'target', 'value': 22}, self.options,
                               (['climate.heater'], 5, 35), set())
        manual = active_heating(self.book.value, self.options, OWNER, self.clock)
        for mode, category in (('cool', 'heating'), ('fan_only', 'heating'), ('off', 'other')):
            with self.subTest(mode=mode, category=category):
                native.state = mode
                self.models[0]['category'] = category
                if category == 'other':
                    with self.assertRaisesRegex(ValueError, 'Invalid room heating intention'):
                        await self.physical.perform(self.intent('heat', manual))
                else:
                    result = await self.physical.perform(self.intent('heat', manual))
                    self.assertIsNotNone(result['error'])
                self.assertEqual(native.state, mode)
                self.assertEqual(native.attributes['temperature'], 25)
                self.assertEqual(self.calls, [])

    async def test_scheduled_heat_from_off_reserves_start_and_hands_back_both_native_settings(self):
        native, apply = self.scheduled_thermostat(temperature=29, current_temperature=18, hvac_action='off')
        native.state = 'off'
        self.capacity.scheduled_heat_shed.return_value = True
        self.assertTrue((await apply())['result']['heating_curtailed'])
        self.assertFalse(self.calls)
        self.capacity.scheduled_heat_shed.return_value = False
        self.physical.external_ready = Mock(return_value=False)
        denied = await apply()
        self.assertIsNotNone(denied['error'])
        self.assertFalse(self.calls)
        self.physical.external_ready.assert_called_with(OWNER, entity='climate.heater', value='heat',
                                                        require_battery_release=False)
        self.physical.external_ready.return_value = True
        first = await apply()
        self.assertIsNone(first['error'])
        self.assertNotIn('reverted_external_change', first['result'])
        self.assertEqual(self.calls, ['set_hvac_mode', 'set_temperature'])
        record = self.store.saved['records'][OWNER]
        self.assertEqual((record['original_hvac_modes'], record['originals']),
                         ({'climate.heater': 'off'}, {'climate.heater': 29}))

        native.state = 'off'  # An outside change while Controlling is corrected.
        corrected = await apply()
        self.assertIsNone(corrected['error'])
        self.assertEqual(corrected['result']['reverted_external_change'], {'climate.heater': 'off'})
        self.assertEqual(self.calls[-1], 'set_hvac_mode')
        self.assertEqual((native.state, native.attributes['temperature']), ('heat', 22))
        await self.physical.load()
        self.physical.external_ready.return_value = False  # No capacity to raise a live target at release.
        result = await self.physical.perform(self.intent('release'))
        self.assertIsNone(result['error'], result)
        self.assertEqual([(c['service'], c['data'].get('hvac_mode')) for c in result['diagnostics']['commands']],
                         [('set_hvac_mode', 'off'), ('set_temperature', 'off')])
        self.assertEqual((native.state, native.attributes['temperature']), ('off', 29))
        self.assertNotIn(OWNER, self.physical.ownership.records)

    async def test_handover_supersedes_pending_target_when_old_off_target_still_reads_equal(self):
        native, apply = self.scheduled_thermostat(temperature=29, current_temperature=18, hvac_action='idle')
        native.state = 'off'
        self.assertIsNone((await apply())['error'])
        # The equipment still reads its old value while the different scheduled
        # target remains outstanding in the capacity journal.
        native.attributes['temperature'] = 29
        self.physical.native_executor.capacity = SimpleNamespace(
            requires_command=lambda entity, value: value == 29, check_command=lambda cmd: None,
            mark_dispatch=lambda cmd: None)
        result = await self.physical.perform(self.intent('release'))
        self.assertIsNone(result['error'])
        self.assertEqual([(cmd['data'], cmd['called']) for cmd in result['diagnostics']['commands']], [
            ({'entity_id':'climate.heater', 'hvac_mode':'off'}, True),
            ({'entity_id':'climate.heater', 'temperature':29, 'hvac_mode':'off'}, True)])
        self.assertNotIn(OWNER, self.physical.ownership.records)

    async def test_accepts_room_setpoint_when_off_thermostat_omits_hvac_action(self):
        native, apply = self.scheduled_thermostat(temperature=25, current_temperature=18)
        native.state = 'off'
        self.assertNotIn('hvac_action', native.attributes)
        self.assertIsNone((await apply())['error'])
        self.assertEqual(self.calls, ['set_hvac_mode', 'set_temperature'])
        self.assertEqual((native.state, native.attributes['temperature']), ('heat', 22))

    async def test_activation_holds_until_native_capabilities_and_heat_readback_arrive(self):
        native, apply = self.scheduled_thermostat(temperature=25, current_temperature=18, hvac_action='off')
        native.state = 'off'
        native.attributes['hvac_modes'] = ['off', 'cool']
        self.assertEqual((await apply())['error']['kind'], 'observation')
        self.assertFalse(self.calls)
        native.attributes['hvac_modes'].append('heat')
        self.hass.services.async_call = AsyncMock()
        self.assertIsNotNone((await apply())['error'])
        self.hass.services.async_call.assert_awaited_once()
        self.assertEqual(self.hass.services.async_call.await_args.args[1], 'set_hvac_mode')
        self.assertEqual(self.store.saved['records'][OWNER]['originals'], {'climate.heater': 25})
        native.state = 'heat'
        self.assertIsNone((await apply())['error'])
        self.assertEqual(self.hass.services.async_call.await_args.args[1], 'set_temperature')

    async def test_other_hvac_modes_and_non_room_devices_are_never_activated(self):
        native, apply = self.scheduled_thermostat(temperature=25, current_temperature=18, hvac_action='idle')
        native.state = 'cool'
        self.assertIsNotNone((await apply())['error'])
        native.state = 'off'
        self.models[0]['category'] = 'other'
        self.assertIsNotNone((await apply())['error'])
        self.assertFalse(self.calls)

    async def test_pause_moves_only_the_setpoint_and_restores_the_accepted_target(self):
        # User requirement, 10 November 2026. Master bathroom: 21 °C left the
        # thermostat idle at 20.5 °C and 22 °C started it; Off blanks its display.
        native, apply = self.scheduled_thermostat(temperature=22, current_temperature=20.5, hvac_action='heating')
        self.capacity.scheduled_heat_shed.return_value = True
        limited = await apply()
        self.assertTrue(limited['result']['heating_curtailed'])
        self.assertEqual((native.state, native.attributes['temperature']), ('heat', 20))
        self.assertEqual(self.calls, ['set_temperature'])
        self.assertEqual(self.physical.ownership.records[OWNER]['heating_pause'],
                         {'entity': 'climate.heater', 'target_c': 22})

        # The thermostat acknowledged and went idle: nothing more is sent.
        native.attributes['hvac_action'] = 'idle'
        await apply()
        self.assertEqual(self.calls, ['set_temperature'])

        self.capacity.scheduled_heat_shed.return_value = False
        self.assertIsNone((await apply())['error'])
        self.assertEqual((native.state, native.attributes['temperature']), ('heat', 22))
        self.assertNotIn('heating_pause', self.physical.ownership.records[OWNER])
        self.assertNotIn('set_hvac_mode', self.calls)
        self.capacity.make_heating_room.assert_not_awaited()

    async def test_pause_steps_lower_only_after_the_thermostat_had_time_to_respond(self):
        from shs_core.device_operations import PAUSE_RESPONSE_SECONDS
        native, apply = self.scheduled_thermostat(temperature=22, current_temperature=20.5, hvac_action='heating')
        self.capacity.scheduled_heat_shed.return_value = True
        await apply()
        await apply()
        self.assertEqual(native.attributes['temperature'], 20, 'A lagging thermostat is not ratcheted down')
        self.physical.command_times['climate.heater'] -= timedelta(seconds=PAUSE_RESPONSE_SECONDS)
        await apply()
        self.assertEqual((native.state, native.attributes['temperature']), ('heat', 19))
        self.assertEqual(self.physical.ownership.records[OWNER]['heating_pause']['target_c'], 22)

    async def test_pause_holds_when_the_thermostat_does_not_report_its_own_temperature(self):
        native, apply = self.scheduled_thermostat(temperature=22, hvac_action='heating')
        self.capacity.scheduled_heat_shed.return_value = True
        result = await apply()
        self.assertEqual(result['error']['kind'], 'observation')
        self.assertEqual(self.calls, [])
        self.assertEqual((native.state, native.attributes['temperature']), ('heat', 22))

    async def test_unit_paused_with_off_by_the_previous_version_returns_to_heat(self):
        native, apply = self.scheduled_thermostat(temperature=22, current_temperature=20.5, hvac_action='idle')
        native.state = 'off'
        self.physical.ownership.records[OWNER] = {'options': self.options,
            'originals': {'climate.heater': 21}, 'heating_suspended': 'climate.heater'}
        self.assertIsNone((await apply())['error'])
        self.assertEqual((native.state, native.attributes['temperature']), ('heat', 22))
        self.assertEqual(self.calls[0], 'set_hvac_mode')
        self.assertNotIn('heating_suspended', self.physical.ownership.records[OWNER])
        # From here a pause only moves the setpoint.
        native.attributes['hvac_action'] = 'heating'
        self.capacity.scheduled_heat_shed.return_value = True
        await apply()
        self.assertEqual((native.state, native.attributes['temperature']), ('heat', 20))

    async def test_idle_paused_thermostat_does_not_reenable_for_a_charging_setback(self):
        native = self.states['climate.heater']
        native.state = 'off'
        native.attributes.update(current_temperature=20.5, hvac_action='idle')
        self.physical.ownership.records[OWNER] = {
            'options': self.options, 'originals': {'climate.heater': 20},
            'heating_suspended': 'climate.heater'}
        slot = dict(start=datetime.now(timezone.utc).isoformat(), charge_setback=True,
                    device_commands={'heater': {'type':'setpoint', 'target_c':20, 'minimum_c':18, 'maximum_c':22}})
        def request():
            return device_intent(OWNER, 'apply', self.plan, slot, configuration_revision=1, policy_revision=1)

        result = await self.physical.perform(request())
        self.assertIsNone(result['error'])
        self.assertFalse(result['result']['decision']['heating'])
        self.assertEqual(self.calls, [])
        self.assertEqual(native.state, 'off')

        native.attributes['current_temperature'] = 19.5
        result = await self.physical.perform(request())
        self.assertIsNone(result['error'])
        self.assertEqual(self.calls, ['set_hvac_mode'])
        self.assertEqual(native.state, 'heat')

    async def test_interval_room_status_and_explicit_override_are_separate(self):
        self.options['device_control_mappings']['heater'].update(
            control_type='switch_schedule', actuator_entity_ids=['switch.heater'],
            room_area_id='bathroom', temperature_entity_id='sensor.room')
        native = {'state': 'off', 'attributes': {}}
        source = SimpleNamespace(options=lambda: self.options, report=lambda entity: native,
                                 area_names=lambda: {'bathroom': 'Bathroom'})
        service = GatewayService(SimpleNamespace(listeners=set()), {}, source)
        service.active = True
        service.heating = self.book
        service.projection = {'execution_devices': [dict(key='heater', name='Heater', category='heating',
            planned=True, mode='controlling', permission={'controller_id': OWNER}, scheduled_heating=False, planned_room_target_c=18, scheduled_room_mode='low-temp')]}
        zone = service.heating_controls()['zones']['room:bathroom']
        self.assertEqual(zone['scheduled_heating'], {OWNER: False})
        self.assertIsNone(zone['override_target_c'])
        self.assertEqual(zone['planned_target_c'], 18)
        self.assertEqual(zone['target_c'], 18)
        self.assertIsNone(zone['applied_c'])
        self.assertEqual(zone['relay_states'], {OWNER: 'off'})
        self.assertEqual(self.calls, [])
        await service.change_heating(dict(owner='room:bathroom', field='target', value=22))
        zone = service.heating_controls()['zones']['room:bathroom']
        self.assertEqual(zone['override_target_c'], 22)
        self.assertIsNone(zone['applied_c'])  # A relay has no native numeric target.
        self.assertEqual(zone['relay_states'], {OWNER: 'off'})
        await service.change_heating(dict(owner='room:bathroom', field='minutes', value=25))
        self.assertEqual(service.heating_controls()['zones']['room:bathroom']['expires_at'],
                         (self.clock + timedelta(minutes=25)).isoformat())
        await service.change_heating(dict(owner='room:bathroom', field='resume', value=None))
        self.assertIsNone(service.heating_controls()['zones']['room:bathroom']['override_target_c'])
        service.projection['execution_devices'][0]['scheduled_heating'] = True
        zone = service.heating_controls()['zones']['room:bathroom']
        self.assertEqual(zone['scheduled_heating'], {OWNER: True})
        self.assertEqual(zone['planned_target_c'], 18)
        self.assertEqual(zone['target_c'], 18)
        await service.change_heating(dict(owner='room:bathroom', field='target', value=21))
        self.clock += timedelta(minutes=61)
        self.assertIsNone(service.heating_controls()['zones']['room:bathroom']['override_target_c'])
        self.assertEqual(self.calls, [])

    def target_number(self, service, owner):
        equipment = load_equipment()
        heating = load_adapter('heating_entities.py', {'callback': lambda fn: fn,
            'equipment_device_info': equipment.equipment_device_info})
        number = load_adapter('number.py', {'HeatingEntity': heating.HeatingEntity, 'NumberEntity': object,
                                            'EvOverrideEntity': type('EvOverrideEntity', (), {}),
            'NumberDeviceClass': SimpleNamespace(TEMPERATURE='temperature', DURATION='duration'),
            'NumberMode': SimpleNamespace(BOX='box')})
        entry = SimpleNamespace(entry_id='home', data={'device_token_id': 'token'},
            runtime_data=SimpleNamespace(service=service, online=True))
        return number.HeatingNumber(entry, owner, service.heating_controls()['zones'][owner], 'target')

    async def test_writable_setpoint_reads_requested_target_independently_of_equipment(self):
        native = {'state': 'heat', 'attributes': self.states['climate.heater'].attributes}
        source = SimpleNamespace(options=lambda: self.options, report=lambda entity: native)
        service = GatewayService(SimpleNamespace(listeners=set()), {}, source)
        service.active = True
        service.heating = self.book
        service.projection = {'execution_devices': [dict(key='heater', name='Heater', category='heating',
            planned=True, mode='controlling', permission={'controller_id': OWNER}, planned_target_c=19)]}

        entity = self.target_number(service, OWNER)
        self.assertEqual(entity.native_value, 19)
        self.assertEqual(entity.extra_state_attributes['planned_target_c'], 19)

        await entity.async_set_native_value(22)
        entity.row = service.heating_controls()['zones'][OWNER]
        self.assertEqual(entity.row['target_c'], 22)
        self.assertEqual(entity.extra_state_attributes['override_target_c'], 22)
        self.assertEqual(entity.extra_state_attributes['equipment_states'], {OWNER: 'heat'})
        self.assertEqual(entity.native_value, 22)
        manual = active_heating(self.book.value, self.options, OWNER, self.clock)
        result = await self.physical.perform(self.intent('heat', manual))
        self.assertIsNone(result['error'])
        entity.row = service.heating_controls()['zones'][OWNER]
        self.assertEqual(entity.native_value, 22)

        native['state'] = 'unavailable'
        entity.row = service.heating_controls()['zones'][OWNER]
        self.assertEqual(entity.native_value, 22)

        self.options['device_control_mappings']['heater']['actuator_entity_ids'] = ['number.target']
        native.update(state='19.5', attributes={'min': 5, 'max': 35, 'step': .5})
        entity.row = service.heating_controls()['zones'][OWNER]
        self.assertEqual(entity.native_value, 22)

    async def test_number_plus_starts_at_preheat_goal_and_expiry_restores_the_current_goal(self):
        room = 'room:room-a'
        self.options['device_control_mappings']['heater']['room_area_id'] = 'room-a'
        native = {'state':'heat','attributes':{'temperature':25,'min_temp':5,'max_temp':35,'target_temp_step':1}}
        source = SimpleNamespace(options=lambda:self.options,report=lambda entity:native,area_names=lambda:{'room-a':'Room A'})
        service = GatewayService(SimpleNamespace(listeners=set()),{},source)
        service.active = True; service.heating = self.book
        row = dict(key='heater',name='Heater',category='heating',planned=True,mode='controlling',
            permission={'controller_id':OWNER},planned_room_target_c=21.4,scheduled_floor_c=18,
            scheduled_room_mode='low-temp',scheduled_heating=True)
        service.projection = {'execution_devices':[row]}
        entity = self.target_number(service,room)
        self.assertEqual(entity.native_value,21.4)
        self.assertEqual(entity.extra_state_attributes['planned_target_c'],21.4)
        self.assertEqual(entity.extra_state_attributes['scheduled_floor_c'],18)
        self.assertEqual(entity.extra_state_attributes['equipment_targets'],{OWNER:25})
        await entity.async_set_native_value(entity.native_value+1)
        entity.row = service.heating_controls()['zones'][room]
        self.assertEqual(entity.native_value,22.4)
        self.assertEqual(entity.extra_state_attributes['override_target_c'],22.4)
        row['planned_room_target_c'] = 22.1
        self.clock += timedelta(minutes=61)
        entity.row = service.heating_controls()['zones'][room]
        self.assertIsNone(entity.extra_state_attributes['override_target_c'])
        self.assertEqual(entity.native_value,22.1)
        self.assertEqual(entity.extra_state_attributes['equipment_targets'],{OWNER:25})
        self.assertFalse(self.calls)

    async def test_mixed_room_override_shares_target_and_restores_the_relay_plan(self):
        room = 'room:bathroom'
        self.options['rooms'] = {'bathroom':{'temperature_entity_id':'sensor.room'}}
        self.plan['room_members'] = {'bathroom':['heater','rack']}
        self.models[0]['load_type'] = 'fixed_full_load'
        self.states['climate.heater'].attributes.update(current_temperature=20.5, hvac_action='idle')
        relay = 'device:rack'
        self.options['device_control_mappings']['heater']['room_area_id'] = 'bathroom'
        self.options['device_control_mappings']['rack'] = {
            'room_area_id': 'bathroom', 'temperature_entity_id': 'sensor.room',
            'control_type': 'switch_schedule', 'actuator_entity_ids': ['switch.rack']}
        self.options['device_modes']['rack'] = 'controlling'
        self.models.append(dict(key='rack', category='heating', control_type='switch_schedule'))
        self.states['sensor.room'] = State('20.5', unit_of_measurement='°C')
        self.states['switch.rack'] = State('off')
        send_thermostat = self.hass.services.async_call

        async def send(domain, service, data, blocking):
            if domain == 'switch':
                self.states['switch.rack'].state = service.removeprefix('turn_')
                self.calls.append(service)
            else:
                await send_thermostat(domain, service, data, blocking)
        self.hass.services.async_call = send

        def report(entity):
            state = self.states.get(entity)
            return dict(state=state.state, attributes=state.attributes) if state else None
        source = SimpleNamespace(options=lambda: self.options, report=report,
                                 area_names=lambda: {'bathroom': 'Bathroom'})
        service = GatewayService(SimpleNamespace(listeners=set()), {}, source)
        service.active = True
        service.heating = self.book
        service.projection = {'execution_devices': [
            dict(key=key, name=key, category='heating', planned=True, mode='controlling',
                 permission={'controller_id': owner}, planned_room_target_c=18)
            for key, owner in (('heater', OWNER), ('rack', relay))]}
        zones = service.heating_controls()['zones']
        self.assertEqual(list(zones), [room])
        self.assertEqual(zones[room]['entity_owner'], OWNER)
        self.assertEqual(zones[room]['target_c'], 18)
        self.assertEqual(zones[room]['equipment_targets'], {OWNER:20})
        await service.change_heating(dict(owner=room, field='minutes', value=1))
        await service.change_heating(dict(owner=room, field='target', value=22))
        status = service.heating_controls()['zones'][room]
        self.assertEqual(status['override_target_c'], 22)
        self.assertEqual(status['equipment_targets'], {OWNER: 20})
        self.assertEqual(status['applied_c'], 20)
        manual = self.book.value['zones'][room]
        self.assertEqual(heating_members(self.book.value), {OWNER, relay})
        self.assertEqual(active_heating(self.book.value, self.options, relay, self.clock), manual)

        result = await self.physical.perform(self.intent('heat', manual))
        self.assertIsNone(result['error'])
        slot = dict(start=self.clock.isoformat(), device_commands={
            'rack': {'type': 'switch_schedule', 'on_seconds': 0}})
        slot['room_targets'] = {'bathroom':{'mode':'low-temp','target_c':18}}
        slot['room_control_targets'] = {'bathroom':18}
        def relay_intent(operation, heating=None):
            return device_intent(relay, operation, self.plan, slot, configuration_revision=1,
                                 policy_revision=1, heating=heating)

        result = await self.physical.perform(relay_intent('heat', manual))
        self.assertIsNone(result['error'])
        self.assertIn('sensor.room', result['reads'])
        self.assertEqual(self.states['switch.rack'].state, 'on')
        self.states['sensor.room'].state = 'unavailable'
        result = await self.physical.perform(relay_intent('heat', manual))
        self.assertEqual(result['error']['kind'], 'observation')
        self.assertEqual(self.states['switch.rack'].state, 'on')
        self.states['sensor.room'].state = '22.3'
        self.assertIsNone((await self.physical.perform(relay_intent('heat', manual)))['error'])
        self.assertEqual(self.states['switch.rack'].state, 'off')
        self.states['sensor.room'].state = '21.9'
        self.assertIsNone((await self.physical.perform(relay_intent('heat', manual)))['error'])
        self.assertEqual(self.states['switch.rack'].state, 'on')

        self.clock += timedelta(minutes=1)
        self.assertIsNone((await self.physical.perform(relay_intent('apply')))['error'])
        self.assertEqual(self.states['switch.rack'].state, 'off')
        self.assertIsNone(service.heating_controls()['zones'][room]['expires_at'])

    async def test_saved_device_override_moves_to_room_without_adding_members(self):
        legacy = (await self.edit('target', 22))['zones'][OWNER]
        self.options['device_control_mappings']['heater']['room_area_id'] = 'bathroom'
        self.options['device_control_mappings']['rack'] = {
            'room_area_id': 'bathroom', 'temperature_entity_id': 'sensor.room',
            'control_type': 'switch_schedule', 'actuator_entity_ids': ['switch.rack']}
        self.options['device_modes']['rack'] = 'controlling'
        reopened = HeatingOverrides(self.book.store, Mock(), now=lambda: self.clock)
        self.addCleanup(reopened.close)
        await reopened.load(self.options)
        saved = reopened.value['zones']['room:bathroom']
        self.assertEqual(saved['expires_at'], legacy['expires_at'])
        self.assertEqual(saved['bindings'], {OWNER: ['climate.heater']})
        self.assertIsNone(active_heating(reopened.value, self.options, 'device:rack', self.clock))
        await reopened.load(self.options)
        self.assertEqual(reopened.value['zones'], {'room:bathroom': saved})

    async def test_duration_edits_and_restart_use_one_absolute_end(self):
        first = (await self.edit('target', 22))['zones'][OWNER]
        self.assertEqual(datetime.fromisoformat(first['expires_at']) - self.clock, timedelta(minutes=60))
        self.clock += timedelta(minutes=5)
        newer = (await self.edit('target', 23))['zones'][OWNER]
        self.assertEqual(newer['expires_at'], first['expires_at'])
        latest = (await self.edit('minutes', 20))['zones'][OWNER]
        self.assertEqual(datetime.fromisoformat(latest['expires_at']) - self.clock, timedelta(minutes=20))
        restored = HeatingOverrides(self.book.store, Mock(), now=lambda:self.clock)
        self.addCleanup(restored.close)
        await restored.load()
        self.assertEqual(active_heating(restored.value, self.options, OWNER, self.clock), latest)
        self.clock += timedelta(minutes=20)
        self.assertIsNone(active_heating(restored.value, self.options, OWNER, self.clock))

    async def test_manual_setpoint_fences_old_target_and_plan_then_resumes_current_slot(self):
        old = (await self.edit('target', 22))['zones'][OWNER]
        latest = (await self.edit('target', 23))['zones'][OWNER]
        result = await self.physical.perform(self.intent('heat', old))
        self.assertEqual(result['error']['kind'], 'heating')
        result = await self.physical.perform(self.intent('apply'))
        self.assertEqual(result['error']['kind'], 'heating')
        self.assertEqual(self.calls, [])
        result = await self.physical.perform(self.intent('heat', latest))
        self.assertEqual(result['result']['state'], 'manual')
        self.assertEqual(self.states['climate.heater'].attributes['temperature'], 23)
        self.capacity.make_heating_room.assert_not_awaited()
        await self.physical.perform(self.intent('heat', latest))
        self.capacity.make_heating_room.assert_not_awaited()
        await self.edit('resume', None)
        result = await self.physical.perform(self.intent('apply'))
        self.assertIsNone(result['error'])
        self.assertEqual(self.states['climate.heater'].attributes['temperature'], 19)

    async def test_expiry_lowers_target_without_waiting_for_battery_charging_to_stop(self):
        await self.edit('minutes', 1)
        manual = (await self.edit('target', 22))['zones'][OWNER]
        self.physical.external_ready = Mock(side_effect=lambda device, *, entity, value,
                priority=False, require_battery_release=True: priority or not require_battery_release)
        self.capacity.lowers_heating_target.side_effect = lambda entity, value: (
            value <= self.states[entity].attributes['temperature'])
        result = await self.physical.perform(self.intent('heat', manual))
        self.assertIsNone(result['error'])
        self.clock += timedelta(minutes=1)

        scheduled = {**self.intent('apply'), 'headroom_reserved': False}
        result = await self.physical.perform(scheduled)
        self.assertIsNone(result['error'])
        self.assertFalse(result['reservation_required'])
        self.assertEqual(result['deadlines'], [])
        self.assertEqual(self.states['climate.heater'].attributes['temperature'], 19)

        self.states['climate.heater'].attributes['temperature'] = 18
        self.physical.external_ready = Mock(side_effect=ControlDeadlineError('Waiting for house import capacity'))
        result = await self.physical.perform({**scheduled, 'request_id': 'raise'})
        self.assertTrue(result['reservation_required'])
        self.assertEqual([row['name'] for row in result['deadlines']], ['battery_headroom'])
        self.assertEqual(self.states['climate.heater'].attributes['temperature'], 18)

    async def test_capacity_shortfall_reduces_load_and_retries_the_same_event(self):
        latest = (await self.edit('target', 22))['zones'][OWNER]
        self.physical.external_ready = Mock(side_effect=[False, True, True])
        result = await self.physical.perform(self.intent('heat', latest))
        self.capacity.make_heating_room.assert_awaited_once()
        self.assertEqual(result['result']['state'], 'manual')
        self.assertEqual(self.calls, ['set_temperature'])

    async def test_app_applies_override_with_no_slot_and_does_not_log_plan_execution(self):
        await self.edit('target', 24)
        self.coordinator.async_cached_device_configuration.return_value = self.models
        self.coordinator.current_plan_slot = None

        async def perform(owner, operation, plan, slot, *, heating=None):
            value = device_intent(owner, operation, plan, slot, configuration_revision=1,
                                  policy_revision=1, heating=heating)
            return await self.physical.perform(value)

        self.controller.devices = SimpleNamespace(
            heating=self.book.value, perform=perform,
            ownership=AsyncMock(side_effect=self.physical.ownership.snapshot),
            synchronize=AsyncMock(side_effect=lambda models, *, options:self.physical.ownership.snapshot()),
        )
        self.controller.record_execution = AsyncMock()
        await self.controller.async_start()
        self.assertEqual(self.controller.status[OWNER]['state'], 'manual')
        self.assertEqual(self.states['climate.heater'].attributes['temperature'], 24)
        self.controller.record_execution.assert_not_awaited()

    async def test_curtailment_retains_control_and_verification_keeps_applied_setting(self):
        # Manual heating-override relief shares the pause routine: Heat stays
        # selected and only the setpoint moves (10 November 2026).
        self.capacity.heating_cap = lambda owner:{'thermostat':True}
        self.states['climate.heater'].attributes.update(current_temperature=19.2, hvac_action='heating')
        result = await self.physical.perform(self.intent('apply'))
        self.assertTrue(result['result']['heating_curtailed'])
        self.assertEqual(self.states['climate.heater'].state, 'heat')
        self.assertEqual(self.states['climate.heater'].attributes['temperature'], 19)
        self.assertEqual(self.calls, ['set_temperature'])
        self.assertIn(OWNER, self.physical.ownership.records)
        self.options['device_modes']['heater'] = 'control_verification'
        result = await self.physical.perform(self.intent('release'))
        self.assertIsNone(result['error'])
        self.assertEqual(self.states['climate.heater'].state, 'heat')
        self.assertEqual(self.states['climate.heater'].attributes['temperature'], 19)
        self.assertEqual(self.calls, ['set_temperature'])
        self.assertNotIn(OWNER, self.physical.ownership.records)


class HeatingCapacityTests(IsolatedAsyncioTestCase):
    asyncSetUp = metadata.MetadataTests.asyncSetUp

    async def test_room_relay_reserves_capacity_only_while_calling_for_heat(self):
        owner = 'device:rack'
        self.options['device_control_mappings'] = {'rack': {
            'room_area_id': 'bathroom', 'temperature_entity_id': 'sensor.room',
            'control_type': 'switch_schedule', 'actuator_entity_ids': ['switch.rack']}}
        self.options['device_modes'] = {'rack': 'controlling'}
        self.source.configuration.options = lambda: self.options
        now = datetime.now(timezone.utc)
        self.service.heating = SimpleNamespace(now=lambda: now, value={'zones': {'room:bathroom': {
            'bindings': {owner: heating_binding(self.options, owner)}, 'target_c': 22, 'revision': 1,
            'expires_at': (now + timedelta(minutes=1)).isoformat()}}})
        self.rows.update({'sensor.room': {'state': '21', 'attributes': {'unit_of_measurement': '°C'}},
                          'switch.rack': {'state': 'off', 'attributes': {}}})
        self.source.report = self.rows.get
        effect = {'logical': owner, 'possible_w': 750}
        self.source.describe_import = Mock(return_value=effect)
        namespace = self.source.heating_effects.__globals__
        namespace.update(active_heating=active_heating, heating_binding=heating_binding,
                         heating_members=heating_members, relay_heat=relay_heat, room_temperature=room_temperature)
        self.assertEqual(self.source.heating_effects(), {owner: effect})
        self.source.describe_import.assert_called_once_with(owner, 'switch.rack', 'on')
        self.rows['sensor.room']['state'] = '23'
        self.assertEqual(self.source.heating_effects(), {})

    def make_room(self):
        now = datetime.now(timezone.utc)
        self.options['device_control_mappings'] = {
            'heater': {'control_type':'setpoint', 'actuator_entity_ids':['climate.heater']},
            **{key: {'control_type':'switch_schedule', 'actuator_entity_ids':[f'switch.{key}']}
               for key in ('first', 'second')},
        }
        self.options['device_modes'] = {key:'controlling' for key in ('heater', 'first', 'second')}
        self.source.configuration.options = lambda: self.options
        revision = 1
        self.service.heating = SimpleNamespace(now=lambda:now, value={
            'order':['device:second', 'device:first'], 'zones': {OWNER:{
                'binding':heating_binding(self.options, OWNER), 'expires_at':(now + timedelta(minutes=60)).isoformat(),
                'target_c':22, 'revision':revision}},
        })
        reserved = {OWNER:{'logical':OWNER, 'possible_w':2000}}
        self.source.heating_effects = lambda:reserved
        self.source.refresh_capacity = AsyncMock()
        self.source.capacity_update = AsyncMock()
        self.service.authorize_device = Mock()
        self.service.import_limit_w = 15000
        self.source.discharge_credit = lambda *args:0
        intents = {}
        for key in ('first','second'):
            owner, entity = f'device:{key}', f'switch.{key}'
            self.physical.ownership.records[owner] = {'originals':{entity:'on'}}
            self.source.capacity['devices'][f'device@{entity}'] = {
                'settled':{'after_w':2500,'controls':{entity:'on'},'order':1}, 'effects':{}}
            intents[owner] = dict(request_id=key, device=owner, operation='apply', configuration_revision=1,
                                  policy_revision=1, parameters={'start':now.isoformat()}, headroom_reserved=False)
        self.source.capacity['coordination'] = {'intents':intents}
        self.physical.capacity_reduction_available = lambda *args:True
        self.physical.perform = AsyncMock()
        namespace = self.source.make_heating_room.__globals__
        namespace.update(timedelta=timedelta, active_heating=active_heating, HeatingDeferred=HeatingDeferred)
        return {'device':OWNER, 'parameters':{'revision':revision, 'target_c':22},
                'configuration_revision':1, 'policy_revision':1}

    async def test_ranked_reduction_only_after_headroom_is_exhausted(self):
        request = self.make_room()
        self.source.import_required = lambda **kwargs:14000
        await self.source.make_heating_room(request)
        self.physical.perform.assert_not_awaited()
        self.source.import_required = lambda **kwargs:17000
        await self.source.make_heating_room(request)
        self.assertEqual(self.physical.perform.await_args.args[0]['device'], 'device:second')
        caps = self.source.capacity_update.await_args.args[1]
        self.assertEqual(list(caps), ['device@switch.second'])
        self.assertEqual(caps['device@switch.second']['heating'], {OWNER:1})


    async def test_newest_wins_between_a_charge_override_and_a_room_override(self):
        # docs/ev-charge-override.md: the override set most recently keeps the capacity.
        from shs_core.ev_charge_override import EvChargeOverride
        from shs_core.heating_overrides import heating_room
        self.make_room()
        self.source.ev_override_newer.__globals__['heating_room'] = heating_room
        now = self.service.heating.now()
        zone = self.service.heating.value['zones'][OWNER]
        self.service.heating.value['order'].append('ev')
        store = EvChargeOverride(SimpleNamespace(), lambda: None)
        store.value['active'] = dict(target_soc=90, deadline=None, started_at=now.isoformat(),
                                     saved_limit=None, raised_limit=None)
        store.live = dict(current_a=16, slack_h=-1000.0, urgent=True, started_at=now.isoformat())
        self.service.ev_override = store
        cap = {'owner':'ev', 'heating':{OWNER:1}}
        zone['started_at'] = (now - timedelta(minutes=10)).isoformat()
        self.assertTrue(self.source.ev_override_newer(OWNER))
        self.assertFalse(self.source.heating_cap_current(cap), 'the newer car is not cut back for the room')
        zone['started_at'] = (now + timedelta(minutes=1)).isoformat()
        self.assertFalse(self.source.ev_override_newer(OWNER))
        self.assertTrue(self.source.heating_cap_current(cap), 'a newer room may cut the car back')

    async def test_a_paused_thermostat_releases_only_measured_watts(self):
        capacity = empty_capacity()
        identity = 'device@climate.other'
        effect = dict(device=identity, logical='device:other', changed='climate.other', sensor='sensor.other',
                      before_w=2000, after_w=0, possible_w=0, controls={'climate.other':'off'},
                      signed=False, scale=1, overhead_w=0, response_tolerance_w=0)
        prepare_capacity(capacity, 'pause', effect, 10)
        dispatch_capacity(capacity, 'pause', 10)
        finish_capacity(capacity, 'pause', 'service_returned')
        observations = {'climate.other': (11, dict(entity_id='climate.other', state='off', attributes={})),
                        'sensor.other': (12, dict(state='2000', last_reported='2026-10-17T00:00:00Z',
                                   attributes={'unit_of_measurement':'W', 'state_class':'measurement'}))}
        observe_capacity(capacity, 12, observations.__getitem__)
        self.assertEqual(capacity_bound(capacity['devices'][identity]), 2000)
        observations['sensor.other'] = (13, {**observations['sensor.other'][1], 'state':'0'})
        observe_capacity(capacity, 13, observations.__getitem__)
        self.assertEqual(capacity_bound(capacity['devices'][identity]), 0)

    async def test_off_thermostat_with_standby_draw_releases_its_peak_after_readback(self):
        capacity = empty_capacity()
        entity, sensor = 'climate.room', 'sensor.room'
        identity = 'device@climate.room'
        effect = dict(device=identity, logical='device:room', changed=entity, sensor=sensor,
                      before_w=2000, after_w=0, possible_w=0, controls={entity:'off'},
                      signed=False, scale=1, overhead_w=0, response_tolerance_w=0)
        prepare_capacity(capacity, 'pause', effect, 10)
        dispatch_capacity(capacity, 'pause', 10)
        finish_capacity(capacity, 'pause', 'service_returned')
        observations = {
            entity: (12, dict(entity_id=entity, state='off', attributes={'hvac_action':'idle'})),
            sensor: (11, dict(state='1.7', last_reported='2026-10-17T00:00:00Z',
                attributes={'unit_of_measurement':'W', 'state_class':'measurement'}))}
        observe_capacity(capacity, 12, observations.__getitem__)
        self.assertEqual(capacity_bound(capacity['devices'][identity]), 2000)
        observations[sensor] = (13, observations[sensor][1])
        observe_capacity(capacity, 13, observations.__getitem__)
        self.assertEqual(capacity_bound(capacity['devices'][identity]), 0)
