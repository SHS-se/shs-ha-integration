"""Execute the real per-device controller through an in-memory HA boundary."""
from copy import deepcopy
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import unittest
import test_controller as fixtures
State = fixtures.State
from shs_core.controller import ScheduledController
from command_fixture import native_executor, controller_inputs
from shs_core.device_commands import validate_commands
from shs_core.device_port import device_intent
from shs_core.device_gateway import DeviceGateway, DeviceIntent


class DeviceExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixtures.ControllerTests.setUp(self)
        self.states['switch.heater'] = State('on')
        self.states['number.target'] = State(20, min=5, max=35, step=.5, unit_of_measurement='°C')
        self.options['device_control_mappings']['heater'] = {
            'control_type': 'permit_inhibit', 'actuator_entity_ids': ['switch.heater'],
            'max_inhibit_slots': 2}
        self.options['device_modes']['heater'] = 'controlling'
        self.coordinator.optimisation_plan.update(schema_version=7, device_models=[
            {'key': 'heater', 'control_type': 'permit_inhibit'}])
        self.coordinator.async_cached_device_configuration = AsyncMock(return_value=[{'key': 'heater', 'control_type': 'permit_inhibit'}])
        self.slot['device_commands'] = {'heater': {'type': 'permit_inhibit', 'permitted': False}}

    async def test_permission_disable_restores_and_acknowledgement_is_not_power(self):
        await self.controller.async_start()
        self.assertEqual(self.states['switch.heater'].state, 'off')
        self.assertEqual(self.controller.status['device:heater']['state'], 'commanded')
        self.assertNotIn('measured_power_w', self.controller.status['device:heater'])
        self.options['device_modes']['heater'] = 'planning'
        await self.controller.async_tick()
        self.assertEqual(self.states['switch.heater'].state, 'on')
        self.assertNotIn('device:heater', self.controller.ownership.records)

    async def test_car_spare_budget_protects_battery_allocation_not_the_whole_slot(self):
        self.controller.devices = object()
        self.controller._physical = AsyncMock()
        self.options['device_modes']['$battery'] = 'controlling'
        self.slot.update(ev_target_current_a=10, load_w=10500, ev_w=6900, battery_idle_w=100,
                         battery_command={'operation': 'grid_charge'})
        await self.controller.execute_ev(self.options, self.slot)
        self.assertTrue(self.controller._physical.await_args.args[3]['hold_spare_increase'])
        selected = self.controller._physical.await_args.args[3]
        self.slot.update(ev_min_current_a=5, ev_max_current_a=16)
        selected = {**selected, 'ev_min_current_a':5, 'ev_max_current_a':16}
        intent = device_intent('ev', 'apply', self.coordinator.optimisation_plan, selected,
            configuration_revision=1, policy_revision=1)
        _, decoded = DeviceGateway._decode(None, DeviceIntent.parse(intent))
        self.assertTrue(decoded['hold_spare_increase'])

        self.controller.battery_runtime = SimpleNamespace(ev_spare_capacity_available=Mock(return_value=True))
        await self.controller.execute_ev(self.options, self.slot)
        self.assertEqual(self.controller._physical.await_args.args[3]['spare_house_w'], 3500)
        self.controller.battery_runtime.ev_spare_capacity_available.assert_called_with(self.slot['start'])
        self.controller.battery_runtime.ev_spare_capacity_available.return_value = False
        await self.controller.execute_ev(self.options, self.slot)
        self.assertNotIn('spare_house_w', self.controller._physical.await_args.args[3])

        self.controller.battery_runtime.ev_spare_capacity_available.return_value = None
        self.controller._physical.reset_mock()
        await self.controller.execute_ev(self.options, self.slot)
        self.assertTrue(self.controller._physical.await_args.args[3]['hold_spare_increase'])

        self.slot['battery_command'] = {'operation': 'hold'}
        await self.controller.execute_ev(self.options, self.slot)
        self.assertEqual(self.controller._physical.await_args.args[3]['spare_house_w'], 3500)
        self.assertNotIn('spare_house_w', self.slot)

    async def test_ev_below_supported_current_pauses_switch_and_recovers_plan(self):
        fixtures.ControllerTests.setUp(self)
        self.options['device_modes']['$ev'] = 'controlling'
        self.states['switch.charge'].state = 'on'
        self.slot.update(ev_target_current_a=10, ev_min_current_a=5, ev_max_current_a=16)
        self.controller.ev_import_current = AsyncMock(return_value=0)
        await self.controller.async_start()
        self.assertEqual(self.states['switch.charge'].state, 'off')
        self.assertEqual(self.states['number.current'].state, '8')
        self.assertEqual(self.controller.status['ev']['state'], 'limited')
        self.assertNotIn('attention', self.controller.status['ev'])
        self.controller.ev_import_current.return_value = 10
        await self.controller.async_tick()
        self.assertEqual(self.states['switch.charge'].state, 'on')
        self.assertEqual(float(self.states['number.current'].state), 10)

    async def test_unknown_optional_eligibility_does_not_block_ev_target_stop(self):
        fixtures.ControllerTests.setUp(self)
        self.options['device_modes']['$ev'] = 'controlling'
        self.states['switch.charge'].state = 'on'
        self.states['number.current'].state = '14'
        self.states['sensor.ev_soc'].state = '80'
        self.slot.update(ev_target_current_a=10, ev_min_current_a=5, ev_max_current_a=16,
            spare_house_w=6000, hold_spare_increase=True)
        self.controller.ev_import_current = AsyncMock(side_effect=AssertionError('Target check must precede sizing'))
        await self.controller.async_start()
        self.assertEqual(self.states['switch.charge'].state, 'off')
        self.assertEqual(self.states['number.current'].state, '14')

    async def test_website_exclusion_restores_even_if_old_plan_remains(self):
        await self.controller.async_start()
        self.coordinator.async_cached_device_configuration.return_value = []
        await self.controller.async_tick()
        self.assertEqual(self.states['switch.heater'].state, 'on')
        self.assertEqual(self.controller.status['device:heater']['state'], 'disabled')

    async def test_external_change_starts_the_override_and_ownership_survives_restart(self):
        await self.controller.async_start()
        # Moments after SHS's own write, a mismatch may be that write still landing.
        self.states['switch.heater'].state = 'on'
        await self.controller.async_tick()
        self.assertEqual(self.controller.status['device:heater']['state'], 'commanded')
        self.assertEqual(self.states['switch.heater'].state, 'off')
        self.assertEqual(self.controller.ownership.records['device:heater']['originals'], {'switch.heater': 'on'})
        # 11 December 2026: a change made outside SHS starts the device override.
        self.states['switch.heater'].state = 'on'
        other = ScheduledController(controller_inputs(self.hass), self.coordinator, self.store, lambda: deepcopy(self.options), native_executor=native_executor(self.hass))
        await other.async_start()
        self.assertEqual(other.status['device:heater']['state'], 'manual')
        self.assertEqual(self.states['switch.heater'].state, 'on', 'held as it was set')
        self.assertEqual(other.ownership.records['device:heater']['originals'], {'switch.heater': 'on'})

    async def test_a_journalled_external_change_latch_is_discarded_and_control_resumes(self):
        # Before 18 October 2026 an external change latched the device and handed it back.
        self.store.saved = {'records': {}, 'overrides': {'device:heater':
            'Actuator changed outside SHS; set this device to Verification and back to Controlling to resume'}}
        await self.controller.async_start()
        self.assertEqual(self.controller.ownership.overrides, {})
        self.assertEqual(self.controller.status['device:heater']['state'], 'commanded')
        self.assertEqual(self.states['switch.heater'].state, 'off')

    async def test_expiry_and_schema_six_do_not_infer_commands_from_watts(self):
        await self.controller.async_start()
        self.calls.clear()
        self.coordinator.optimisation_plan['schema_version'] = 6
        await self.controller.async_tick()
        self.assertEqual(self.calls, [], 'no command is inferred, and none is handed back')
        self.assertEqual(self.states['switch.heater'].state, 'off')
        self.assertEqual(self.controller.status['device:heater']['state'], 'idle')

    async def test_conflicting_owners_never_capture_or_write(self):
        self.options['device_modes']['duplicate'] = 'controlling'
        self.options['device_control_mappings']['duplicate'] = deepcopy(self.options['device_control_mappings']['heater'])
        await self.controller.async_start()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.controller.status['device:heater']['state'], 'fault')

    async def test_elapsed_pause_never_overrides_planner_permission(self):
        await self.controller.async_start()
        self.controller.ownership.records['device:heater']['inhibited_since'] = (datetime.now(timezone.utc) - timedelta(minutes=31)).isoformat()
        await self.controller.async_tick()
        self.assertEqual(self.states['switch.heater'].state, 'off')
        self.assertEqual(self.controller.status['device:heater']['state'], 'commanded')
        self.assertIn('device:heater', self.controller.ownership.records)

    async def test_setpoint_and_mapping_edit_restore_original_target(self):
        mapping = self.options['device_control_mappings']['heater']
        mapping.update(control_type='setpoint', setpoint_entity_id='number.target')
        self.coordinator.optimisation_plan['device_models'][0]['control_type'] = 'setpoint'
        self.coordinator.async_cached_device_configuration.return_value[0]['control_type'] = 'setpoint'
        self.slot['device_commands']['heater'] = {'type': 'setpoint', 'target_c': 21.4, 'minimum_c': 20, 'maximum_c': 23}
        await self.controller.async_start()
        self.assertEqual(float(self.states['number.target'].state), 21.5)
        self.assertEqual(self.controller.status['device:heater']['decision'],
                         {'kind': 'setpoint', 'target_c': [21.5]})
        mapping['setpoint_entity_id'] = 'number.missing'
        await self.controller.async_tick()
        # A new target entity waits for the select; the old one keeps its setting meanwhile.
        self.assertEqual(float(self.states['number.target'].state), 21.5)
        self.assertEqual(self.controller.status['device:heater']['state'], 'fault')
        self.assertIn('Verification', self.controller.status['device:heater']['reason'])
        self.options['device_modes']['heater'] = 'monitoring'
        await self.controller.async_tick()
        self.assertEqual(float(self.states['number.target'].state), 20)

    async def test_completed_service_without_state_update_is_commanded_not_measured(self):
        self.hass.services.async_call = AsyncMock()
        await self.controller.async_start()
        self.hass.services.async_call.assert_awaited_once_with(
            'switch', 'turn_off', {'entity_id': 'switch.heater'}, blocking=True)
        status = self.controller.status['device:heater']
        self.assertEqual(status['state'], 'commanded')
        self.assertNotIn('measured_power_w', status)
        self.assertEqual(self.states['switch.heater'].state, 'on')
        self.assertIn('device:heater', self.controller.ownership.records)

    async def test_service_failure_after_effect_is_fault_and_restores(self):
        original_call = self.hass.services.async_call
        async def fail_after_effect(domain, service, data, blocking):
            await original_call(domain, service, data, blocking)
            if service == 'turn_off':
                raise TimeoutError('service outcome unknown')
        self.hass.services.async_call = fail_after_effect
        await self.controller.async_start()
        # The effect is held, not undone: a fault never hands the device back.
        self.assertEqual(self.calls, [('switch.heater', 'off')])
        self.assertEqual(self.controller.status['device:heater']['state'], 'fault')
        self.assertIn('service outcome unknown', self.controller.status['device:heater']['reason'])
        self.assertEqual(self.states['switch.heater'].state, 'off')
        self.assertIn('device:heater', self.controller.ownership.records)

    async def test_bad_or_missing_device_command_rejected(self):
        models = self.coordinator.optimisation_plan['device_models']
        for commands in ({}, {'heater': {'type': 'permit_inhibit', 'permitted': 1}},
                         {'heater': {'type': 'setpoint', 'target_c': 21}}):
            with self.assertRaises(ValueError):
                validate_commands(commands, models)

    async def test_switch_restore_is_immediate_without_shs_run_timers(self):
        mapping = self.options['device_control_mappings']['heater']
        mapping.update(control_type='switch_schedule')
        self.states['switch.heater'].last_changed = datetime.now(timezone.utc) - timedelta(minutes=10)
        self.coordinator.optimisation_plan['device_models'][0]['control_type'] = 'switch_schedule'
        self.coordinator.async_cached_device_configuration.return_value[0]['control_type'] = 'switch_schedule'
        self.slot['device_commands']['heater'] = {'type':'switch_schedule', 'on_seconds':0}
        await self.controller.async_start()
        self.assertEqual(self.states['switch.heater'].state, 'off')
        self.options['device_modes']['heater'] = 'planning'
        await self.controller.async_tick()
        self.assertEqual(self.states['switch.heater'].state, 'on')
        self.assertFalse(self.controller.ownership.records)

    async def test_climate_target_acknowledgement_preserves_heating_mode(self):
        self.hass.config = SimpleNamespace(units=SimpleNamespace(temperature_unit='°C'))
        self.states['climate.heater'] = State('heat', temperature=20, min_temp=5, max_temp=35, target_temp_step=.5)
        mapping = self.options['device_control_mappings']['heater']
        mapping.update(control_type='setpoint', actuator_entity_ids=['climate.heater'])
        self.coordinator.optimisation_plan['device_models'][0]['control_type'] = 'setpoint'
        self.coordinator.async_cached_device_configuration.return_value[0]['control_type'] = 'setpoint'
        self.slot['device_commands']['heater'] = {'type':'setpoint', 'target_c':21.5, 'minimum_c':20, 'maximum_c':23}
        async def climate_call(domain, service, data, blocking):
            self.assertIsNotNone(self.store.saved)
            self.assertEqual(service, 'set_temperature')
            self.states[data['entity_id']].attributes['temperature'] = data['temperature']
        self.hass.services.async_call = climate_call
        await self.controller.async_start()
        self.assertEqual(self.states['climate.heater'].attributes['temperature'],21.5)
        self.assertEqual(self.states['climate.heater'].state,'heat')
        self.options['device_modes']['heater'] = 'planning'
        await self.controller.async_tick()
        self.assertEqual(self.states['climate.heater'].attributes['temperature'],20)

    async def test_whole_degree_thermostat_rounds_half_degrees_up(self):
        # A BHT-002 only accepts whole degrees. 22.5 °C becomes 23, even above
        # the plan's 22.5 maximum, so the room gets at least the planned heat.
        self.hass.config = SimpleNamespace(units=SimpleNamespace(temperature_unit='°C'))
        self.states['climate.heater'] = State('heat', temperature=18, min_temp=5, max_temp=90, target_temp_step=1)
        mapping = self.options['device_control_mappings']['heater']
        mapping.update(control_type='setpoint', actuator_entity_ids=['climate.heater'])
        self.coordinator.optimisation_plan['device_models'][0]['control_type'] = 'setpoint'
        self.coordinator.async_cached_device_configuration.return_value[0]['control_type'] = 'setpoint'
        self.slot['device_commands']['heater'] = {'type':'setpoint', 'target_c':22.5, 'minimum_c':18, 'maximum_c':22.5}
        async def climate_call(domain, service, data, blocking):
            self.states[data['entity_id']].attributes['temperature'] = data['temperature']
        self.hass.services.async_call = climate_call
        await self.controller.async_start()
        self.assertEqual(self.controller.status['device:heater']['state'], 'commanded')
        self.assertEqual(self.states['climate.heater'].attributes['temperature'], 23)
        # Anything other than a half rounds to the nearest degree.
        for planned, written in ((20.6, 21), (20.4, 20), (21.46, 21), (21.11, 21), (21.38, 21), (21.5, 22)):
            self.slot['device_commands']['heater'].update(target_c=planned, maximum_c=23)
            await self.controller.async_tick()
            self.assertEqual(self.states['climate.heater'].attributes['temperature'], written)

    async def test_lost_ownership_inventory_holds_control(self):
        await self.controller.async_start()
        self.coordinator.async_cached_device_configuration.side_effect = ValueError('bad cache')
        await self.controller.async_tick()
        self.assertEqual(self.states['switch.heater'].state,'off')
        self.assertIn('could not be read', self.controller.status['device:heater']['reason'])
        self.assertIn('device:heater', self.controller.ownership.records)

    async def test_server_generated_schema_seven_fixture_validates_in_ha(self):
        import json
        from pathlib import Path
        from shs_core.optimisation import validate_plan_contract
        fixture = json.loads((Path(__file__).parent / 'fixtures/schema-7-device-plan.json').read_text())
        now = datetime.fromisoformat(fixture['validation_time'].replace('Z','+00:00'))
        validate_plan_contract(fixture['plan'], now)
        fixture['plan']['plans']['cost']['slots'][-1]['device_commands']['thermostat']['target_c'] = float('nan')
        validate_plan_contract(fixture['plan'], now)

    async def test_website_method_change_hands_back_previous_mapping(self):
        await self.controller.async_start()
        self.coordinator.async_cached_device_configuration.return_value[0]['control_type'] = 'switch_schedule'
        await self.controller.async_tick()
        self.assertEqual(self.states['switch.heater'].state, 'on')
        self.assertFalse(self.controller.ownership.records)

    async def test_a_release_waits_for_a_missing_actuator_instead_of_marking_it_changed(self):
        await self.controller.async_start()
        del self.states['switch.heater']
        self.options['device_modes']['heater'] = 'monitoring'
        await self.controller.async_tick()
        self.assertFalse(self.controller.eligible('device:heater', self.options))
        self.assertTrue(self.controller.ownership.records['device:heater']['restoration_pending'])
        self.assertNotIn('device:heater', self.controller.ownership.overrides)
        self.assertEqual(self.controller.status['device:heater']['state'], 'pending')
        self.states['switch.heater'] = State('off')
        await self.controller.async_tick()
        self.assertFalse(self.controller.ownership.records)
        self.assertEqual(self.states['switch.heater'].state, 'on')


class IntervalSetpointTests(unittest.TestCase):
    def test_native_heat_request_is_supported_and_never_silently_clamped(self):
        from shs_core.native_commands import heating_setpoint
        self.assertEqual(heating_setpoint(True, 20, 5, 35, 1), 22)
        self.assertEqual(heating_setpoint(False, 20, 5, 35, 1), 18)
        for on, ambient in [(True, 34), (False, 5)]:
            with self.assertRaises(ValueError):
                heating_setpoint(on, ambient, 5, 35, 1)
        for on in [True, False]:
            validate_commands({'heater':{'type':'heating_schedule','heating':on}},
                              [{'key':'heater','control_type':'setpoint'}])
        with self.assertRaises(ValueError):
            validate_commands({'heater':{'type':'heating_schedule','heating':.5}},
                              [{'key':'heater','control_type':'setpoint'}])
