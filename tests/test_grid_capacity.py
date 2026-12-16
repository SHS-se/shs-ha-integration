"""House-wide import checks use live readings and owned native settings."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, AsyncMock, patch

import test_gateway_metadata as metadata
import test_verification as verification
import test_battery_gateway as battery
from shs_core.grid_capacity import (required_import, import_limit, empty_capacity,
    prepare_capacity, finish_capacity, observe_capacity, capacity_bound, dispatch_capacity, commanded_controls,
    capacity_key, canonicalize_capacity)
from shs_core.command_journal import Command, NativeAction, OffTemperature
from shs_core.device_draw import DeviceDraw, DrawBinding
from shs_core.device_operations import ControlDeadlineError, ControlObservationError, DeviceOperations, checked_state
from shs_core.device_gateway import DeviceIntent, DeviceGateway
from shs_core.gateway_journal import AdmissionPending
from shs_core.native_configuration import native_options
from shs_core.heat_pump_protection import note_start, note_stop
from shs_core.run_priority import QUARTER_MS as QUARTER


class ImportArithmeticTests(unittest.TestCase):
    def test_measured_and_commanded_ev_demand_share_one_partition(self):
        self.assertEqual(required_import(9000, [(3000,6000),(0,2000)]), 14000)
        self.assertEqual(required_import(1000, [(0,11040),(0,4000)]), 16040)
        for cap in (None, 0, -1, float('nan'), float('inf'), True):
            with self.assertRaises(ValueError):
                import_limit(cap)


class LiveImportTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = metadata.MetadataTests.asyncSetUp

    async def test_a_curtailed_economic_off_room_resumes_its_floor_when_capacity_returns(self):
        await self.check_curtailed_room_resumes(inverter=False)

    async def test_a_curtailed_inverter_run_resumes_above_its_room_goal_when_capacity_returns(self):
        await self.check_curtailed_room_resumes(inverter=True)

    async def check_curtailed_room_resumes(self, *, inverter):
        owner, entity = 'device:room', 'climate.room' if inverter else 'switch.room'
        control_type = 'setpoint' if inverter else 'switch_schedule'
        command = {'type':'heating_schedule','heating':True} if inverter else {'type':'switch_schedule','on_seconds':0}
        options = {'rooms':{'room-a':{'temperature_entity_id':'sensor.room'}},
            'device_control_mappings':{'room':{'room_area_id':'room-a','control_type':control_type,
                'actuator_entity_ids':[entity]}}}
        self.rows[entity] = {'state':'off','attributes':{}}
        self.rows['sensor.room'] = {'state':'27' if inverter else '17','attributes':{'unit_of_measurement':'°C'}}
        def read(entity):
            row = self.rows.get(entity)
            return SimpleNamespace(state=row['state'],attributes=row['attributes']) if row else None
        physical = self.physical
        physical.observed_state = physical.actuator_state = read
        physical.inputs = SimpleNamespace(temperature_unit=lambda:'°C')
        physical.controlled_room_temperature = DeviceOperations.controlled_room_temperature.__get__(physical)
        physical.room_heat_request = DeviceOperations.room_heat_request.__get__(physical)
        physical.active_options = options
        physical.plan = {'device_models':[{'key':'room','category':'heating','control_type':control_type,
            'load_type':'inverter' if inverter else 'fixed_full_load'}], 'room_members':{'room-a':['room']}}
        physical.slot = {'start':datetime.now(timezone.utc).isoformat(),
            'device_commands':{'room':command},
            'room_targets':{'room-a':{'mode':'low-temp','target_c':18}},'room_control_targets':{'room-a':18}}
        physical.ownership.records[owner] = {'originals':{entity:'off'}}
        cap = {'owner':owner,'device':'room-device','maximum_w':0,'resume_controls':{entity:'heat' if inverter else 'on'}}
        self.source.capacity['coordination'] = {'caps':{'room-device':cap}}
        self.source.refresh_capacity = AsyncMock()
        self.source.capacity_update = AsyncMock()
        effect = {'device':'room-device','possible_w':1000}
        self.source.capacity_resume_effect = Mock(return_value=effect)
        self.source.admit_import = Mock(side_effect=ControlDeadlineError('Waiting for import headroom'))
        value = dict(device=owner,operation='apply',parameters=dict(start=physical.slot['start'],
            models=physical.plan['device_models'],commands=physical.slot['device_commands'],
            room_targets=physical.slot['room_targets'],room_control_targets=physical.slot['room_control_targets']))
        denied = await self.source.capacity_intention(value)
        self.assertTrue(denied['parameters']['heating_curtailed'])
        self.source.capacity_update.assert_awaited_once_with('intention',value)
        self.source.capacity_update.reset_mock()
        self.source.admit_import.side_effect = None
        self.assertEqual(await self.source.capacity_intention(value),value)
        self.source.capacity_update.assert_any_await('remove_cap','room-device')
        self.assertFalse(self.calls, 'resolving capacity demand cannot write equipment')

    async def test_lower_heating_target_checks_live_and_pending_settings(self):
        entity = 'climate.heater'
        self.source.report = self.rows.get
        self.rows[entity] = {'state': 'heat', 'attributes': {'temperature': 22}}
        self.assertTrue(self.source.lowers_heating_target(entity, 21))
        self.assertFalse(self.source.lowers_heating_target(entity, 23))

        self.source.capacity['devices']['device@climate.heater'] = {'effects': {
            'earlier': {'order': 1, 'controls': {entity: 20}},
            'proposed': {'order': 2, 'controls': {entity: 21}},
        }}
        self.assertFalse(self.source.lowers_heating_target(entity, 21))
        self.assertTrue(self.source.lowers_heating_target(entity, 19))
        self.rows[entity]['state'] = 'off'
        self.assertFalse(self.source.lowers_heating_target(entity, 19))

    async def test_room_heat_reserves_full_start_and_off_handover_survives_receipt_worker(self):
        self.configure_ev()
        owner, entity = 'device:room', 'climate.room'
        self.mapped_load('room', entity, 'off', 2400, 'controlling')
        self.rows[entity]['attributes'].update(min_temp=5, max_temp=35, temperature=29, hvac_modes=['off', 'heat'])
        self.rows['sensor.house']['state'] = '9000'
        self.service.import_limit_w = 10000
        self.assertEqual(self.source.describe_import(owner, entity, 'heat')['possible_w'], 2400)
        with self.assertRaisesRegex(ControlDeadlineError, 'house import capacity'):
            await self.native('denied-start', owner, entity, 'set_hvac_mode', 'heat')
        self.assertFalse(self.calls)
        self.rows['sensor.house']['state'] = '5000'
        await self.native('start', owner, entity, 'set_hvac_mode', 'heat')
        self.assertEqual(self.calls[-1], ('climate', 'set_hvac_mode', {'entity_id': entity, 'hvac_mode': 'heat'}))
        self.rows[entity]['state'] = 'heat'
        self.rows['sensor.house']['state'] = '12000'
        self.assertTrue(self.source.lowers_heating_target(entity, 21))
        await self.native('lower', owner, entity, 'set_temperature', 21)
        await self.native('release-off', owner, entity, 'set_hvac_mode', 'off')
        self.rows[entity].update(state='off')
        self.rows[entity]['attributes']['temperature'] = 21
        executor = self.physical.native_executor
        dormant = Command('release-target', 'controller', owner, 'handover', OffTemperature(entity, 'set_temperature', 29))
        await executor.execute(dormant, authorize=lambda:None, timeout=1)
        self.assertEqual(self.calls[-1], ('climate', 'set_temperature',
                         {'entity_id': entity, 'temperature': 29, 'hvac_mode': 'off'}))
        count = len(self.calls)
        await executor.execute(dormant, authorize=lambda:None, timeout=1)
        self.assertEqual(len(self.calls), count)

    def configure_ev(self):
        options = self.source.configuration.options()
        options.update(ev_charge_switch_entity='switch.ev', device_control_mappings={
            'ev': {'control_type':'variable_power', 'control_entity_id':'number.ev', 'power':'sensor.ev'}})
        options['device_modes']['$ev'] = 'controlling'
        self.source.configuration.options = lambda:deepcopy(options)
        self.source.report = self.rows.get
        self.rows['switch.ev'] = {'state':'off', 'attributes':{}}
        self.rows['number.ev'] = {'state':'16', 'attributes':{'unit_of_measurement':'A', 'min':0, 'max':16, 'step':1}}
        self.rows['sensor.ev'] = {'state':'0', 'attributes':{'unit_of_measurement':'W', 'state_class':'measurement'},
                                  'last_reported':self.rows['sensor.house']['last_reported']}
        self.physical.ownership.records['ev'] = {'options':options,
            'originals':{'switch.ev':'off', 'number.ev':'8'}, 'last_commands':{}}
        self.rows['select.mode']['state'] = 'Standby'
        self.rows['number.charge']['state'] = '0'
        self.rows['sensor.battery']['state'] = '0'
        executor = self.physical.native_executor
        executor.capacity = self.source
        executor.transport.journal.capacity = self.source
        executor.read_state = lambda entity:SimpleNamespace(**self.rows[entity])

    async def test_the_cars_charge_limit_adds_no_import_even_when_the_house_is_full(self):
        # docs/ev-charge-override.md: the override may raise and restore the
        # car's own charge limit, which draws nothing.
        self.configure_ev()
        options = self.source.options()
        options['ev_target_soc_entity'] = 'number.limit'
        self.source.configuration.options = lambda:deepcopy(options)
        self.rows['number.limit'] = {'state':'80', 'attributes':{'unit_of_measurement':'%', 'min':50, 'max':100, 'step':1}}
        self.rows['switch.ev']['state'] = 'on'
        self.rows['sensor.house']['state'] = '19000'
        self.assertIsNone(self.source.describe_import('ev', 'number.limit', 90))
        self.source.check_command(Command('limit', 'controller', 'ev', 'plan',
                                          NativeAction('number.limit', 'set_value', 90)))

    async def test_a_stopped_car_reporting_its_last_current_above_the_new_maximum_is_not_a_fault(self):
        # 20 November 2026: after a charge at 16 A the Tesla lowered its
        # allowed maximum to 5 A and still reported 16 A; the charger faulted.
        self.configure_ev()
        self.rows['number.ev'] = {'state':'16', 'attributes':{'unit_of_measurement':'A', 'min':0, 'max':5, 'step':1}}
        effect = self.source.describe_import('ev', 'switch.ev', 'on')
        self.assertEqual(effect['controls']['number.ev'], 16.0)

    async def test_car_cannot_start_when_house_load_leaves_insufficient_capacity(self):
        self.configure_ev()
        self.rows['sensor.house']['state'] = '9000'
        with self.assertRaisesRegex(ControlDeadlineError, 'house import capacity'):
            self.source.external_ready('ev', entity='switch.ev', value='on')

    def charging_car_at_minimum(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        self.rows['sensor.house']['state'] = '9000'
        self.rows['switch.ev']['state'] = 'on'
        self.rows['number.ev']['state'] = '5'
        self.rows['sensor.ev']['state'] = '3450'

    def discharging(self, watts, *, mode='Maximum Self Consumption', ceiling_kw='4'):
        self.rows['select.mode']['state'] = mode
        self.rows['number.discharge']['state'] = ceiling_kw
        self.rows['sensor.battery']['state'] = str(-watts)

    async def test_measured_battery_discharge_is_credited_as_the_plan_expects(self):
        # Capture, 17 October 2026: the selected plan raised the car to 16 A
        # while the battery discharged to keep import under the 15 kW limit.
        # Gross demand alone exceeds it; the discharge credit admits the plan.
        self.charging_car_at_minimum()
        effect = self.source.describe_import('ev', 'number.ev', 16.0)
        self.assertEqual(self.source.import_required(effect=effect), 16590)
        self.discharging(3000)
        self.assertEqual(self.source.discharge_credit(), self.conversion.discharge.output(3000))
        self.assertTrue(self.source.external_ready('ev', entity='number.ev', value=16.0))
        await self.native('ev-full', 'ev', 'number.ev', 'set_value', 16)
        self.assertEqual(len(self.calls), 1)

    async def test_discharge_credit_never_exceeds_the_native_discharge_ceiling(self):
        self.charging_car_at_minimum()
        self.discharging(3000, ceiling_kw='1')
        credit = self.conversion.discharge.output(1000)
        self.assertEqual(self.source.discharge_credit(), credit)
        with self.assertRaisesRegex(ControlDeadlineError, f'after {credit:.0f} W battery discharge'):
            await self.native('ev-full', 'ev', 'number.ev', 'set_value', 16)
        self.assertFalse(self.calls)

    async def test_only_a_controlled_discharging_battery_earns_credit(self):
        self.charging_car_at_minimum()
        for mode in ('Standby', 'Command Charging (PV First)'):
            with self.subTest(mode=mode):
                self.discharging(3000, mode=mode)
                self.assertEqual(self.source.discharge_credit(), 0)
        self.discharging(-500)
        self.assertEqual(self.source.discharge_credit(), 0)
        self.discharging(3000)
        options = self.source.configuration.options()
        options['device_modes']['$battery'] = 'monitoring'
        self.source.configuration.options = lambda:deepcopy(options)
        self.assertEqual(self.source.discharge_credit(), 0)
        with self.assertRaisesRegex(ControlDeadlineError, 'house import capacity'):
            self.source.external_ready('ev', entity='number.ev', value=16.0)

    def cover(self, **changes):
        from shs_core.battery_mode import read_cover_offer
        # Peak-shave instruction: base supplied, the car's meter excluded.
        self.service.battery_cover = read_cover_offer({'import_target_w':15000, 'discharge_ac_max_w':9600,
            'include_base':True, 'meters':['sensor.ev'], 'valid_until_ms':2**53-1, **changes})
        self.service.battery_cover_authority = (self.service.context(), self.grant)

    async def test_battery_verification_and_reentry_invalidate_promised_discharge(self):
        self.charging_car_at_minimum()
        self.discharging(0)
        self.cover()
        effect = self.source.describe_import('ev', 'number.ev', 16.0)
        self.source.admit_import(effect)
        options = self.source.options()
        self.source.configuration.options = lambda:deepcopy(options)
        options['device_modes']['$battery'] = 'control_verification'
        self.service.invalidate_configuration()
        options['device_modes']['$battery'] = 'controlling'
        self.service.configuration_pending = False
        with self.assertRaisesRegex(ControlDeadlineError, 'house import capacity'):
            self.source.admit_import(effect)

    async def test_ev_handover_uses_import_budget_with_battery_in_verification(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        self.rows['sensor.house']['state'] = '4000'
        self.rows['number.ev']['state'] = '8'
        self.rows['select.mode']['state'] = 'Command Charging (PV First)'
        self.rows['number.charge']['state'] = '3'
        self.rows['sensor.battery']['state'] = '3000'
        options = self.source.options()
        self.source.configuration.options = lambda:deepcopy(options)
        options['device_modes']['$battery'] = 'control_verification'
        self.assertTrue(self.source.external_ready('ev', entity='switch.ev', value='on'))
        self.rows['number.charge']['state'] = 'unavailable'
        self.assertTrue(self.source.external_ready('ev', entity='switch.ev', value='on'))
        self.rows['sensor.house']['state'] = '9000'
        with self.assertRaisesRegex(ControlDeadlineError, 'house import capacity'):
            self.source.external_ready('ev', entity='switch.ev', value='on')

    async def test_peak_shave_promise_admits_the_increase_it_will_cover(self):
        # Capture, 17 October 2026 (evening): nothing discharges below the
        # target, so measured discharge alone could never admit the car's 16 A.
        self.charging_car_at_minimum()
        options = native_options(self.source.options())
        self.source.configuration.options = lambda:deepcopy(options)
        self.discharging(0)
        self.cover()
        self.assertTrue(self.source.external_ready('ev', entity='number.ev', value=16.0))
        await self.native('ev-full', 'ev', 'number.ev', 'set_value', 16)
        self.assertEqual(len(self.calls), 1)

    async def test_solar_reading_gap_only_withdraws_promised_discharge(self):
        self.charging_car_at_minimum()
        options = native_options(self.source.options())
        self.source.configuration.options = lambda:deepcopy(options)
        self.cover()
        effect = self.source.describe_import('ev', 'number.ev', 16.0)
        pv = self.rows[options['solar_production_power_entity']]
        original = pv['state']
        self.discharging(1000)
        for state in ('unavailable', 'invalid'):
            with self.subTest(state=state):
                pv['state'] = state
                self.assertEqual(self.source.discharge_credit(effect, 16590), self.conversion.discharge.output(1000))
                with self.assertRaisesRegex(ControlDeadlineError, 'house import capacity'):
                    self.source.admit_import(effect)
        self.discharging(3000)
        self.source.admit_import(effect)
        self.discharging(1000)
        pv['state'] = original
        self.source.admit_import(effect)

    async def test_prepared_reservation_is_not_yet_causal_but_final_check_reads_live_house(self):
        self.charging_car_at_minimum()
        self.discharging(0)
        self.cover()
        prepare = self.journal.prepare_command
        def changed_house(command,effect=None):
            result = prepare(command,effect)
            self.rows['sensor.house']['state'] = '14000'
            return result
        self.journal.prepare_command = changed_house
        with self.assertRaises(ControlDeadlineError):
            await self.native('synthetic-house-change','ev','number.ev','set_value',16)
        self.assertEqual(self.calls,[])

    async def test_promise_lapses_without_an_offer_validity_or_discharge_setting(self):
        self.charging_car_at_minimum()
        for case in ('none', 'expired', 'standby', 'outside_scope'):
            with self.subTest(case=case):
                self.discharging(0, mode='Standby' if case == 'standby' else 'Maximum Self Consumption')
                if case == 'none':
                    self.service.battery_cover = None
                else:
                    self.cover(**{'expired':{'valid_until_ms':0}, 'standby':{},
                                  'outside_scope':{'include_base':False, 'meters':['sensor.ev']}}[case])
                if case == 'outside_scope':
                    # Only the car is eligible, at 3.45 kW measured: enough.
                    # Shrink it below the 1.59 kW the increase needs.
                    self.rows['sensor.ev']['state'] = '1000'
                with self.assertRaisesRegex(ControlDeadlineError, 'house import capacity'):
                    self.source.external_ready('ev', entity='number.ev', value=16.0)
                self.rows['sensor.ev']['state'] = '3450'
        self.assertFalse(self.calls)

    async def test_app_disconnect_withdraws_the_promise(self):
        self.charging_car_at_minimum()
        self.cover()
        self.service.revoke()
        self.assertIsNone(self.service.battery_cover)

    async def test_pending_battery_stop_withdraws_credit_before_register_and_meter_respond(self):
        self.charging_car_at_minimum()
        self.discharging(3000)
        await self.native('battery-stop', 'battery', 'number.discharge', 'set_value', 0)
        self.assertEqual(len(self.calls), 1)
        # The register still reads 4 kW and the meter still shows discharge.
        self.assertEqual(self.source.discharge_credit(), 0)
        with self.assertRaisesRegex(ControlDeadlineError, 'house import capacity'):
            await self.native('ev-full', 'ev', 'number.ev', 'set_value', 16)
        self.assertEqual(len(self.calls), 1)

    async def native(self, identity, device, entity, service, value=None):
        await self.physical.native_executor.execute(
            Command(identity, 'controller', device, 'plan', NativeAction(entity,service,value)),
            authorize=lambda:None, timeout=1)

    async def test_accepted_ev_start_reserves_capacity_before_meters_respond(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        await self.native('ev-start', 'ev', 'switch.ev', 'turn_on')
        # Desired ownership can change without sending a command (stale native
        # equality). It must never erase the independent accepted demand.
        self.physical.ownership.records['ev']['last_commands'] = {'switch.ev':'off', 'number.ev':6}
        self.rows['number.ev']['state'] = '6'
        self.assertEqual(self.source.import_required(), 12040)
        self.rows['select.mode']['state'] = 'Command Charging (PV First)'
        with self.assertRaisesRegex(ControlDeadlineError, 'house import capacity'):
            await self.native('battery-increase', 'battery', 'number.charge', 'set_value', 4)
        self.assertEqual(len(self.calls), 1)

    async def test_pending_battery_charge_reserves_capacity_while_register_and_power_lag(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        self.rows['select.mode']['state'] = 'Command Charging (PV First)'
        await self.native('battery-start', 'battery', 'number.charge', 'set_value', 4)
        self.assertEqual(self.rows['number.charge']['state'], '0')
        self.assertEqual(self.rows['sensor.battery']['state'], '0')
        with self.assertRaisesRegex(ControlDeadlineError, 'house import capacity'):
            await self.native('ev-start', 'ev', 'switch.ev', 'turn_on')
        self.assertEqual(len(self.calls), 1)

    async def test_battery_reduction_remains_possible_when_house_is_over_limit(self):
        self.configure_ev()
        self.rows['sensor.house']['state'] = '20000'
        self.rows['select.mode']['state'] = 'Command Charging (PV First)'
        self.rows['number.charge']['state'] = '4'
        await self.native('battery-relief', 'battery', 'number.charge', 'set_value', 0)
        self.assertEqual(len(self.calls), 1)

    async def test_adapted_solar_backed_charge_passes_the_unchanged_native_guard(self):
        from test_plan_execution import opening_account
        from shs_core.plan_execution import LiveState, assess_execution

        self.configure_ev()
        self.service.import_limit_w = 15000
        self.rows['sensor.house']['state'] = '13000'
        self.rows['sensor.pv']['state'] = '4000'
        self.rows['select.mode']['state'] = 'Command Charging (PV First)'
        live = LiveState(0, 5000000, 13000, 4000, 13000, 4000, 4000, 15000, 10000)
        assessment = assess_execution(opening_account(), live, self.conversion)
        self.assertEqual(assessment.reason, 'import_headroom_reduced')
        self.assertGreater(assessment.charge_dc_w, 0)
        self.assertLess(assessment.charge_dc_w, assessment.nominal_charge_dc_w)
        with self.assertRaises(ControlDeadlineError):
            await self.native('oversized-charge', 'battery', 'number.charge', 'set_value',
                              assessment.nominal_charge_dc_w / 1000)
        self.assertFalse(self.calls)
        await self.native('adapted-charge', 'battery', 'number.charge', 'set_value',
                          assessment.charge_dc_w / 1000)
        self.assertEqual(len(self.calls), 1)

        # Another load changing after sizing must still fail the final check.
        self.rows['sensor.house']['state'] = '14000'
        with self.assertRaises(ControlDeadlineError):
            await self.native('changed-capacity', 'battery', 'number.charge', 'set_value',
                              assessment.charge_dc_w / 1000)
        self.assertEqual(len(self.calls), 1)

    async def test_battery_capacity_includes_pending_ev_but_excludes_its_own_envelope(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        await self.native('ev-start', 'ev', 'switch.ev', 'turn_on')
        self.rows['select.mode']['state'] = 'Command Charging (PV First)'
        before = await self.source.request('battery_capacity', {})
        self.assertEqual(before, {'external_import_w': 12040, 'import_limit_w': 15000, 'native_load_bounds':{'sensor.ev':11040}, 'observed_house_w':1000, 'grid_charge_hold':False})
        await self.native('battery-start', 'battery', 'number.charge', 'set_value', 1)
        self.assertGreater(self.source.import_required(), before['external_import_w'])
        self.assertEqual(await self.source.request('battery_capacity', {}), before)

    async def test_unavailable_meter_keeps_the_reviewed_partition_without_blocking_battery(self):
        self.charging_car_at_minimum()
        self.rows['sensor.ev']['state'] = 'unavailable'
        self.assertEqual(self.source.import_required(), 12450)
        view = await self.source.request('battery_capacity', {})
        self.assertEqual(view['external_import_w'], 12450)
        self.assertEqual(view['native_load_bounds'], {'sensor.ev': 3450})

    async def test_unavailable_switch_keeps_its_reviewed_bound(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        self.mapped_load('room', 'switch.room', 'unavailable', 2500, 'controlling')
        self.assertEqual((await self.source.request('battery_capacity', {}))['external_import_w'], 3500)

    async def test_unavailable_promise_meter_keeps_independent_measured_credit(self):
        self.charging_car_at_minimum()
        self.discharging(2500)
        measured = self.source.discharge_credit()
        self.cover()
        self.rows['sensor.ev']['state'] = 'unavailable'
        self.assertEqual(self.source.discharge_credit(import_after_w=18000), measured)

    async def test_waiting_start_reserves_its_own_bound_and_expires_with_its_slot(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        self.mapped_load('room', 'switch.room', 'off', 2400, 'controlling')
        self.rows['select.mode']['state'] = 'Command Charging (PV First)'
        self.rows['number.charge']['state'] = '2'
        now = datetime.now(timezone.utc)
        intent = DeviceIntent('synthetic-start', 'device:room', 'apply', 1, 1, {'start':now.isoformat()}, False)
        self.assertFalse(self.source.external_ready(intent.device, entity='switch.room', value='on'))
        self.assertTrue(self.source.claim_import(intent, 'switch.room', 'on'))
        self.assertTrue(self.source.claim_import(intent, 'switch.room', 'on'))
        view = await self.source.request('battery_capacity', {})
        self.assertEqual(view['external_import_w'], 3400)
        self.assertFalse(view['grid_charge_hold'])
        await self.native('raise-charge-before-start', 'battery', 'number.charge', 'set_value', 3)
        self.assertEqual(len(self.calls), 1)
        self.source.import_claims[intent.device]['end'] = now - timedelta(seconds=1)
        view = await self.source.request('battery_capacity', {})
        self.assertEqual(view['external_import_w'], 1000)
        self.assertFalse(view['grid_charge_hold'])

    async def test_impossible_or_unbounded_start_cannot_claim_battery_capacity(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        self.mapped_load('room', 'switch.room', 'off', 2400, 'controlling')
        self.rows['sensor.house']['state'] = '14000'
        intent = DeviceIntent('synthetic-start', 'device:room', 'apply', 1, 1,
                              {'start':datetime.now(timezone.utc).isoformat()}, False)
        self.assertFalse(self.source.claim_import(intent, 'switch.room', 'on'))
        del self.source.power_peaks['sensor.room_power']
        with self.assertRaisesRegex(ValueError, 'power'):
            self.source.claim_import(intent, 'switch.room', 'on')
        self.assertFalse(self.source.current_import_claims())

    async def test_waiting_thermostat_reserves_watts_without_holding_all_charge(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        self.rows['sensor.house']['state'] = '9000'
        self.mapped_load('room', 'climate.room', 'heat', 3000, 'controlling')
        self.rows['select.mode']['state'] = 'Command Charging (PV First)'
        self.rows['number.charge']['state'] = '4'
        owner = 'device:room'
        intent = DeviceIntent('synthetic-thermostat', owner, 'apply', 1, 1,
                              {'start':datetime.now(timezone.utc).isoformat()}, False)
        with self.assertRaisesRegex(ControlDeadlineError, 'house import capacity'):
            self.source.external_ready(owner, entity='climate.room', value=23.0,
                                       require_battery_release=False)
        self.assertTrue(self.source.claim_import(intent, 'climate.room', 23.0))
        view = await self.source.request('battery_capacity', {})
        self.assertEqual(view['external_import_w'], 12000)
        self.assertEqual(view['import_limit_w'], 15000)
        self.assertFalse(view['grid_charge_hold'])

        self.rows['number.charge']['state'] = '1'
        await self.native('charge-with-room', 'battery', 'number.charge', 'set_value', 2)
        with self.assertRaisesRegex(ControlDeadlineError, 'house import capacity'):
            await self.native('charge-over-room', 'battery', 'number.charge', 'set_value', 4)
        self.assertEqual(len(self.calls), 1)

    async def test_missing_import_policy_is_pending_and_never_sends_an_increase(self):
        self.configure_ev()
        self.service.import_limit_w = None
        with self.assertRaisesRegex(AdmissionPending, 'current website house import limit'):
            await self.source.request('battery_capacity', {})
        with self.assertRaisesRegex(AdmissionPending, 'current website house import limit'):
            self.source.external_ready('ev', entity='switch.ev', value='on')
        self.assertEqual(self.calls, [])
        self.service.import_limit_w = 15000
        self.assertTrue(self.source.external_ready('ev', entity='switch.ev', value='on'))

    async def test_car_uses_whole_steps_of_spare_budget_only_while_charging(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        options = self.source.options()
        options['grid_power_entity'] = 'sensor.grid'
        self.source.configuration.options = lambda:deepcopy(options)
        self.rows['sensor.house']['state'] = '9900'
        self.rows['sensor.grid'] = {**self.rows['sensor.house'], 'state': '9900'}
        self.rows['sensor.ev']['state'] = '6900'
        self.rows['number.ev']['state'] = '10'
        def choose(maximum=16):
            return self.source.ev_spare_current('number.ev', 'switch.ev', 10, maximum, 6000)

        self.assertEqual(choose(), 10)
        self.rows['switch.ev']['state'] = 'on'
        self.assertEqual(choose(), 14)
        self.assertEqual(choose(maximum=13), 13)
        self.rows['sensor.grid']['state'] = '14100'
        self.assertEqual(choose(), 11)
        self.rows['sensor.house']['state'] = '12700'
        self.assertEqual(choose(), 10)
        self.rows['sensor.ev']['state'] = 'unavailable'
        with self.assertRaises(ControlObservationError):
            choose()
        self.assertEqual(self.source.capacity.get('coordination', {}).get('caps', {}), {})

    def active_ev(self, *, house=15500, grid=15500, ev=6900, current=10):
        self.configure_ev()
        self.service.import_limit_w = 15000
        options = self.source.options()
        options['grid_power_entity'] = 'sensor.grid'
        self.source.configuration.options = lambda:deepcopy(options)
        self.rows['switch.ev']['state'] = 'on'
        self.rows['number.ev']['state'] = str(current)
        self.rows['sensor.ev']['state'] = str(ev)
        self.rows['sensor.house']['state'] = str(house)
        self.rows['sensor.grid'] = {**self.rows['sensor.house'], 'state':str(grid)}

    async def test_active_ev_backoff_is_partial_stable_and_recovers(self):
        self.active_ev()
        async def choose():
            return await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5)
        self.assertEqual(await choose(), 9)
        self.rows['number.ev']['state'] = '9'
        self.assertEqual(await choose(), 9, 'Lagging power must not ratchet down again')
        self.rows['sensor.ev']['state'] = '6210'
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '14810'
        self.assertEqual(await choose(), 9, 'Settled measurements must not bounce back up')
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '13810'
        self.assertEqual(await choose(), 10)
        self.assertEqual(self.source.capacity.get('coordination', {}).get('caps', {}), {})

    async def test_ev_backoff_respects_steps_zero_budget_and_existing_cap(self):
        self.active_ev(grid=15001, house=15001)
        self.rows['number.ev']['attributes']['step'] = 2
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 8)
        identity = self.source.describe_import('ev', 'switch.ev', 'on')['device']
        self.source.capacity['coordination'] = {'caps':{identity:{'maximum_w':6900}}}
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '19000'
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 0)

    async def test_gross_capacity_keeps_battery_draw_without_an_additional_grid_meter(self):
        self.active_ev(grid=15000, house=15000)
        options = self.source.options()
        options.pop('grid_power_entity')
        self.source.configuration.options = lambda:deepcopy(options)
        self.rows['select.mode']['state'] = 'Command Charging (PV First)'
        self.rows['number.charge']['state'] = '2'
        self.rows['sensor.battery']['state'] = '2000'
        # Gross house is not substituted for grid. This held battery still
        # consumes capacity even when no extra grid correction is configured.
        self.assertLess(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 10)

    async def test_ev_holds_on_missing_measured_inputs_then_resumes(self):
        self.active_ev(current=14, ev=9660, house=12660, grid=12660)
        for entity in ('sensor.house', 'sensor.grid', 'sensor.ev'):
            previous = self.rows[entity]['state']
            self.rows[entity]['state'] = 'unavailable'
            with self.subTest(entity=entity), self.assertRaises(ControlObservationError) as failure:
                await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5)
            self.assertTrue(failure.exception.unavailable)
            self.rows[entity]['state'] = previous
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 10)

    async def test_relay_and_thermostat_mode_claim_only_partial_battery_relief(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        self.rows['sensor.house']['state'] = '9000'
        self.rows['select.mode']['state'] = 'Command Charging (PV First)'
        self.rows['number.charge']['state'] = '4'
        for entity, value in (('switch.room', 'on'), ('climate.room', 'heat')):
            with self.subTest(entity=entity):
                self.mapped_load('room', entity, 'off', 2400, 'controlling')
                intent = DeviceIntent('start', 'device:room', 'apply', 1, 1,
                    {'start':datetime.now(timezone.utc).isoformat()}, False)
                self.assertTrue(self.source.claim_import(intent, entity, value))
                capacity = await self.source.request('battery_capacity', {})
                self.assertEqual(capacity['external_import_w'], 11400)
                self.assertFalse(capacity['grid_charge_hold'])
                self.source.clear_import_claim('device:room')

    async def test_ordinary_ev_registers_power_wakes_even_when_reduced(self):
        self.active_ev()
        owner = SimpleNamespace(capacity=self.source, active_options=self.source.options(), observed_state=Mock())
        current = await DeviceGateway.ev_import_current(owner, 'number.ev', 'switch.ev', 10, 5,
            maximum=16, spare_house_w=None)
        self.assertEqual(current, 9)
        reads = {call.args[0] for call in owner.observed_state.call_args_list}
        self.assertTrue({'sensor.house', 'sensor.grid', 'sensor.ev', 'sensor.battery'} <= reads)

    async def test_unknown_battery_eligibility_preserves_only_previously_issued_ev_boost(self):
        self.active_ev(current=14, ev=9660, house=11660, grid=11660)
        owner = SimpleNamespace(capacity=self.source, active_options=self.source.options(), observed_state=Mock())
        async def choose():
            return await DeviceGateway.ev_import_current(owner, 'number.ev', 'switch.ev', 10, 5,
                maximum=16, spare_house_w=6000, hold_spare_increase=True)
        self.assertEqual(await choose(), 14)
        self.rows['number.ev']['state'] = '10'
        self.rows['sensor.ev']['state'] = '6900'
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '8900'
        effect = self.source.describe_import('ev', 'number.ev', 14.0)
        prepare_capacity(self.source.capacity, 'boost', effect, 1)
        self.assertEqual(await choose(), 10, 'An unissued proposal cannot grant an optional increase')
        dispatch_capacity(self.source.capacity, 'boost', 2)
        self.assertEqual(await choose(), 14, 'Native readback may lag the already dispatched boost')
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '15500'
        self.assertEqual(await choose(), 9, 'Optional uncertainty must not block measured backoff')
        self.rows['sensor.grid']['state'] = 'unavailable'
        with self.assertRaises(ControlObservationError):
            await choose()

    async def test_ev_boost_backs_off_one_step_without_collapsing_to_nominal(self):
        for hold in (False, True):
            with self.subTest(hold_increase=hold):
                self.active_ev(current=14, ev=9660, house=15500, grid=15500)
                owner = SimpleNamespace(capacity=self.source, active_options=self.source.options(), observed_state=Mock())
                async def choose():
                    return await DeviceGateway.ev_import_current(owner, 'number.ev', 'switch.ev', 10, 5,
                        maximum=16, spare_house_w=9000, hold_spare_increase=hold)
                self.assertEqual(await choose(), 13)
                self.rows['number.ev']['state'] = '13'
                self.assertEqual(await choose(), 13, 'Lagging power still requires only one reduction')
                self.rows['sensor.ev']['state'] = '8970'
                self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '14810'
                self.assertEqual(await choose(), 13)
                self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '13810'
                self.assertEqual(await choose(), 13 if hold else 14)

    # ---- Live run priority (user requirement, 10 November 2026) ----

    def executable_ev(self, run=None):
        """A charging car whose own executor could act on a shared decision."""
        self.active_ev(house=15400, grid=15400)
        options = self.source.options()
        options.update(ev_connected_entity='binary_sensor.ev', ev_soc_entity='sensor.ev_soc',
            ev_target_soc_entity='sensor.ev_target')
        options['device_control_mappings']['ev']['minimum_value'] = 5
        self.source.configuration.options = lambda:deepcopy(options)
        for entity, state, attrs in (
            ('binary_sensor.ev', 'on', {}), ('sensor.ev_soc', '30', {'unit_of_measurement':'%'}),
            ('sensor.ev_target', '80', {'unit_of_measurement':'%'})):
            self.rows[entity] = {'state':state, 'attributes':attrs}
        def read(entity):
            row = self.rows.get(entity)
            return checked_state(SimpleNamespace(state=row['state'], attributes=row['attributes']) if row else None, entity)
        self.physical.state = self.physical.actuator_state = read
        self.physical.fraction = lambda entity:DeviceOperations.fraction(self.physical, entity)
        self.service.authorize_device = Mock()
        value = dict(request_id='ev-live', device='ev', operation='apply', configuration_revision=1,
            policy_revision=1, headroom_reserved=False, parameters=dict(
                start=datetime.now(timezone.utc).isoformat(), current_a=10, minimum_a=5, maximum_a=16, models=[],
                **({'run':run} if run else {})))
        self.source.capacity.setdefault('coordination', {}).setdefault('intents', {})['ev'] = value
        return value

    def scheduled_room(self, *, temperature, floor_c=19.0, measured_w=1000, action='heating'):
        """A metered room thermostat with a scheduled target and its whole-run summary."""
        self.mapped_load('room', 'climate.room', 'heat', 2000, 'controlling', measured_w)
        self.rows['climate.room']['attributes'].update(current_temperature=temperature, hvac_action=action)
        now = self.now_ms()
        run = {'kind':'heat', 'floor':[[now-QUARTER, now+8*QUARTER, floor_c]], 'warm_c_per_h':2.0, 'cool_c_per_h':0.5}
        value = dict(request_id='room-live', device='device:room', operation='apply', configuration_revision=1,
            policy_revision=1, headroom_reserved=False, parameters=dict(
                start=datetime.now(timezone.utc).isoformat(), models=[], run=run, commands={'room':{
                    'type':'setpoint', 'target_c':22, 'room_target_c':22, 'minimum_c':5, 'maximum_c':35}}))
        self.source.capacity.setdefault('coordination', {}).setdefault('intents', {})['device:room'] = value
        self.service.authorize_device = Mock()

    async def test_boolean_room_heat_participates_in_shared_live_priority(self):
        self.scheduled_room(temperature=19.5, action='idle', measured_w=0)
        self.source.report = self.rows.get
        value = self.source.capacity['coordination']['intents']['device:room']
        value['parameters']['commands']['room'] = {'type':'heating_schedule', 'heating':True}
        candidate = self.source._heat_candidate('device:room', value, self.source.options(), self.now_ms())
        self.assertIsNotNone(candidate)
        candidates = self.source.heat_candidates(self.now_ms())
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]['owner'], 'device:room')
        self.assertGreater(candidates[0]['want_w'], 0)
        value['parameters']['commands']['room']['heating'] = False
        self.assertEqual(self.source.heat_candidates(self.now_ms()), [])

    @staticmethod
    def now_ms():
        return int(datetime.now(timezone.utc).timestamp() * 1000)

    def car_run(self, *, hours, planned_w=6900, maximum_w=11040, spare_w=0):
        now = self.now_ms()
        return {'kind':'charge', 'id':'plan:ev',
                'windows':[[now-QUARTER, now+int(hours*3_600_000), planned_w, maximum_w, spare_w]]}

    def charge_override(self, *, slack_h, current=10, started_at=None):
        """A manual charge override as execute_ev last sized it (docs/ev-charge-override.md)."""
        from shs_core.ev_charge_override import EvChargeOverride, URGENT_SLACK_H
        store = EvChargeOverride(SimpleNamespace(), lambda: None)
        started_at = started_at or datetime.now(timezone.utc).isoformat()
        store.value['active'] = dict(target_soc=90, deadline=None, started_at=started_at,
                                     saved_limit=None, raised_limit=None)
        store.live = dict(current_a=current, slack_h=slack_h, urgent=slack_h <= URGENT_SLACK_H,
                          started_at=started_at)
        self.service.ev_override = store
        return store

    async def test_an_override_needing_full_power_comes_before_scheduled_heat(self):
        from shs_core.ev_charge_override import URGENT_SLACK_H
        # Without the override this car would yield one step to the room.
        self.executable_ev(self.car_run(hours=2, spare_w=4000))
        self.scheduled_room(temperature=19.1)
        self.charge_override(slack_h=URGENT_SLACK_H)
        self.assertTrue(self.source.scheduled_heat_shed('device:room'), 'The heater yields to the car')
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 10)

    async def test_a_long_override_slows_down_before_cutting_heat(self):
        self.executable_ev(self.car_run(hours=2, spare_w=4000))
        self.scheduled_room(temperature=19.1)
        self.charge_override(slack_h=7.0)
        self.assertFalse(self.source.scheduled_heat_shed('device:room'))
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 9,
                         'The car takes the step down and catches up later')

    async def test_an_override_counts_even_when_the_plan_has_no_charging_now(self):
        from shs_core.ev_charge_override import URGENT_SLACK_H
        ev = self.executable_ev(self.car_run(hours=2))
        ev['parameters']['current_a'] = 0
        now = self.now_ms()
        self.assertIsNone(self.source.ev_candidate(now))
        self.charge_override(slack_h=URGENT_SLACK_H, current=16)
        candidate = self.source.ev_candidate(now)
        self.assertEqual(candidate['want_w'], 16 * 690)
        self.assertEqual(candidate['slack_h'], URGENT_SLACK_H)

    async def test_an_urgent_override_claims_its_share_before_the_car_starts(self):
        from shs_core.ev_charge_override import URGENT_SLACK_H
        self.executable_ev(self.car_run(hours=2))
        self.rows['switch.ev']['state'] = 'off'
        now = self.now_ms()
        self.charge_override(slack_h=5.0)
        self.assertIsNone(self.source.ev_candidate(now), 'A patient override waits for capacity')
        self.charge_override(slack_h=URGENT_SLACK_H)
        self.assertIsNotNone(self.source.ev_candidate(now))

    async def test_waiting_pool_start_reclaims_optional_ev_current(self):
        ev = self.executable_ev(self.car_run(hours=2, planned_w=3450))
        ev['parameters']['current_a'] = 5
        self.mapped_load('pool', 'switch.pool', 'off', 6000, 'controlling')
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '11800'
        intent = DeviceIntent('pool-live', 'pool', 'apply', 1, 1,
                              {'start':ev['parameters']['start']}, False)

        def pool_ready():
            return self.source.external_ready('pool', entity='switch.pool', value='on', require_battery_release=False)

        self.assertEqual(self.source.ev_spare_current('number.ev', 'switch.ev', 5, 16, 15000), 14)
        with self.assertRaises(ControlDeadlineError):
            pool_ready()
        self.assertTrue(self.source.claim_import(intent, 'switch.pool', 'on'))
        self.assertEqual(self.source.ev_spare_current('number.ev', 'switch.ev', 5, 16, 15000), 5)
        with self.assertRaises(ControlDeadlineError):
            pool_ready()

        self.rows['number.ev']['state'] = '5'
        with self.assertRaises(ControlDeadlineError):
            pool_ready()
        self.rows['sensor.ev']['state'] = '3450'
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '8350'
        self.assertTrue(pool_ready())

    async def test_waiting_pool_cannot_claim_scheduled_ev_current(self):
        ev = self.executable_ev()
        ev['parameters']['current_a'] = 5
        self.mapped_load('pool', 'switch.pool', 'off', 6000, 'controlling')
        intent = DeviceIntent('pool-live', 'pool', 'apply', 1, 1,
                              {'start':ev['parameters']['start']}, False)
        self.assertFalse(self.source.claim_import(intent, 'switch.pool', 'on'))

    async def test_overload_takes_from_the_warm_room_when_charging_is_about_to_miss_its_target(self):
        # 15.4 kW against 15 kW. The car has no capacity left in its window;
        # the room is 2.5 °C above its comfort floor, heating towards 22 °C.
        self.executable_ev(self.car_run(hours=.5))
        self.scheduled_room(temperature=21.5)
        self.assertTrue(self.source.scheduled_heat_shed('device:room'))
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 10)
        decision = self.source.priority_last
        self.assertLess(decision['slack_h']['ev'], decision['slack_h']['device:room'])
        # The pause frees capacity only once the meter shows the draw gone.
        self.rows['climate.room']['attributes']['hvac_action'] = 'idle'
        self.rows['sensor.room_power']['state'] = '0'
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '14400'
        self.physical.ownership.records['device:room'] = {'options':self.source.options(),
            'originals':{'climate.room':22}, 'heating_pause':{'entity':'climate.room', 'target_c':22}}
        self.assertTrue(self.source.scheduled_heat_shed('device:room'), 'The room waits: 600 W cannot start it')
        # As capacity returns the same calculation restores the room.
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '12900'
        self.assertFalse(self.source.scheduled_heat_shed('device:room'))
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 10)

    async def test_overload_takes_from_the_charger_when_the_room_is_at_its_comfort_limit(self):
        # The same overload. The room is 0.1 °C above its floor; the car has
        # two more authorised hours with unused capacity to recover in.
        self.executable_ev(self.car_run(hours=2, spare_w=4000))
        self.scheduled_room(temperature=19.1)
        self.assertFalse(self.source.scheduled_heat_shed('device:room'))
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 9,
                         'The smallest supported step that clears 400 W')
        decision = self.source.priority_last
        self.assertGreater(decision['slack_h']['ev'], decision['slack_h']['device:room'])
        self.rows['number.ev']['state'] = '9'
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 9,
                         'A command in flight needs no second adjustment')
        self.rows['sensor.ev']['state'] = '6210'
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '14710'
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 9)
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '13900'
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 10)
        self.assertFalse(self.source.scheduled_heat_shed('device:room'))

    async def test_an_upcoming_comfort_floor_can_change_who_yields(self):
        self.executable_ev(self.car_run(hours=.5))
        self.scheduled_room(temperature=21.5)
        self.assertTrue(self.source.scheduled_heat_shed('device:room'))
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 10)

        intent = self.source.capacity['coordination']['intents']['device:room']
        run = intent['parameters']['run']
        start, end, floor_c = run['floor'][0]
        next_quarter = self.now_ms() + QUARTER
        run['floor'] = [[start, next_quarter, floor_c], [next_quarter, end, 22.5]]
        self.assertFalse(self.source.scheduled_heat_shed('device:room'))
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 9)

    async def test_effectively_equal_impact_keeps_the_current_allocation(self):
        self.executable_ev(self.car_run(hours=2, spare_w=4000))
        self.scheduled_room(temperature=19.1)
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 9)
        car = self.source.priority_last['slack_h']['ev']
        # The room now has marginally more slack than the trimmed car.
        self.rows['climate.room']['attributes']['current_temperature'] = 19 + (car + .05) * .5 * 1.25
        self.assertFalse(self.source.scheduled_heat_shed('device:room'), 'No switch for a negligible difference')
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 9)
        self.rows['climate.room']['attributes']['current_temperature'] = 22
        self.assertTrue(self.source.scheduled_heat_shed('device:room'), 'A clear difference moves the reduction')

    async def test_shortfall_carried_across_quarters_changes_priority_and_requests_a_replan(self):
        run = self.car_run(hours=1, spare_w=2000)
        self.executable_ev(run)
        self.scheduled_room(temperature=19.1)
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 9)
        self.assertFalse(self.source.priority_must_move('ev'), 'The run still fits its authorised window')
        # Repeated reductions over several quarters: four minutes lost, four times.
        for _ in range(4):
            row = self.source.run_progress['ev']
            self.source.run_progress['ev'] = {**row, 'at_ms':row['at_ms']-240_000, 'measured_w':0}
            self.source.priority_pass()
        self.assertAlmostEqual(self.source.run_progress['ev']['shortfall_wh'], 1840, delta=2)
        self.assertTrue(self.source.scheduled_heat_shed('device:room'), 'The car is now the more pressing run')
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 10)
        # More is lost than the remaining window can make up: the work must move.
        row = self.source.run_progress['ev']
        self.source.run_progress['ev'] = {**row, 'shortfall_wh':2500}
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '16200'
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 9)
        condition = self.source.priority_condition('ev', {'requested_current_a':9})
        self.assertEqual(condition, {'status':'capacity_limited', 'cause':'house_import_capacity', 'maximum_current_a':9})
        # A manual charge override is app only: its limits never ask the planner to move work.
        self.charge_override(slack_h=-1000.0)
        self.assertIsNone(self.source.priority_condition('ev', {'requested_current_a':9}))
        self.service.ev_override = None
        from shs_core import execution_replan
        journal = {}
        slot = {'start':datetime.now(timezone.utc).isoformat(), 'ev_target_current_a':10}
        self.assertTrue(execution_replan.observe(journal, '$ev', slot, condition), 'The existing replan path takes it')
        self.assertFalse(execution_replan.observe(journal, '$ev', slot, condition), 'Unchanged evidence does not loop')
        # A replacement plan is a new reference: its snapshot holds the actuals.
        self.source.capacity['coordination']['intents']['ev']['parameters']['run'] = {**run, 'id':'next-plan:ev'}
        self.source.priority_pass()
        self.assertEqual(self.source.run_progress['ev']['shortfall_wh'], 0)

    def charging_battery(self, *, measured_w=3500, soc='50'):
        self.rows['select.mode']['state'] = 'Command Charging (PV First)'
        self.rows['number.charge']['state'] = '4'
        self.rows['sensor.battery']['state'] = str(measured_w)
        self.rows['sensor.soc'] = {'state':soc, 'attributes':{'unit_of_measurement':'%'}}
        options = self.source.options()
        options['battery_soc_entity'] = 'sensor.soc'
        self.source.configuration.options = lambda:deepcopy(options)
        self.source.capacity.setdefault('coordination', {})['withdrawal'] = {
            'controls': {'select.mode':'Command Charging (PV First)', 'number.charge':4, 'number.discharge':4},
            'valid_until_ms':self.gateway.now()+60000, 'context':self.gateway.context()}
        self.source.refresh_capacity = AsyncMock()  # Keep the coordination staged above.

    def battery_run(self, *, minutes, target_wh):
        now = self.now_ms()
        end = now + minutes * 60_000
        return {'kind':'charge', 'id':'contract:1', 'windows':[[now-QUARTER, end, 4000, 8800, 0]],
                'targets':[[now-QUARTER, end, target_wh]], 'capacity_wh':18000, 'efficiency':1.0}

    async def test_battery_can_use_measured_spare_power_after_scheduled_heat(self):
        self.active_ev(house=6000, grid=12200)
        self.rows['switch.ev']['state'] = 'off'
        self.rows['sensor.ev']['state'] = '0'
        self.charging_battery()
        self.scheduled_room(temperature=19.1)
        want = self.conversion.grid_charge.input(3500)
        request = {'charge_run': {'run': self.battery_run(minutes=60, target_wh=12000), 'want_w': want}}

        capacity = await self.source.request('battery_capacity', request)
        self.assertEqual(self.source.priority_last['granted']['device:room'], 1000)
        self.assertAlmostEqual(capacity['external_import_w'], 12200 - want)

        self.rows['sensor.grid']['state'] = '14500'
        capacity = await self.source.request('battery_capacity', request)
        self.assertEqual(self.source.priority_last['granted']['device:room'], 1000)
        self.assertAlmostEqual(capacity['external_import_w'], 14500 - want)

    async def test_nearly_full_battery_keeps_its_charge_when_its_window_is_closing(self):
        # 9,720 of 9,900 Wh stored and twelve minutes left: the battery cannot
        # lose power, while the car has two hours and spare capacity.
        self.executable_ev(self.car_run(hours=2, spare_w=4000))
        self.charging_battery(soc='54')
        self.rows['sensor.house']['state'] = '11500'
        want = self.conversion.grid_charge.input(3500)
        capacity = await self.source.request('battery_capacity', {'charge_run':{
            'run':self.battery_run(minutes=12, target_wh=10600), 'want_w':want}})
        self.assertTrue(capacity['priority_shared'])
        self.assertAlmostEqual(capacity['external_import_w'], 15000 - want)
        self.assertLess(self.source.priority_last['slack_h']['battery'], self.source.priority_last['slack_h']['ev'])
        self.assertLess(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 10,
                        'This replaces the earlier charger-first rule: the car yields, not the battery')

    async def test_battery_with_time_to_spare_yields_before_the_car_that_is_behind(self):
        self.executable_ev(self.car_run(hours=.5))
        self.charging_battery(soc='40')
        self.rows['sensor.house']['state'] = '11500'
        want = self.conversion.grid_charge.input(3500)
        now = self.now_ms()
        run = {'kind':'charge', 'id':'contract:1', 'windows':[[now-QUARTER, now+16*QUARTER, 4000, 8800, 0]],
               'targets':[[now-QUARTER, now+16*QUARTER, 9000]], 'capacity_wh':18000, 'efficiency':1.0}
        capacity = await self.source.request('battery_capacity', {'charge_run':{'run':run, 'want_w':want}})
        self.assertGreater(capacity['external_import_w'], 15000 - want, 'The battery absorbs the reduction')
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 10)

    async def waiting_car_beside_charging_battery(self, car_run):
        """20 November 2026, 05:24: a 5 A start beside 2.5 kW of commanded battery charge near the limit."""
        ev = self.executable_ev(car_run)
        ev['parameters']['current_a'] = 5
        self.rows['switch.ev']['state'] = 'off'
        self.rows['number.ev']['state'] = '5'
        self.rows['sensor.ev']['state'] = '0'
        self.charging_battery(measured_w=2530, soc='54')
        self.rows['sensor.house']['state'] = '10000'
        self.rows['sensor.grid']['state'] = '12600'
        await self.source.request('battery_capacity', {'charge_run':{
            'run':self.battery_run(minutes=12, target_wh=10600), 'want_w':self.conversion.grid_charge.input(8800)}})

    async def evaluations_following_the_switch(self, count=6):
        """Each evaluation's decision, with the charger switch following it as the command would."""
        decisions = []
        for _ in range(count):
            current = await self.source.limit_ev_current('number.ev', 'switch.ev', 5, 5)
            decisions.append((self.rows['switch.ev']['state'], current))
            self.rows['switch.ev']['state'] = 'on' if current else 'off'
        return decisions

    async def test_car_does_not_start_on_charge_a_more_pressing_battery_keeps(self):
        # The start counted on the battery releasing its charge, but live
        # priority kept the battery, whose window was closing, and gave the
        # running car nothing. The charger was switched on and off every few
        # seconds. The start now follows the share the running car would keep.
        await self.waiting_car_beside_charging_battery(self.car_run(hours=4, planned_w=3450, spare_w=4000))
        self.assertEqual(await self.evaluations_following_the_switch(), [('off', 0)] * 6)
        self.assertLess(self.source.priority_last['slack_h']['battery'], self.source.priority_last['slack_h']['ev'])
        self.rows['switch.ev']['state'] = 'on'
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 5, 5), 0,
                         'The running decision is the one the start was checked against')

    async def test_more_pressing_car_starts_on_released_battery_charge_and_keeps_running(self):
        await self.waiting_car_beside_charging_battery(self.car_run(hours=2, planned_w=3450))
        self.assertEqual(await self.evaluations_following_the_switch(), [('off', 5)] + [('on', 5)] * 5)
        self.assertLess(self.source.priority_last['granted']['battery'], 2530, 'The battery yields to the car')

    # 16 December 2026: an air conditioner waiting in Off beside a charging
    # battery was switched to Heat and back to Off every few seconds. The same
    # fault as the car's above: the start counted on battery charge that live
    # priority gave straight back (docs/heat-pump-protection.md).

    async def waiting_heat_pump_beside_charging_battery(self, *, pressing, temperature=19.5):
        """A planned air-conditioner run that fits only if the battery charges slower."""
        self.active_ev(house=9000, grid=13100)
        self.rows['switch.ev']['state'] = 'off'
        self.rows['sensor.ev']['state'] = '0'
        self.scheduled_room(temperature=temperature, floor_c=19.0, measured_w=0, action='off')
        self.rows['climate.room']['state'] = 'off'
        self.source.power_peaks['sensor.room_power'] = 3500
        parameters = self.source.capacity['coordination']['intents']['device:room']['parameters']
        parameters.update(models=[{'key':'room', 'category':'heating', 'control_type':'setpoint', 'load_type':'inverter'}],
                          commands={'room':{'type':'heating_schedule', 'heating':True}})
        intents = self.source.capacity['coordination']['intents']
        self.charging_battery(measured_w=4000, soc='54')
        self.source.capacity['coordination']['intents'] = intents
        minutes = 12 if pressing == 'battery' else 600
        await self.source.request('battery_capacity', {'charge_run':{
            'run':self.battery_run(minutes=minutes, target_wh=10600),
            'want_w':self.conversion.grid_charge.input(4000)}})

    async def heat_pump_evaluations(self, count=12):
        """Evaluate the start and the running check in turn, with the battery following its share.

        The unit answers at once but draws nothing for the first evaluations,
        as a compressor does. Returns the modes it was put in.
        """
        intent = DeviceIntent(**self.source.capacity['coordination']['intents']['device:room'])
        record = self.physical.ownership.records.setdefault('device:room', {'options':self.source.options(), 'originals':{'climate.room':22}})
        modes, since_heat = [], 0
        for _ in range(count):
            shed = self.source.scheduled_heat_shed('device:room')
            native = self.rows['climate.room']
            if shed:
                if native['state'] == 'heat':
                    note_stop(record)
                native.update(state='off')
                native['attributes']['hvac_action'] = 'off'
                self.source.clear_import_claim('device:room')
            elif native['state'] == 'off':
                try:
                    self.assertTrue(self.source.external_ready('device:room', entity='climate.room', value='heat', require_battery_release=False))
                except ControlDeadlineError:
                    self.source.claim_import(intent, 'climate.room', 'heat')
                else:
                    self.source.clear_import_claim('device:room')
                    native.update(state='heat')
                    native['attributes']['hvac_action'] = 'idle'
                    note_start(record, datetime.now(timezone.utc))
                    since_heat = 0
            if native['state'] == 'heat':
                since_heat += 1
                drawing = since_heat > 4
                native['attributes']['hvac_action'] = 'heating' if drawing else 'idle'
                self.rows['sensor.room_power']['state'] = '2900' if drawing else '20'
            else:
                self.rows['sensor.room_power']['state'] = '0'
            modes.append(native['state'])
            def meters():
                house = 9000 + float(self.rows['sensor.room_power']['state'])
                charge = self.conversion.grid_charge.input(float(self.rows['sensor.battery']['state']))
                self.rows['sensor.house']['state'], self.rows['sensor.grid']['state'] = str(house), str(round(house + charge))
                self.source.observed_serial += 1
            meters()
            self.assertLessEqual(float(self.rows['sensor.grid']['state']), 15000, 'The import limit holds throughout')
            capacity = await self.source.request('battery_capacity', {'charge_run':self.source.charge_run})
            budget = capacity['import_limit_w'] - capacity['external_import_w']
            charge = max(0.0, min(4000.0, self.conversion.grid_charge.output(max(0.0, budget))) // 100 * 100)
            self.rows['sensor.battery']['state'] = str(round(charge))
            self.rows['number.charge']['state'] = str(round(charge / 1000, 1))
            meters()
            self.assertLessEqual(float(self.rows['sensor.grid']['state']), 15000, 'The import limit holds throughout')
        return modes

    @staticmethod
    def starts(modes):
        return sum(now == 'heat' and before == 'off' for before, now in zip(['off', *modes], modes))

    async def test_heat_pump_does_not_start_on_charge_a_more_pressing_battery_keeps(self):
        await self.waiting_heat_pump_beside_charging_battery(pressing='battery')
        self.assertEqual(await self.heat_pump_evaluations(), ['off'] * 12)
        self.assertLess(self.source.priority_last['slack_h']['battery'], self.source.priority_last['slack_h']['device:room'])
        self.assertGreater(float(self.rows['sensor.battery']['state']), 3900, 'The battery is not held back for a run that waits')

    async def test_more_pressing_heat_pump_starts_once_on_released_battery_charge_and_keeps_running(self):
        await self.waiting_heat_pump_beside_charging_battery(pressing='room')
        modes = await self.heat_pump_evaluations()
        self.assertEqual((self.starts(modes), modes[-1]), (1, 'heat'), modes)
        self.assertGreater(float(self.rows['sensor.battery']['state']), 0, 'The battery keeps what is left')

    async def test_heat_pump_in_heat_is_switched_off_only_on_measured_overload(self):
        # A battery that becomes the more pressing run takes no power back
        # from a unit whose compressor is idling or still starting.
        await self.waiting_heat_pump_beside_charging_battery(pressing='battery')
        self.rows['climate.room']['state'] = 'heat'
        for action, draw in (('idle', 20), ('heating', 40), ('heating', 2900)):
            with self.subTest(action=action, draw=draw):
                self.rows['climate.room']['attributes']['hvac_action'] = action
                self.rows['sensor.room_power']['state'] = str(draw)
                self.rows['sensor.grid']['state'] = '14900'
                self.source.observed_serial += 1
                self.assertFalse(self.source.scheduled_heat_shed('device:room'))
                self.rows['sensor.grid']['state'] = '15900'
                self.source.observed_serial += 1
                self.assertTrue(self.source.scheduled_heat_shed('device:room'))

    async def test_only_a_heat_pump_about_to_start_claims_power(self):
        await self.waiting_heat_pump_beside_charging_battery(pressing='room')
        record = self.physical.ownership.records['device:room'] = {
            'options':self.source.options(), 'originals':{'climate.room':22}}
        def waiting():
            return [c['owner'] for c in self.source.heat_candidates(self.now_ms())]
        self.assertEqual(waiting(), ['device:room'])
        now = datetime.now(timezone.utc)
        record['manual_override'] = {'expires_at':(now + timedelta(minutes=5)).isoformat()}
        self.assertEqual(waiting(), [], 'Switched off by hand')
        del record['manual_override']
        record['heat_pump_protection'] = {'starts':[], 'retry_at':(now + timedelta(minutes=5)).isoformat()}
        self.assertEqual(waiting(), [], 'Stopped for its protection')
        del record['heat_pump_protection']
        command = self.source.capacity['coordination']['intents']['device:room']['parameters']['commands']['room']
        command['heating'] = False
        self.assertEqual(waiting(), [], 'No heat planned')

    # 20 November 2026, 06:05: the car's current hunted between 10 and 13 A.
    # The 5 s grid meter moved before the car's meter (25-60 s) and Tessie's
    # readback (about 40 s), and the lagging readback was rewritten every poll.

    def car_charging_at_12_of_14(self):
        self.executable_ev(self.car_run(hours=.5, planned_w=9660))['parameters']['current_a'] = 14
        self.rows['number.ev']['state'] = '12'
        self.rows['sensor.ev']['state'] = '8280'
        self.receipts = {}

    def car_reports(self, **states):
        """Readings arriving after dispatch, settled as the gateway journal does."""
        ordinal = max([self.source.capacity['revision'] + 100, *self.receipts.values()]) + 1
        for key, state in states.items():
            entity = {'readback':'number.ev', 'meter':'sensor.ev'}[key]
            self.rows[entity]['state'] = state
            self.receipts[entity] = ordinal
            ordinal += 1
        observe_capacity(self.source.capacity, ordinal,
                         lambda entity:(self.receipts.get(entity, 0), self.rows.get(entity)))

    async def car_current(self):
        return await self.source.limit_ev_current('number.ev', 'switch.ev', 14, 5)

    async def test_car_current_is_not_raised_again_while_its_reduction_lands(self):
        self.car_charging_at_12_of_14()
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '15560'
        self.assertEqual(await self.car_current(), 11, 'An overload is relieved at once')
        await self.native('lower', 'ev', 'number.ev', 'set_value', 11.0)
        # The car applies it: the grid meter falls 690 W, and the house load
        # with it, but the car's meter and readback still show 12 A.
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '13600'
        self.assertEqual(await self.car_current(), 11, 'Previously raised to 14 A on the stale car meter')
        self.assertEqual(self.source.ev_spare_current('number.ev', 'switch.ev', 11, 16, 15000), 11,
                         'No boost while the change lands')
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '15700'
        self.assertEqual(await self.car_current(), 10, 'A further overload still reduces it')
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '13600'
        self.car_reports(readback='11')
        self.assertEqual(await self.car_current(), 11, 'Acknowledged, but the meter has not reported since')
        self.car_reports(meter='7590')
        self.assertIsNone(self.source.ev_change_in_flight('ev@number.ev,switch.ev'))
        self.assertEqual(await self.car_current(), 13, 'Settled: capacity measurably free is used again')

    async def test_car_increase_is_not_taken_back_by_its_own_ramp(self):
        self.car_charging_at_12_of_14()
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '13600'
        self.assertEqual(await self.car_current(), 14)
        await self.native('raise', 'ev', 'number.ev', 'set_value', 14.0)
        # The grid meter shows the car ramping before its own meter does.
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '14980'
        self.assertEqual(await self.car_current(), 14, 'Its own ramp is not new house load')
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '15800'
        self.assertEqual(await self.car_current(), 12, 'Load beyond its own ramp still reduces it')

    async def test_the_hold_ends_once_the_meter_shows_the_sent_current(self):
        # 20 November 2026: each minute's resend of the same 5 A restarted the
        # hold, pinning the car at 5 A with capacity for far more.
        from datetime import datetime, timedelta, timezone
        self.car_charging_at_12_of_14()
        await self.native('lower', 'ev', 'number.ev', 'set_value', 10.0)
        identity = 'ev@number.ev,switch.ev'
        self.assertIsNotNone(self.source.ev_change_in_flight(identity))
        self.rows['sensor.ev']['state'] = '4000'  # still ramping down
        self.rows['sensor.ev']['last_reported'] = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat()
        self.assertIsNotNone(self.source.ev_change_in_flight(identity))
        self.rows['sensor.ev']['state'] = '6900'  # 10 A drawn
        self.assertIsNone(self.source.ev_change_in_flight(identity), 'confirmed by the car drawing it')

    async def test_a_steady_new_current_is_not_held_beyond_two_minutes(self):
        # 20 November 2026: the Easee meter reports only when its reading
        # changes, so a steady 5 A never settled and the car stayed at 5 A.
        from shs_core.run_priority import EV_HOLD_MS
        self.car_charging_at_12_of_14()
        await self.native('lower', 'ev', 'number.ev', 'set_value', 10.0)
        identity = 'ev@number.ev,switch.ev'
        effect = self.source.ev_change_in_flight(identity)
        self.assertIsNotNone(effect)
        effect['dispatched_ms'] -= EV_HOLD_MS
        self.assertIsNone(self.source.ev_change_in_flight(identity), 'its measured draw decides again')

    async def test_lagging_readback_is_not_rewritten_until_acknowledged_or_the_response_window(self):
        from shs_core.run_priority import RESPONSE_MS
        self.car_charging_at_12_of_14()
        await self.native('lower', 'ev', 'number.ev', 'set_value', 10.0)
        executor = self.physical.native_executor
        self.car_reports(readback='12')
        self.assertTrue(executor.command_in_flight('number.ev', 10.0), 'Tessie still reports 12 A from before the write')
        self.assertFalse(executor.command_in_flight('number.ev', 11.0), 'A different setting is a new command')
        self.assertFalse(executor.command_in_flight('switch.ev', 'on'))
        self.car_reports(readback='10')
        self.car_reports(readback='12')
        self.assertFalse(executor.command_in_flight('number.ev', 10.0), 'After acknowledgement 12 A is a change to switch back')

        await self.native('again', 'ev', 'number.ev', 'set_value', 9.0)
        effect = self.source.ev_change_in_flight('ev@number.ev,switch.ev')
        self.assertTrue(executor.command_in_flight('number.ev', 9.0))
        effect['dispatched_ms'] -= RESPONSE_MS
        self.assertFalse(executor.command_in_flight('number.ev', 9.0), 'Unanswered after 60 s, it is asked again')

    async def test_priority_granted_increase_is_admitted_beside_a_shared_heater(self):
        # Priority funded 13 A from measured capacity; the final check also
        # reserved the room's full peak and refused it, while reductions passed.
        self.executable_ev(self.car_run(hours=.5))['parameters']['current_a'] = 14
        self.scheduled_room(temperature=21.5)
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '12500'
        self.assertEqual(await self.car_current(), 13)
        self.assertTrue(self.source.external_ready('ev', entity='number.ev', value=13.0, require_battery_release=False))
        with self.assertRaisesRegex(ControlDeadlineError, 'house import capacity'):
            self.source.external_ready('ev', entity='number.ev', value=15.0, require_battery_release=False)

    async def test_restored_power_needs_measurably_free_capacity(self):
        # The room outranks the car, but the car's reduction is still in
        # flight: its measured draw has not fallen, so the room keeps waiting.
        self.executable_ev(self.car_run(hours=2, spare_w=4000))
        self.scheduled_room(temperature=19.1, measured_w=0, action='idle')
        self.physical.ownership.records['device:room'] = {'options':self.source.options(),
            'originals':{'climate.room':22}, 'heating_pause':{'entity':'climate.room', 'target_c':22}}
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '14900'
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 7,
                         'The car makes room for the 2 kW start')
        self.assertTrue(self.source.scheduled_heat_shed('device:room'), 'Not from an unconfirmed reduction')
        self.rows['number.ev']['state'] = '7'
        self.assertTrue(self.source.scheduled_heat_shed('device:room'), 'The setting alone frees nothing')
        self.rows['sensor.ev']['state'] = '4830'
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '12830'
        self.assertFalse(self.source.scheduled_heat_shed('device:room'), 'The meter shows the watts gone')

    async def test_reduction_that_never_arrives_moves_to_another_run(self):
        from shs_core.run_priority import RESPONSE_MS
        self.executable_ev(self.car_run(hours=2, spare_w=4000))
        self.scheduled_room(temperature=19.1)
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 9)
        self.assertFalse(self.source.scheduled_heat_shed('device:room'), 'The command is in flight')
        # The charger never responds: its meter still shows 10 A a minute later.
        self.source.priority_pending['ev']['since_ms'] -= RESPONSE_MS + 1
        self.assertTrue(self.source.scheduled_heat_shed('device:room'), 'The room now clears the overload')
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 9,
                         'The car is still asked for its reduction')
        self.assertFalse(self.source.priority_must_move('device:room'))
        # Once the meter shows it, the car is an ordinary candidate again.
        self.rows['number.ev']['state'] = '9'
        self.rows['sensor.ev']['state'] = '6210'
        self.rows['sensor.house']['state'] = self.rows['sensor.grid']['state'] = '14710'
        self.assertFalse(self.source.scheduled_heat_shed('device:room'))
        self.assertNotIn('ev', self.source.priority_pending)

    async def test_meter_burst_shares_one_decision_pass(self):
        self.executable_ev(self.car_run(hours=2, spare_w=4000))
        self.scheduled_room(temperature=19.1)
        required = self.source.import_required
        self.source.import_required = Mock(side_effect=required)
        for _ in range(20):
            self.source.scheduled_heat_shed('device:room')
            await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5)
        self.assertEqual(self.source.import_required.call_count, 1, 'Every owner reuses the reserved demand')
        self.rows['sensor.grid']['state'] = '15600'  # The grid meter is applied to the shared result.
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 9)
        self.assertEqual(self.source.import_required.call_count, 1)
        self.rows['sensor.house']['state'] = '15300'
        self.source.scheduled_heat_shed('device:room')
        self.assertEqual(self.source.import_required.call_count, 2)

    async def test_missing_required_readings_hold_and_other_devices_keep_executing(self):
        self.executable_ev(self.car_run(hours=2, spare_w=4000))
        self.scheduled_room(temperature=19.1)
        self.rows['sensor.grid']['state'] = 'unavailable'
        with self.assertRaises(ControlObservationError) as failure:
            await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5)
        self.assertTrue(failure.exception.unavailable, 'The car holds its last setting')
        self.assertFalse(self.source.scheduled_heat_shed('device:room'),
                         'No measured overload: the running heater follows its schedule')
        self.physical.ownership.records['device:room'] = {'options':self.source.options(),
            'originals':{'climate.room':22}, 'heating_pause':{'entity':'climate.room', 'target_c':22}}
        with self.assertRaises(ControlObservationError):
            self.source.scheduled_heat_shed('device:room')  # A paused heater holds its pause.
        del self.physical.ownership.records['device:room']
        self.rows['sensor.grid']['state'] = '15400'
        # The room's own temperature is missing: it holds and promises
        # nothing, and the car is still sized from its own inputs.
        self.rows['climate.room']['attributes'].pop('current_temperature')
        self.assertFalse(self.source.scheduled_heat_shed('device:room'))
        self.assertEqual(await self.source.limit_ev_current('number.ev', 'switch.ev', 10, 5), 7,
                         'Its possible draw stays reserved; the car is sized from its own inputs')
        # A car whose executor could not act is not counted on to yield.
        self.rows['climate.room']['attributes']['current_temperature'] = 22
        self.rows['sensor.ev_target']['state'] = 'unavailable'
        self.assertTrue(self.source.scheduled_heat_shed('device:room'))
        self.assertNotIn('ev', self.source.priority_last['granted'])

    async def test_scheduled_heat_yields_to_measured_import_only(self):
        self.executable_ev(self.car_run(hours=.5))
        self.scheduled_room(temperature=22.0)
        self.rows['sensor.grid']['state'] = '14900'
        self.assertGreater(self.source.import_required(), 15000)
        self.assertFalse(self.source.scheduled_heat_shed('device:room'), 'Reserved demand alone starts no pause')
        options = self.source.options()
        options.pop('grid_power_entity')
        self.source.configuration.options = lambda:deepcopy(options)
        self.assertFalse(self.source.scheduled_heat_shed('device:room'), 'No grid meter, no heater relief')

    async def test_expired_unissued_battery_target_leaves_measured_credit_available(self):
        self.charging_car_at_minimum()
        self.discharging(3000)
        credit = self.source.discharge_credit()
        self.source.capacity['coordination'] = {'withdrawal': {
            'controls': {'select.mode':'Standby', 'number.charge':0, 'number.discharge':0},
            'valid_until_ms': self.gateway.now()+1, 'context':self.gateway.context(),
        }}
        self.assertEqual(self.source.discharge_credit(), 0)
        self.rig.now += 1
        self.assertEqual(self.source.discharge_credit(), credit)

    async def test_ev_meter_aliases_use_one_current_control_and_the_admitted_power_source(self):
        self.configure_ev()
        options = self.source.configuration.options()
        mapping = options['device_control_mappings']['ev']
        # The capture contains three energy-counter aliases of one Tesla
        # current control. The first alias retains a retired power source.
        options['device_control_mappings'] = {
            'sensor.car_lifetime': {**mapping, 'power': 'sensor.retired_ev'},
            'sensor.car_total': deepcopy(mapping),
            'sensor.car_added': deepcopy(mapping),
        }
        self.source.configuration.options = lambda:deepcopy(options)
        self.physical.ownership.records['ev']['options'] = deepcopy(options)
        self.source.bindings = {'sensor.ev': frozenset(('capture', 'device'))}
        self.service.import_limit_w = 15000
        self.assertEqual(await self.source.request('battery_capacity', {}),
                         {'external_import_w': 1000, 'import_limit_w': 15000, 'native_load_bounds':{'sensor.ev':0}, 'observed_house_w':1000, 'grid_charge_hold':False})
        descriptor = self.source.describe_import('ev', 'switch.ev', 'on')
        self.assertEqual(descriptor['sensor'], 'sensor.ev')
        await self.native('aliased-ev-start', 'ev', 'switch.ev', 'turn_on')
        self.assertEqual(await self.source.request('battery_capacity', {}),
                         {'external_import_w': 12040, 'import_limit_w': 15000, 'native_load_bounds':{'sensor.ev':11040}, 'observed_house_w':1000, 'grid_charge_hold':False})
        self.rows['select.mode']['state'] = 'Command Charging (PV First)'
        with self.assertRaises(ControlDeadlineError):
            await self.native('battery-over-pending-ev', 'battery', 'number.charge', 'set_value', 4)
        self.assertEqual(len(self.calls), 1)

    async def test_ev_alias_resolution_still_refuses_distinct_controls_or_capture_meters(self):
        self.configure_ev()
        options = self.source.configuration.options()
        mapping = options['device_control_mappings']['ev']
        options['device_control_mappings']['other'] = {**mapping, 'control_entity_id': 'number.other_ev'}
        self.source.configuration.options = lambda:deepcopy(options)
        record = self.physical.ownership.records['ev']
        record['options'] = options
        record['originals']['number.other_ev'] = '16'
        with self.assertRaisesRegex(ValueError, 'one reviewed current control'):
            self.source.describe_import('ev', 'switch.ev', 'on')
        options['device_control_mappings']['other'] = {**mapping, 'power': 'sensor.other_ev'}
        self.source.bindings = {key:frozenset(('capture',)) for key in ('sensor.ev', 'sensor.other_ev')}
        with self.assertRaisesRegex(ValueError, 'one admitted power source'):
            self.source.describe_import('ev', 'switch.ev', 'on')
        self.assertFalse(self.calls)

    async def test_ev_power_mapping_change_uses_current_meter_without_releasing_ownership(self):
        self.configure_ev()
        record = self.physical.ownership.records['ev']
        record['options'] = deepcopy(record['options'])
        mapping = record['options']['device_control_mappings']['ev']
        record['options']['device_control_mappings'] = {
            'sensor.car_lifetime': {**mapping, 'power': 'sensor.retired_ev'},
            'sensor.car_total': deepcopy(mapping),
        }
        captured = deepcopy(record)
        options = self.source.configuration.options()
        mapping = options['device_control_mappings']['ev']
        options['device_control_mappings'] = {
            'sensor.car_lifetime': {**mapping, 'power': 'sensor.retired_ev'},
            'sensor.car_total': {**mapping, 'power': 'sensor.combined_ev'},
        }
        self.source.configuration.options = lambda:deepcopy(options)
        self.source.bindings = {'sensor.combined_ev': frozenset(('capture', 'device'))}
        self.rows['sensor.combined_ev'] = {**self.rows['sensor.ev'], 'state':'8000'}
        self.rows['sensor.ev']['state'] = '0'
        self.rows['sensor.house']['state'] = '12000'
        self.rows['switch.ev']['state'] = 'on'
        self.rows['number.ev']['state'] = '12'
        self.service.import_limit_w = 15000

        descriptor = self.source.describe_import('ev', 'switch.ev', 'on')
        self.assertEqual(descriptor['sensor'], 'sensor.combined_ev')
        self.assertEqual(self.source.import_required(), 12280)
        self.assertTrue(self.source.external_ready('ev', entity='switch.ev', value='on'))
        self.assertEqual(record, captured)
        self.assertFalse(self.calls)

        self.physical.restoring = True
        self.source.bindings['sensor.ev'] = frozenset(('capture', 'device'))
        self.assertEqual(self.source.describe_import('ev', 'switch.ev', 'on')['sensor'], 'sensor.ev')
        self.assertEqual(record, captured)

    async def test_boiler_counter_aliases_share_one_native_load_and_durable_reservation(self):
        self.configure_ev()
        options = self.source.configuration.options()
        mapping = {'control_type':'permit_inhibit', 'actuator_entity_ids':['switch.water'], 'power':'sensor.water'}
        options['device_control_mappings'].update({'sensor.hot_water_energy':deepcopy(mapping),
                                                 'sensor.water_boiler_energy':deepcopy(mapping)})
        options['device_modes']['sensor.water_boiler_energy'] = 'controlling'
        self.source.configuration.options = lambda:deepcopy(options)
        self.source.power_peaks['sensor.water'] = 3000
        self.rows['switch.water'] = {'state':'on', 'attributes':{}}
        self.rows['sensor.water'] = {'state':'3000', 'attributes':{'unit_of_measurement':'W', 'state_class':'measurement'},
                                    'last_reported':self.rows['sensor.house']['last_reported']}
        self.rows['sensor.house']['state'] = '4000'
        self.service.import_limit_w = 15000
        self.assertEqual(await self.source.request('battery_capacity', {}),
                         {'external_import_w':4000, 'import_limit_w':15000, 'native_load_bounds':{'sensor.ev':0}, 'observed_house_w':4000, 'grid_charge_hold':False})
        first = self.source.describe_import('device:sensor.hot_water_energy', 'switch.water', 'on')
        second = self.source.describe_import('device:sensor.water_boiler_energy', 'switch.water', 'on')
        self.assertEqual(first['device'], second['device'])
        await self.native('boiler-alias-on', 'device:sensor.hot_water_energy', 'switch.water', 'turn_on')
        await self.native('boiler-alias-off', 'device:sensor.water_boiler_energy', 'switch.water', 'turn_off')
        self.assertEqual(len(self.calls), 2)
        capacity = await self.stream.call('load_record', 'grid_capacity')
        rows = [row for key,row in capacity['devices'].items() if 'switch.water' in key]
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0]['effects']), 2)

    async def test_aliases_share_capacity_across_switch_pool_and_thermostat_controls(self):
        self.configure_ev()
        original = self.source.configuration.options()
        cases = (
            ('switch_schedule', 'switch.load', 'on', None),
            ('permit_inhibit', 'switch.load', 'on', None),
            ('setpoint', 'climate.load', 'heat', None),
            ('setpoint', 'number.load', '22', None),
            ('variable_power', 'switch.load', 'on', 'pool'),
            ('switch_schedule', 'switch.load', 'on', 'pool'),
        )
        for kind, entity, value, system in cases:
            with self.subTest(kind=kind, entity=entity, system=system):
                options = deepcopy(original)
                mapping = {'control_type':kind, 'actuator_entity_ids':[entity], 'power':'sensor.load'}
                options['device_control_mappings'].update({'sensor.counter_a':deepcopy(mapping),
                                                         'sensor.counter_b':deepcopy(mapping)})
                options['device_modes'].update({'sensor.counter_a':'controlling', 'sensor.counter_b':'controlling'})
                self.source.configuration.options = lambda:deepcopy(options)
                self.rows[entity] = {'state':value, 'attributes':{'temperature':22}}
                self.rows['sensor.load'] = {'state':'2000',
                    'attributes':{'unit_of_measurement':'W', 'state_class':'measurement'},
                    'last_reported':self.rows['sensor.house']['last_reported']}
                self.rows['sensor.house']['state'] = '3000'
                self.source.power_peaks['sensor.load'] = 2500
                self.service.import_limit_w = 15000
                self.assertEqual((await self.source.request('battery_capacity', {}))['external_import_w'], 3500)
                owners = (system,) if system else ('device:sensor.counter_a', 'device:sensor.counter_b')
                descriptors = [self.source.describe_import(owner,entity,value) for owner in owners]
                self.assertEqual(len({descriptor['device'] for descriptor in descriptors}), 1)
                self.assertEqual(descriptors[0]['before_w'], 2500)

    async def test_generic_switch_adds_its_reviewed_power_to_current_house_demand(self):
        self.configure_ev()
        options = self.source.configuration.options()
        options['device_control_mappings']['pool'] = {'control_type':'switch_schedule',
            'actuator_entity_ids':['switch.pool'], 'power':2000}
        self.source.configuration.options = lambda:deepcopy(options)
        self.rows['switch.pool'] = {'state':'off', 'attributes':{}}
        self.rows['sensor.house']['state'] = '14000'
        self.service.import_limit_w = 15000
        with self.assertRaisesRegex(ControlDeadlineError, '16000 W required'):
            await self.native('pool-start', 'pool', 'switch.pool', 'turn_on')
        self.assertFalse(self.calls)

    def mapped_load(self, key, entity, state, peak_w, mode, measured_w=0):
        options = self.source.configuration.options()
        sensor = 'sensor.'+key+'_power'
        options['device_control_mappings'][key] = {
            'control_type':'setpoint' if entity.startswith('climate.') else 'switch_schedule',
            'actuator_entity_ids':[entity], 'power':sensor}
        options['device_modes'][key] = mode
        self.source.configuration.options = lambda:deepcopy(options)
        self.rows[entity] = {'state':state, 'attributes':{'temperature':22}}
        self.rows[sensor] = {'state':str(measured_w),
            'attributes':{'unit_of_measurement':'W', 'state_class':'measurement'},
            'last_reported':self.rows['sensor.house']['last_reported']}
        self.source.power_peaks[sensor] = peak_w

    def pool_heater(self, *, switch='on', setting='12.0', measured_w=3018):
        options = self.source.configuration.options()
        options['device_control_mappings']['pool_heater'] = {'control_type':'variable_power',
            'actuator_entity_ids':['switch.pool_heater'], 'power':'sensor.pool_heater_power',
            'power_setting_entity_id':'number.pool_setting'}
        options['device_modes']['pool_heater'] = 'controlling'
        self.source.configuration.options = lambda:deepcopy(options)
        self.rows['switch.pool_heater'] = {'state':switch, 'attributes':{}}
        self.rows['number.pool_setting'] = {'state':setting, 'attributes':{'unit_of_measurement':'kW'}}
        self.rows['sensor.pool_heater_power'] = {'state':str(measured_w),
            'attributes':{'unit_of_measurement':'W', 'state_class':'measurement'},
            'last_reported':self.rows['sensor.house']['last_reported']}
        # 17 Oct 2026: the all-time peak came from the pool's previous air heat
        # pump; at its 12 kW setting the ground-source pump has drawn 3146 W.
        self.source.power_peaks.update({'sensor.pool_heater_power':5135.4,
            'sensor.pool_heater_power@number.pool_setting=12':3146})
        self.service.import_limit_w = 15000

    async def test_running_heat_pump_reserves_its_peak_at_the_current_power_setting(self):
        self.configure_ev()
        self.pool_heater()
        self.rows['sensor.house']['state'] = '9687'
        self.assertEqual(self.source.import_required(), 9687 + 3146 - 3018)
        self.assertEqual((await self.source.request('battery_capacity', {}))['external_import_w'], 9687 + 3146 - 3018)
        for unseen in ('16', 'unavailable'):
            with self.subTest(setting=unseen):
                self.rows['number.pool_setting']['state'] = unseen
                self.assertAlmostEqual(self.source.import_required(), 9687 + 5135.4 - 3018)

    async def test_heat_pump_start_is_admitted_against_its_current_setting_peak(self):
        self.configure_ev()
        self.pool_heater(switch='off', setting='16', measured_w=0)
        self.rows['sensor.house']['state'] = '11500'
        with self.assertRaisesRegex(ControlDeadlineError, '16635 W required'):
            await self.native('unseen-setting-start', 'device:pool_heater', 'switch.pool_heater', 'turn_on')
        self.assertFalse(self.calls)
        self.rows['number.pool_setting']['state'] = '12'
        await self.native('known-setting-start', 'device:pool_heater', 'switch.pool_heater', 'turn_on')
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.source.import_required(), 11500 + 3146)

    async def test_pool_starts_without_peak_reservations_for_off_or_uncontrolled_devices(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        self.rows['sensor.house']['state'] = '2500'
        self.mapped_load('off_room', 'climate.off_room', 'off', 6000, 'controlling')
        self.mapped_load('monitor_room', 'climate.monitor_room', 'heat', 8000, 'monitoring', 900)
        self.mapped_load('boiler', 'switch.boiler', 'on', 9000, 'control_verification')
        self.mapped_load('pool', 'switch.pool', 'off', 4000, 'controlling')
        self.assertEqual(self.source.import_required(), 2500)
        self.assertTrue(self.source.external_ready('device:pool', entity='switch.pool', value='on'))
        await self.native('pool-start', 'device:pool', 'switch.pool', 'turn_on')
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][2], {'entity_id':'switch.pool'})
        # A slow/unchanged OFF readback must not erase the accepted start.
        self.assertEqual(self.rows['switch.pool']['state'], 'off')
        self.assertEqual(self.source.import_required(), 6500)

    async def test_off_climate_has_no_peak_but_enabled_controlling_climate_keeps_it(self):
        self.configure_ev()
        self.rows['sensor.house']['state'] = '2500'
        self.mapped_load('room', 'climate.room', 'off', 4000, 'controlling', 100)
        self.assertEqual(self.source.import_required(), 2500)
        self.rows['climate.room']['state'] = 'heat'
        self.assertEqual(self.source.import_required(), 6400)

    async def test_acknowledged_thermostat_counts_metered_load_and_keeps_unresolved_peaks(self):
        self.configure_ev()
        self.rows['sensor.house']['state'] = '6500'
        self.mapped_load('room', 'climate.room', 'heat', 4800, 'controlling', 3)
        native = self.rows['climate.room']['attributes']
        native.update(current_temperature=21.5, temperature=21, hvac_action='idle')
        owner = 'device:room'
        self.physical.ownership.records[owner] = {
            'options': self.source.options(), 'originals': {'climate.room': 21}, 'last_commands': {'climate.room': 20}}
        self.assertEqual((await self.source.request('battery_capacity', {}))['external_import_w'], 11297)
        native['temperature'] = 20
        self.assertEqual((await self.source.request('battery_capacity', {}))['external_import_w'], 6500)
        effect = self.source.describe_import(owner, 'climate.room', 20)
        self.source.capacity['devices'][effect['device']] = {
            'effects': {}, 'settled': {**effect, 'owner': owner, 'order': 1}}
        self.assertEqual(self.source.import_required(), 6500)
        self.assertEqual(self.source.native_load_bounds()['sensor.room_power'], 0)
        native.update(current_temperature=19, hvac_action='heating')
        self.rows['sensor.room_power']['state'] = '300'
        self.assertEqual(self.source.import_required(), 6500)
        self.rows['sensor.room_power']['state'] = 'unavailable'
        self.assertEqual(self.source.import_required(), 11300)
        self.rows['sensor.room_power']['state'] = '3'
        raise_effect = self.source.describe_import(owner, 'climate.room', 22)
        self.assertEqual(self.source.import_required(effect=raise_effect), 11297)
        self.source.capacity['devices'][effect['device']]['effects']['waiting'] = {
            **raise_effect, 'peak_w': 4800, 'order': 2}
        self.assertEqual(self.source.import_required(), 11297)

    async def test_verification_releases_settled_heat_peaks_but_keeps_uncertain_writes(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        self.rows['sensor.house']['state'] = '9400'
        self.source.refresh_capacity = AsyncMock()
        effects = []
        for key, peak, measured in [('living_room', 3111.2, 900), ('tv_room', 3045.1, 700)]:
            entity = 'climate.' + key
            owner = 'device:' + key
            self.mapped_load(key, entity, 'heat', peak, 'controlling', measured)
            effect = self.source.describe_import(owner, entity, 27)
            self.source.capacity['devices'][effect['device']] = {
                'effects': {}, 'settled': {**effect, 'owner': owner, 'order': 1}}
            effects.append(effect)
        options = self.source.configuration.options()
        options['device_modes'].update(living_room='control_verification', tv_room='control_verification')
        self.source.configuration.options = lambda: deepcopy(options)
        self.rows['climate.living_room']['attributes']['temperature'] = 25
        self.rows['climate.tv_room']['attributes']['temperature'] = 25

        capacity = await self.source.request('battery_capacity', {})
        self.assertEqual(capacity['external_import_w'], 9400)
        self.assertEqual(self.source.import_required(), 9400)
        self.assertFalse(self.calls, 'Changing capacity accounting must not write to the heaters')
        self.rows['select.mode']['state'] = 'Command Charging (PV First)'
        charging = self.source.describe_import('battery', 'number.charge', 4)
        self.source.admit_import(charging)

        effect = effects[0]
        self.source.capacity['devices'][effect['device']]['effects']['uncertain'] = {
            **effect, 'peak_w': 3111.2, 'order': 2, 'dispatch_through': 2, 'status': 'uncertain'}
        self.assertAlmostEqual(self.source.import_required(), 9400 + 3111.2 - 900)
        self.assertAlmostEqual((await self.source.request('battery_capacity', {}))['external_import_w'],
                               9400 + 3111.2 - 900)
        with self.assertRaisesRegex(ControlDeadlineError, 'house import capacity'):
            self.source.admit_import(charging)

    async def test_learned_thermostat_reserves_added_watts_over_outlet_load(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        self.mapped_load('room','climate.room','heat',4851.8,'controlling',3000)
        native = self.rows['climate.room']['attributes']
        native.update(temperature=20,current_temperature=21,hvac_action='idle',
                      min_temp=5,max_temp=30,target_temp_step=1,hvac_modes=['off','heat'])
        owner = 'device:room'
        self.physical.ownership.records[owner] = {
            'options':self.source.options(),'originals':{'climate.room':20},
            'last_commands':{'climate.room':20}}
        binding = DrawBinding('climate.room','sensor.room_power')
        self.source.draw_bindings.add(binding)
        self.source.device_draws[binding] = DeviceDraw(1000,450,3,400,{})
        self.rows['sensor.house']['state'] = '6000'
        effect = self.source.describe_import(owner,'climate.room',22)
        self.assertEqual(effect['possible_w'],1000)
        self.assertEqual(self.source.import_required(),6000)
        self.assertEqual(self.source.import_required(effect=effect),7000)
        self.rows['sensor.house']['state'] = '14500'
        with self.assertRaisesRegex(ControlDeadlineError,'15500 W required'):
            await self.native('draw-blocked',owner,'climate.room','set_temperature',22)
        self.assertFalse(self.calls)
        self.rows['sensor.house']['state'] = '13900'
        await self.native('draw-admitted',owner,'climate.room','set_temperature',22)
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.source.import_required(),14900)
        mappings = self.source.options()['device_control_mappings']
        self.assertEqual((await self.source.request('planning_device_draws',{'mappings':mappings}))['room']['running_w'],450)
        self.source.refresh_draw_bindings({'sensor.room_power':('sensor.replacement',)})
        self.assertEqual(self.source.mapped_power_bound(mappings['room']),4851.8)
        self.assertEqual(self.source.capacity['devices'][effect['device']]['effects']['draw-admitted']['peak_w'],1000)

    async def test_lowering_thermostat_target_does_not_require_import_headroom(self):
        self.configure_ev()
        self.rows['sensor.house']['state'] = '14000'
        self.mapped_load('room', 'climate.room', 'heat', 4800, 'controlling', 3)
        self.rows['climate.room']['attributes'].update(min_temp=5, max_temp=30, target_temp_step=1)
        await self.native('lower-room', 'device:room', 'climate.room', 'set_temperature', 18)
        self.assertEqual(self.calls[0][2]['temperature'], 18)
        with self.assertRaises(ControlDeadlineError):
            await self.native('raise-room', 'device:room', 'climate.room', 'set_temperature', 20)
        self.assertEqual(len(self.calls), 1)

    async def test_monitoring_demand_remains_in_house_meter_and_still_blocks_overload(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        self.rows['sensor.house']['state'] = '13000'
        self.mapped_load('room', 'climate.room', 'heat', 20000, 'monitoring', 8000)
        self.mapped_load('pool', 'switch.pool', 'off', 4000, 'controlling')
        self.assertEqual(self.source.import_required(), 13000)
        with self.assertRaisesRegex(ControlDeadlineError, '17000 W required'):
            await self.native('pool-overload', 'device:pool', 'switch.pool', 'turn_on')
        self.assertFalse(self.calls)

    async def test_mode_exit_keeps_unconfirmed_native_command_reservation(self):
        self.configure_ev()
        self.rows['sensor.house']['state'] = '2500'
        self.service.import_limit_w = 15000
        self.mapped_load('pool', 'switch.pool', 'off', 4000, 'controlling')
        await self.native('pool-start', 'device:pool', 'switch.pool', 'turn_on')
        options = self.source.configuration.options()
        options['device_modes']['pool'] = 'monitoring'
        self.source.configuration.options = lambda:deepcopy(options)
        self.assertEqual(self.source.import_required(), 6500)

    async def test_monitoring_ev_uses_measured_house_demand_without_current_reservation(self):
        self.configure_ev()
        options = self.source.configuration.options()
        options['device_modes']['$ev'] = 'monitoring'
        self.source.configuration.options = lambda:deepcopy(options)
        self.rows['switch.ev']['state'] = 'on'
        self.rows['sensor.ev']['state'] = '1000'
        self.rows['sensor.house']['state'] = '2500'
        self.assertEqual(self.source.import_required(), 2500)

    async def test_nonfinite_current_never_creates_free_capacity(self):
        self.configure_ev()
        self.rows['switch.ev']['state'] = 'on'
        self.rows['number.ev']['state'] = 'nan'
        with self.assertRaises(ValueError):
            self.source.import_required()

    async def test_unknown_device_maximum_blocks_only_its_increase(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        options = self.source.configuration.options()
        options['device_control_mappings']['pool'] = {'control_type':'switch_schedule',
            'actuator_entity_ids':['switch.pool'], 'power':'sensor.pool'}
        self.source.configuration.options = lambda:deepcopy(options)
        self.rows['switch.pool'] = {'state':'on', 'attributes':{}}
        with self.assertRaisesRegex(ValueError, 'no positive recorded power'):
            self.source.describe_import('pool','switch.pool','on')
        await self.native('pool-off', 'pool', 'switch.pool', 'turn_off')
        await self.native('ev-start', 'ev', 'switch.ev', 'turn_on')
        self.assertEqual(len(self.calls), 2)

    async def test_stale_high_battery_readback_does_not_turn_new_increase_into_relief(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        self.rows['select.mode']['state'] = 'Command Charging (PV First)'
        self.rows['number.charge']['state'] = '4'
        await self.native('accepted-stop', 'battery', 'number.charge', 'set_value', 0)
        self.rows['sensor.house']['state'] = '13000'
        with self.assertRaises(ControlDeadlineError):
            await self.native('not-relief', 'battery', 'number.charge', 'set_value', 3)
        self.assertEqual(len(self.calls), 1)

    async def test_remapped_charger_is_an_additional_load_until_old_demand_is_released(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        await self.native('old-start', 'ev', 'switch.ev', 'turn_on')
        self.physical.ownership.records.clear()
        options = self.source.configuration.options()
        options['ev_charge_switch_entity'] = 'switch.new_ev'
        options['device_control_mappings'] = {'new_ev':{'control_type':'variable_power',
            'control_entity_id':'number.new_ev','power':'sensor.new_ev'}}
        self.source.configuration.options = lambda:deepcopy(options)
        for new,old in [('switch.new_ev','switch.ev'),('number.new_ev','number.ev'),('sensor.new_ev','sensor.ev')]:
            self.rows[new] = deepcopy(self.rows[old])
        with self.assertRaises(ControlDeadlineError):
            await self.native('new-start', 'ev', 'switch.new_ev', 'turn_on')
        self.assertEqual(len(self.calls), 1)

    async def test_transient_description_error_does_not_fault_durable_transport(self):
        from shs_core.command_transport import CommandNotSent
        self.configure_ev()
        self.service.import_limit_w = 15000
        self.rows['number.ev']['state'] = 'unavailable'
        with self.assertRaises(CommandNotSent):
            await self.native('unavailable', 'ev', 'switch.ev', 'turn_on')
        self.assertIsNone(self.physical.native_executor.transport.fault)
        self.rows['number.ev']['state'] = '16'
        await self.native('recovered', 'ev', 'switch.ev', 'turn_on')
        self.assertEqual(len(self.calls), 1)

    async def test_equal_stale_reading_requires_an_actual_reassertion(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        await self.native('start', 'ev', 'switch.ev', 'turn_on')
        self.assertEqual(self.rows['switch.ev']['state'], 'off')
        self.assertTrue(self.physical.native_executor.requires_command('switch.ev','off'))
        self.assertFalse(self.physical.native_executor.requires_command('switch.ev','on'))

    async def test_stale_high_current_cannot_exempt_a_new_ev_increase(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        self.rows['switch.ev']['state'] = 'on'
        await self.native('lower-current', 'ev', 'number.ev', 'set_value', 6)
        self.rows['sensor.house']['state'] = '13000'
        with self.assertRaises(ControlDeadlineError):
            await self.native('higher-current', 'ev', 'number.ev', 'set_value', 10)
        self.assertEqual(len(self.calls),1)

    async def test_cold_cache_load_retains_accepted_demand(self):
        self.configure_ev()
        self.service.import_limit_w = 15000
        await self.native('start', 'ev', 'switch.ev', 'turn_on')
        self.source.capacity=empty_capacity()
        await self.source.refresh_capacity()
        self.assertEqual(self.source.import_required(),12040)

    async def test_switch_off_still_sends_when_current_is_unavailable_without_freeing_pending_demand(self):
        self.configure_ev()
        self.service.import_limit_w=15000
        await self.native('start','ev','switch.ev','turn_on')
        self.rows['number.ev']['state']='unavailable'
        await self.native('stop','ev','switch.ev','turn_off')
        self.assertEqual(len(self.calls),2)
        ev = next(row for key,row in self.source.capacity['devices'].items() if key.startswith('ev@'))
        self.assertEqual(capacity_bound(ev),11040)

    async def test_enabled_mapped_load_keeps_its_rating_during_zero_power_readings(self):
        self.configure_ev()
        self.service.import_limit_w=15000
        options=self.source.configuration.options()
        options['device_control_mappings']['pool']={'control_type':'switch_schedule',
            'actuator_entity_ids':['switch.pool'],'power':2000}
        options['device_modes']['pool'] = 'controlling'
        self.source.configuration.options=lambda:deepcopy(options)
        self.rows['switch.pool']={'state':'on','attributes':{}}
        self.rows['sensor.house']['state']='14000'
        self.rows['select.mode']['state']='Command Charging (PV First)'
        with self.assertRaises(ControlDeadlineError):
            await self.native('battery-extra','battery','number.charge','set_value',1)
        self.assertFalse(self.calls)

    async def test_stopping_retains_accepted_current_for_the_next_start(self):
        self.configure_ev()
        self.service.import_limit_w=15000
        self.rows['number.ev']['state']='6'
        await self.native('set-current','ev','number.ev','set_value',16)
        await self.native('stop','ev','switch.ev','turn_off')
        for entity in ('switch.ev','sensor.ev'):
            await self.stream.capture('observation',{'entity_id':entity,**deepcopy(self.rows[entity])})
        await self.source.refresh_capacity()
        self.rows['sensor.house']['state']='5000'
        self.assertTrue(self.source.requires_command('number.ev',6))
        with self.assertRaises(ControlDeadlineError):
            await self.native('restart','ev','switch.ev','turn_on')
        self.assertEqual(len(self.calls),2)

    async def test_grid_first_and_unsupported_automatic_modes_do_not_create_free_headroom(self):
        for mode in ('Command Charging (Grid First)','Time of Use'):
            self.configure_ev()
            self.service.import_limit_w=15000
            self.rows['select.mode']['attributes']['options'].append(mode)
            self.rows['select.mode']['state']=mode
            self.rows['number.charge']['state']='4'
            with self.assertRaises(ControlDeadlineError):
                await self.native('ev-'+mode,'ev','switch.ev','turn_on')
        self.assertFalse(self.calls)

    async def test_entering_charging_mode_with_positive_native_ceiling_always_checks_budget(self):
        self.configure_ev()
        self.service.import_limit_w=15000
        self.rows['select.mode']['attributes']['options'].append('Time of Use')
        self.rows['select.mode']['state']='Time of Use'
        self.rows['number.charge']['state']='3'
        self.rows['sensor.house']['state']='13000'
        with self.assertRaises(ControlDeadlineError):
            await self.native('force-charge','battery','select.mode','select_option','Command Charging (PV First)')
        self.assertFalse(self.calls)


class CurrentReductionTests(unittest.IsolatedAsyncioTestCase):
    setUp = verification.VerificationTests.setUp

    async def test_lower_current_does_not_wait_for_battery_release(self):
        self.options['device_modes']['$ev'] = 'controlling'
        await self.controller.async_start()
        self.controller.before_external_command = Mock(return_value=False)
        self.slot['ev_target_current_a'] = 6
        await self.controller.async_tick()
        self.assertEqual(float(self.states['number.current'].state), 6)
        self.assertEqual(self.states['switch.charge'].state, 'on')
        self.controller.before_external_command.assert_not_called()

    async def test_stale_equality_does_not_skip_an_outstanding_lowering_command(self):
        self.options['device_modes']['$ev'] = 'controlling'
        self.states['switch.charge'].state = 'off'
        self.slot['ev_target_current_a'] = 0
        self.controller.native_executor.capacity = SimpleNamespace(
            requires_command=lambda entity,value:entity == 'switch.charge' and value == 'off',
            check_command=lambda command:None,mark_dispatch=lambda command:None)
        await self.controller.async_start()
        self.assertIn(('switch.charge','off'),self.calls)


class FinalBatteryCheckTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = battery.BatteryGatewayTests.asyncSetUp
    send = battery.BatteryGatewayTests.send
    step = battery.BatteryGatewayTests.step

    async def test_limit_recheck_after_durable_prepare_refuses_changed_budget(self):
        allowed = True
        def check(command):
            if not allowed:
                raise ControlDeadlineError('house load increased during prepare')
        self.physical.native_executor.capacity = SimpleNamespace(check_command=check, mark_dispatch=lambda command:None)
        prepare = self.journal.prepare_command
        def load_increases(command, effect=None):
            nonlocal allowed
            result = prepare(command, effect)
            allowed = False
            return result
        self.journal.prepare_command = load_increases
        self.assertEqual((await self.step())['status'], 'not_sent')
        self.assertFalse(self.calls)


class DurableDemandTests(unittest.TestCase):
    def setUp(self):
        self.capacity = empty_capacity()
        self.rows = {}

    def effect(self, after, control='on'):
        return dict(device='ev',logical='ev',before_w=11040,after_w=after,possible_w=after,
            controls={'switch.ev':control},changed='switch.ev',sensor='sensor.ev',signed=False,
            scale=1,overhead_w=0,response_tolerance_w=0)

    def report(self, ordinal, entity, value):
        self.rows[entity] = (ordinal, dict(entity_id=entity,state=value,
            attributes={'unit_of_measurement':'W','state_class':'measurement'},
            last_reported='2026-10-17T00:00:00Z'))
        observe_capacity(self.capacity,ordinal,lambda key:self.rows.get(key,(0,None)))

    def test_manual_ev_stop_releases_settled_capacity_after_both_readings(self):
        prepare_capacity(self.capacity,'on',self.effect(11040),10)
        dispatch_capacity(self.capacity,'on',10)
        finish_capacity(self.capacity,'on','service_returned')
        self.report(11,'switch.ev','on')
        self.report(12,'sensor.ev','11040')
        row=self.capacity['devices']['ev']
        self.assertEqual(capacity_bound(row),11040)
        self.report(13,'switch.ev','off')
        self.assertEqual(capacity_bound(row),11040)
        self.report(14,'sensor.ev','0')
        self.assertEqual(capacity_bound(row),0)
        self.assertEqual(required_import(4000, [(0,capacity_bound(row))]),4000)

    def test_acknowledged_ev_reduction_settles_with_power_above_nominal(self):
        for measured in (3600, 4000):
            with self.subTest(measured=measured):
                self.capacity = empty_capacity()
                self.rows.clear()
                self.report(1, 'switch.ev', 'on')
                for order, amps in ((10, 16), (20, 5)):
                    effect = self.effect(690 * amps)
                    effect['controls']['number.ev'] = amps
                    effect['changed'] = 'number.ev'
                    command = str(order)
                    prepare_capacity(self.capacity, command, effect, order)
                    dispatch_capacity(self.capacity, command, order)
                    finish_capacity(self.capacity, command, 'service_returned')
                    self.report(order + 1, 'number.ev', str(amps))
                    self.report(order + 2, 'sensor.ev', '11040')

                row = self.capacity['devices']['ev']
                self.assertEqual(capacity_bound(row), 11040, 'An old high draw still holds its reservation')
                self.report(23, 'sensor.ev', str(measured))
                self.assertEqual(capacity_bound(row), 3450)
                self.assertEqual(required_import(measured + 2000, [(measured, capacity_bound(row))]), measured + 2000)

    def test_restored_counter_aliases_keep_only_proven_settlement_and_all_uncertain_effects(self):
        for status, witnessed, expected in (('uncertain', None, 4000),
                                             ('uncertain', 17, 0),
                                             ('service_returned', None, 0)):
            with self.subTest(status=status, witnessed=witnessed):
                on = {**self.effect(4000), 'device':'device:old_counter@switch.water',
                      'logical':'device:old_counter', 'controls':{'switch.water':'on'},
                      'changed':'switch.water', 'sensor':'sensor.water'}
                off = {**on, 'device':'device:new_counter@switch.water',
                       'logical':'device:new_counter', 'controls':{'switch.water':'off'},
                       'after_w':0, 'possible_w':0}
                # Existing journals can have two rows for the same actuator.
                # The later OFF is physically confirmed. A never-witnessed
                # uncertain ON can still arrive and must retain its full bound.
                capacity = {'schema':1, 'revision':5, 'devices':{
                    on['device']:{'effects':{'on':{**on, 'peak_w':4000, 'order':15,
                        'status':status, 'witnessed':witnessed, 'dispatch_through':15}},
                        'settled':{**on, 'after_w':3000, 'order':10, 'confirmed':12}},
                    off['device']:{'effects':{}, 'settled':{**off, 'order':20, 'confirmed':22}},
                }}
                canonicalize_capacity(capacity)
                identity = capacity_key('device:new_counter', ('switch.water',))
                self.assertEqual(list(capacity['devices']), [identity])
                row = capacity['devices'][identity]
                self.assertEqual(row['settled']['after_w'], 0)
                self.assertEqual(capacity_bound(row), expected)
                revision = capacity['revision']
                self.assertIs(canonicalize_capacity(capacity), capacity)
                self.assertEqual(capacity['revision'], revision)
        self.assertNotEqual(capacity_key('device:new_counter', ('switch.other_water',)), identity)

    def test_successful_reduction_waits_for_native_and_physical_response(self):
        self.report(9,'sensor.ev','5520')
        prepare_capacity(self.capacity,'off',self.effect(0,'off'),10)
        dispatch_capacity(self.capacity,'off',10)
        finish_capacity(self.capacity,'off','service_returned')
        self.report(11,'switch.ev','off')
        self.assertEqual(capacity_bound(self.capacity['devices']['ev']),11040)
        self.report(12,'sensor.ev','unavailable')
        self.assertEqual(capacity_bound(self.capacity['devices']['ev']),11040)
        self.report(13,'sensor.ev','0')
        self.assertEqual(capacity_bound(self.capacity['devices']['ev']),0)

    def test_successful_ev_stop_reconciles_when_meter_reaches_zero_before_dispatch(self):
        # The car stops drawing power before SHS dispatches charger OFF.
        # A meter that only reports changes may never repeat the zero.
        start = {**self.effect(5520), 'controls': {'switch.ev': 'on', 'number.ev': 8}}
        prepare_capacity(self.capacity, 'on', start, 10)
        dispatch_capacity(self.capacity, 'on', 10)
        finish_capacity(self.capacity, 'on', 'service_returned')
        self.report(11, 'switch.ev', 'on')
        self.report(12, 'number.ev', '8')
        self.report(13, 'sensor.ev', '5520')
        self.report(14, 'sensor.ev', '0')
        stop = {**start, 'before_w': 5520, 'after_w': 0, 'possible_w': 0,
                'controls': {'switch.ev': 'off', 'number.ev': 8},
                'acknowledgements': {'switch.ev': 'off'}}
        prepare_capacity(self.capacity, 'off', stop, 15)
        dispatch_capacity(self.capacity, 'off', 15)
        finish_capacity(self.capacity, 'off', 'service_returned')
        row = self.capacity['devices']['ev']
        self.assertEqual(capacity_bound(row), 5520)
        self.report(16, 'switch.ev', 'off')
        self.assertFalse(row['effects'])
        self.assertEqual(capacity_bound(row), 0)

    def test_switch_off_accepts_zero_draw_reported_before_acknowledgement(self):
        effect = {**self.effect(0, 'off'), 'device': 'device@switch.heater', 'logical': 'device:heater',
                  'before_w': 2008, 'controls': {'switch.heater': 'off'},
                  'changed': 'switch.heater', 'sensor': 'sensor.heater'}
        prepare_capacity(self.capacity, 'off', effect, 10)
        self.report(11, 'sensor.heater', '0')
        dispatch_capacity(self.capacity, 'off', 11)
        finish_capacity(self.capacity, 'off', 'service_returned')
        self.report(12, 'switch.heater', 'off')
        row = self.capacity['devices'][effect['device']]
        self.assertEqual(capacity_bound(row), 2008, 'The pre-dispatch meter reading cannot confirm the stop')

        self.report(13, 'switch.heater', 'on')
        self.report(14, 'sensor.heater', '0')
        self.assertEqual(capacity_bound(row), 2008, 'The switch must also acknowledge the stop')
        self.report(15, 'switch.heater', 'off')
        self.assertEqual(capacity_bound(row), 0)

    def test_attributed_thermostat_settles_with_later_shared_circuit_reading(self):
        effect = {**self.effect(1000), 'device':'room', 'logical':'device:room',
                  'changed':'climate.room', 'controls':{'climate.room':22},
                  'sensor':'sensor.circuit','draw_power_w':1000}
        prepare_capacity(self.capacity,'heat',effect,10)
        self.report(11,'sensor.circuit','3000')
        dispatch_capacity(self.capacity,'heat',11)
        finish_capacity(self.capacity,'heat','service_returned')
        self.rows['climate.room'] = (12, {'entity_id':'climate.room','state':'heat',
            'attributes':{'temperature':22,'hvac_action':'heating'}})
        observe_capacity(self.capacity,12,lambda key:self.rows.get(key,(0,None)))
        row = self.capacity['devices']['room']
        self.assertIn('heat',row['effects'])
        self.report(13,'sensor.circuit','4000')
        self.assertFalse(row['effects'])
        self.assertEqual(row['settled']['after_w'],1000)

    def test_control_acknowledgement_without_power_cannot_free_ev_capacity(self):
        effect=self.effect(0,'off');effect['sensor']=None
        prepare_capacity(self.capacity,'off',effect,10)
        dispatch_capacity(self.capacity,'off',10)
        finish_capacity(self.capacity,'off','service_returned')
        self.report(11,'switch.ev','off')
        self.assertEqual(capacity_bound(self.capacity['devices']['ev']),11040)

    def test_never_observed_uncertain_higher_write_survives_later_off_and_restart(self):
        prepare_capacity(self.capacity,'on',self.effect(11040),10)
        dispatch_capacity(self.capacity,'on',10)
        finish_capacity(self.capacity,'on','uncertain')
        prepare_capacity(self.capacity,'off',self.effect(0,'off'),20)
        dispatch_capacity(self.capacity,'off',20)
        finish_capacity(self.capacity,'off','service_returned')
        # Serializing the exact record is the restart path; no new evidence.
        import json
        self.capacity=json.loads(json.dumps(self.capacity))
        self.report(21,'switch.ev','off')
        self.report(22,'sensor.ev','0')
        self.assertEqual(capacity_bound(self.capacity['devices']['ev']),11040)

    def test_witnessed_uncertain_write_can_be_superseded_by_proven_lower_command(self):
        prepare_capacity(self.capacity,'on',self.effect(11040),10)
        dispatch_capacity(self.capacity,'on',10)
        finish_capacity(self.capacity,'on','uncertain')
        self.report(11,'switch.ev','on')
        self.report(12,'sensor.ev','10000')
        prepare_capacity(self.capacity,'off',self.effect(0,'off'),20)
        dispatch_capacity(self.capacity,'off',20)
        finish_capacity(self.capacity,'off','service_returned')
        self.report(21,'switch.ev','off')
        self.report(22,'sensor.ev','0')
        self.assertEqual(capacity_bound(self.capacity['devices']['ev']),0)


class RatingCorrectionTests(unittest.TestCase):
    def test_sensor_mapping_needs_no_maximum_configuration_and_keeps_house_meter_correction(self):
        from household_fixture import Rig
        from test_planning import device
        from shs_core.discovery import CatalogState, DiscoveryCatalog
        from shs_core.configuration_schema import save_device, prepare_options, validate_mapping_keys
        from shs_core.configuration_view import execution_device_views
        from shs_core.operating_modes import execution_mode_options
        key = 'water'
        model = device(key,'hot_water','permit_inhibit')
        states = {'switch.water':dict(state='off',attributes={}),
            'sensor.water':dict(state='0',attributes={'unit_of_measurement':'W','state_class':'measurement'}),
            'sensor.house':dict(state='1000',attributes={'unit_of_measurement':'W','state_class':'measurement'})}
        mapping = dict(control_type='permit_inhibit',actuator_entity_ids=['switch.water'],power='sensor.water')
        options = dict(battery_enabled=False,pool_enabled=False,ev_enabled=False,
            device_modes={key:'control_verification'},device_control_mappings={key:mapping})
        rig = Rig(options=options)
        rig.household.controller = SimpleNamespace(status={})
        catalog = DiscoveryCatalog({entity:CatalogState(entity,**row) for entity,row in states.items()}, {},59,18)
        names = {key:key for key in states}
        def view():
            return execution_device_views(catalog,dict(entity_names=names,area_names={},entity_areas={}),
                options,dict(devices=[model],home={}),rig.household,include_suggestions=False)[0]
        invalid = view()
        self.assertEqual(set(invalid['field_errors']),{'house_consumption_power_entity'})
        self.assertNotIn('maximum_power_w', {field['key'] for field in invalid['fields']})
        with self.assertRaises(ValueError):
            execution_mode_options(options,[invalid],key,'controlling')
        options = prepare_options(options,{'house_consumption_power_entity':'sensor.house'},states.get)
        options = save_device(options,key,mapping,model,states.get,
            entity_names=names,area_names={},entity_area_ids={})
        ready = view()
        self.assertEqual(ready['field_errors'],{})
        self.assertIsNone(ready['permission']['reason'])
        self.assertFalse(ready['permission']['enabled'])
        self.assertEqual(execution_mode_options(options,[ready],key,'controlling')['device_modes'][key],'controlling')
        with self.assertRaisesRegex(ValueError, 'unknown device fields: maximum_power_w'):
            validate_mapping_keys({**mapping,'maximum_power_w':3000})


class DispatchFenceTests(unittest.TestCase):
    setUp = DurableDemandTests.setUp
    effect = DurableDemandTests.effect
    report = DurableDemandTests.report
    def test_reports_queued_during_prepare_cannot_confirm_a_later_dispatch(self):
        prepare_capacity(self.capacity,'off',self.effect(0,'off'),10)
        self.report(11,'switch.ev','off')
        self.report(12,'sensor.ev','0')
        dispatch_capacity(self.capacity,'off',12)
        finish_capacity(self.capacity,'off','service_returned')
        observe_capacity(self.capacity,13,lambda key:self.rows.get(key,(0,None)))
        self.assertEqual(capacity_bound(self.capacity['devices']['ev']),11040)
        self.report(14,'switch.ev','off')
        self.report(15,'sensor.ev','0')
        self.assertEqual(capacity_bound(self.capacity['devices']['ev']),0)

    def test_retained_older_uncertain_effect_cannot_replace_newer_confirmed_controls(self):
        prepare_capacity(self.capacity,'on',self.effect(11040),10)
        dispatch_capacity(self.capacity,'on',10)
        finish_capacity(self.capacity,'on','uncertain')
        prepare_capacity(self.capacity,'off',self.effect(0,'off'),20)
        dispatch_capacity(self.capacity,'off',20)
        finish_capacity(self.capacity,'off','service_returned')
        self.report(21,'switch.ev','off')
        self.report(22,'sensor.ev','0')
        self.assertEqual(commanded_controls(self.capacity,'ev'),{'switch.ev':'off'})
        self.assertEqual(capacity_bound(self.capacity['devices']['ev']),11040)


class PowerPeakTests(unittest.TestCase):
    def test_only_positive_power_samples_raise_the_retained_peak(self):
        from shs_core.grid_capacity import observe_power_peak, device_power_bound
        peaks = {}
        def observe(value, unit='W'):
            return observe_power_peak(peaks, dict(entity_id='sensor.pool',state=value,
                attributes={'unit_of_measurement':unit}))
        self.assertTrue(observe('2.5','kW'))
        for value, unit in [('0','W'),('1','W'),('unavailable','W'),('nan','W'),('inf','W'),
                            ('-3000','W'),('9','kWh'),(True,'W')]:
            self.assertFalse(observe(value,unit))
        self.assertEqual(device_power_bound({'power':'sensor.pool'},peaks),2500)
        self.assertEqual(device_power_bound({'power':2000},peaks),2000)
        self.assertIsNone(device_power_bound({'power':'sensor.other'},peaks))
        self.assertIsNone(device_power_bound({'maximum_power_w':9999},peaks))


    def test_setting_peaks_bound_by_the_current_value_and_fall_back_to_any_setting(self):
        from shs_core.grid_capacity import observe_power_peak, observe_setting_peak, device_power_bound
        peaks = {}
        row = dict(entity_id='sensor.pool',state='3.1',attributes={'unit_of_measurement':'kW'})
        observe_power_peak(peaks, row)
        self.assertTrue(observe_setting_peak(peaks, row, 'number.setting', '12.0'))
        self.assertFalse(observe_setting_peak(peaks, {**row,'state':'3000','attributes':{'unit_of_measurement':'W'}},
                                              'number.setting', '12'))
        for setting in ('unavailable', None, True, 'nan'):
            self.assertFalse(observe_setting_peak(peaks, row, 'number.setting', setting))
        peaks['sensor.pool'] = 5000
        mapping = {'power':'sensor.pool','power_setting_entity_id':'number.setting'}
        self.assertEqual(device_power_bound(mapping, peaks, '12'), 3100)
        self.assertEqual(device_power_bound(mapping, peaks, '12.0'), 3100)
        self.assertEqual(device_power_bound(mapping, peaks, '8'), 5000)
        self.assertEqual(device_power_bound(mapping, peaks, 'unavailable'), 5000)
        self.assertEqual(device_power_bound({'power':'sensor.pool'}, peaks, '12'), 5000)


class NativePowerHistoryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = metadata.MetadataTests.asyncSetUp
    configure_ev = LiveImportTests.configure_ev
    native = LiveImportTests.native

    def configure_pool(self):
        self.configure_ev()
        self.physical.observation_changed = asyncio.Event()
        options = self.source.configuration.options()
        options['device_control_mappings']['pool'] = dict(control_type='switch_schedule',
            actuator_entity_ids=['switch.pool'],power='sensor.pool')
        self.source.configuration.options = lambda:deepcopy(options)
        self.rows['switch.pool'] = dict(state='off',attributes={})
        self.rows['sensor.pool'] = dict(entity_id='sensor.pool',state='0',
            last_reported=self.rows['sensor.house']['last_reported'],
            attributes={'unit_of_measurement':'W','state_class':'measurement'})
        self.source.report = lambda entity,*args,**kwargs:self.rows.get(entity)
        self.source.history = SimpleNamespace(power_peaks=AsyncMock(return_value={'sensor.pool':4000}))
        self.service.import_limit_w = 15000

    async def test_history_peak_checks_idle_sensor_at_dispatch_without_history_io(self):
        self.configure_pool()
        self.source.collect_power_history()
        await asyncio.gather(*self.tasks)
        self.source.history.power_peaks.assert_awaited_once_with({'sensor.ev','sensor.pool'})
        self.assertEqual(self.source.power_peaks['sensor.pool'],4000)
        self.source.history.power_peaks.side_effect = AssertionError('dispatch must not read Recorder')
        self.rows['sensor.house']['state']='12000'
        with self.assertRaisesRegex(ControlDeadlineError,'16000 W required'):
            await self.native('peak-pool','device:pool','switch.pool','turn_on')
        self.assertFalse(self.calls)
        self.source.collect_power_history()
        self.assertFalse(self.source.power_history_pending)

    async def test_group_membership_edit_rebuilds_import_reservation_without_a_restart(self):
        self.configure_pool()
        groups = {
            'sensor.pool': {'type':'sum', 'entities':['sensor.phases','sensor.heat_pump']},
            'sensor.phases': {'type':'sum', 'entities':['phase1-id','sensor.phase2']},
        }
        er = self.source.sum_power_members.__globals__['er']
        er.async_resolve_entity_id = lambda registry,ref: 'sensor.phase1' if ref == 'phase1-id' else ref
        er.async_get(self.hass).async_get = lambda entity: (
            SimpleNamespace(platform='group', config_entry_id=entity) if entity in groups else None)
        self.hass.config_entries = SimpleNamespace(
            async_get_entry=lambda key:SimpleNamespace(domain='group',options=groups[key]))
        self.source.execution_source = lambda entity:False
        archived = {'sensor.pool':4692, 'sensor.phase1':1589, 'sensor.phase2':1615,
                    'sensor.heat_pump':1488, 'sensor.phase3':0}
        self.source.history.power_peaks.side_effect = lambda keys: {k:archived.get(k) for k in keys}
        await self.stream.call('save_record', 'power_peaks', {'sensor.pool':4692})
        await self.source.refresh_capacity()
        self.source.collect_power_history()
        await asyncio.gather(*self.tasks)
        self.source.history.power_peaks.assert_awaited_once_with(
            {'sensor.ev','sensor.phase1','sensor.phase2','sensor.heat_pump'})
        self.rows['sensor.house']['state'] = '11500'
        with self.assertRaisesRegex(ControlDeadlineError, '16192 W required'):
            await self.native('old-members','device:pool','switch.pool','turn_on')

        # Include an existing confirmed reservation with the old combined rating.
        identity = capacity_key('device:pool', ('switch.pool',))
        settled = {'device':identity, 'logical':'device:pool', 'owner':'device:pool',
                   'controls':{'switch.pool':'on'}, 'sensor':'sensor.pool', 'order':1, 'after_w':4692}
        row = {'settled':settled, 'effects':{}}
        self.source.install_capacity({**empty_capacity(), 'devices':{identity:row},
                                      'revision':self.source.capacity['revision'] + 1})
        self.source.heating_waiting.add('device:pool')
        groups['sensor.pool']['entities'] = ['sensor.phases','sensor.phase3']
        self.hass.listeners['config_entry_changed'][0](
            'updated', self.hass.config_entries.async_get_entry('sensor.pool'))
        await asyncio.gather(*self.tasks)
        self.source.history.power_peaks.assert_awaited_with({'sensor.phase3'})
        self.assertNotIn('sensor.heat_pump', self.source.power_entities)
        self.assertGreater(self.service.updates['heating_capacity'], 0)
        self.assertEqual(self.journal.load_record('power_peaks')['sensor.pool'], 4692)
        self.assertEqual(self.journal.load_record('power_peaks')['sensor.phase3'], 0)
        self.assertEqual(self.source.import_required(), 14704)
        self.assertEqual(self.source.native_load_bounds()['sensor.pool'], 3204)
        self.assertFalse(self.calls)

        effect = self.source.describe_import('device:pool','switch.pool','on')
        preview = deepcopy(self.source.capacity)
        prepare_capacity(preview, 'new-members', effect, 2)
        self.assertEqual(preview['devices'][identity]['effects']['new-members']['peak_w'], 3204)
        row['effects']['still-in-flight'] = {'peak_w':4800}
        self.assertEqual(self.source.reserved_power_bound(row), 4800)

    async def test_higher_replaceable_report_during_history_scan_is_durable(self):
        self.configure_pool()
        started, finish = asyncio.Event(), asyncio.Event()
        async def read(_entities):
            started.set()
            await finish.wait()
            return {'sensor.pool':3000}
        self.source.history.power_peaks.side_effect=read
        self.source.collect_power_history()
        await started.wait()
        self.source.execution_source=lambda entity:False
        self.source.entities.add('sensor.pool')
        self.rows['sensor.pool']['state']='5000'
        self.hass.fire('state_reported',entity_id='sensor.pool',new_state=SimpleNamespace(attributes={}))
        self.rows['sensor.pool']['state']='0'
        finish.set()
        await asyncio.gather(*self.tasks)
        await self.stream.queue.join()
        self.assertEqual(self.source.power_peaks['sensor.pool'],5000)
        self.assertEqual(self.journal.load_record('power_peaks')['sensor.pool'],5000)
        self.assertEqual(self.source.intake_counts['ordered'],1)
        self.assertFalse(self.calls)

    async def test_retained_owned_mapping_uses_its_sensor_peak_after_remapping(self):
        self.configure_pool()
        options=self.source.configuration.options()
        options['device_modes']['pool'] = 'controlling'
        self.physical.ownership.records['device:pool']=dict(options=deepcopy(options),
            originals={'switch.pool':'off'},last_commands={})
        options['device_control_mappings'].pop('pool')
        self.source.configuration.options=lambda:deepcopy(options)
        self.source.power_peaks={'sensor.pool':5000}
        self.rows['switch.pool']['state']='on'
        self.rows['sensor.house']['state']='1000'
        self.assertIn('sensor.pool',self.source.power_history_sources())
        self.assertEqual(self.source.import_required(),6000)

    async def test_missing_history_is_runtime_source_error_and_off_stays_available(self):
        self.configure_pool()
        from shs_core.device_operations import PowerHistoryError
        from shs_core.device_operations import correction_details
        with self.assertRaises(PowerHistoryError) as error:
            self.source.describe_import('device:pool','switch.pool','on')
        self.assertEqual(correction_details(error.exception)['fix'],{'kind':'entity','entity_id':'sensor.pool'})
        await self.native('pool-off-without-history','device:pool','switch.pool','turn_off')
        self.assertEqual(len(self.calls),1)

    async def test_positive_startup_sample_is_durable_before_recorder_can_answer(self):
        self.configure_pool()
        self.rows['sensor.pool']['state']='2500'
        started=asyncio.Event()
        async def blocked(_entities):
            started.set()
            await asyncio.Event().wait()
        self.source.history.power_peaks.side_effect=blocked
        self.source.collect_power_history()
        await started.wait()
        self.assertEqual(self.journal.load_record('power_peaks')['sensor.pool'],2500)
        self.tasks[-1].cancel()
        await asyncio.gather(*self.tasks,return_exceptions=True)
        self.source.power_peaks={}
        await self.source.refresh_capacity()
        self.assertEqual(self.source.power_peaks['sensor.pool'],2500)

    def configure_pool_setting(self):
        self.configure_pool()
        options = self.source.configuration.options()
        options['device_control_mappings']['pool']['power_setting_entity_id'] = 'number.pool_setting'
        options['device_modes']['pool'] = 'controlling'
        self.source.configuration.options = lambda:deepcopy(options)
        self.rows['number.pool_setting'] = dict(state='12.0',attributes={'unit_of_measurement':'kW'})
        self.source.history.setting_power_peaks = AsyncMock(
            return_value={'sensor.pool@number.pool_setting=12':3100})

    async def test_setting_peaks_are_seeded_from_history_and_raised_by_live_reports(self):
        self.configure_pool_setting()
        self.source.collect_power_history()
        await asyncio.gather(*self.tasks)
        self.source.history.setting_power_peaks.assert_awaited_once_with({('sensor.pool','number.pool_setting')})
        self.assertEqual(self.source.power_peaks['sensor.pool@number.pool_setting=12'],3100)
        self.assertEqual(self.journal.load_record('power_peaks')['sensor.pool@number.pool_setting=12'],3100)
        self.source.execution_source=lambda entity:False
        self.source.entities.add('sensor.pool')
        self.rows['sensor.pool']['state']='3300'
        self.hass.fire('state_reported',entity_id='sensor.pool',new_state=SimpleNamespace(attributes={}))
        await asyncio.gather(*self.tasks)
        await self.stream.queue.join()
        self.assertEqual(self.source.power_peaks['sensor.pool@number.pool_setting=12'],3300)
        self.assertEqual(self.journal.load_record('power_peaks')['sensor.pool@number.pool_setting=12'],3300)
        self.assertEqual(self.source.power_peaks['sensor.pool'],4000)
        self.rows['switch.pool']['state']='on'
        self.rows['sensor.pool']['state']='3000'
        self.rows['sensor.house']['state']='5000'
        self.assertEqual(self.source.import_required(),5300)

    async def test_history_failure_retries_without_blocking_native_startup(self):
        self.configure_pool()
        self.source.history.power_peaks.side_effect=[RuntimeError('Recorder busy'),{'sensor.pool':4000}]
        with patch.dict(self.source.collect_power_history.__globals__,
                RetryBackoff=lambda:SimpleNamespace(next=lambda:0,reset=lambda:None)):
            with self.assertLogs(level='ERROR') as logs:
                self.source.collect_power_history()
                await asyncio.gather(*self.tasks)
        self.assertIn('Recorder busy',logs.output[0])
        self.assertEqual(self.source.power_peaks['sensor.pool'],4000)
        self.assertEqual(self.source.history.power_peaks.await_count,2)
        self.assertFalse(self.calls)

    async def test_missing_peak_is_transported_with_retry_deadline_and_recovers_same_slot(self):
        import test_controller as fixtures
        from test_device_gateway import MemoryOperations
        from command_fixture import controller_inputs
        from shs_core.device_gateway import DeviceGateway
        pool=fixtures.ControllerTests();pool.setUp()
        pool.options['device_modes']['$pool']='controlling'
        canonical=self.source.configuration.options()
        canonical['device_control_mappings']=deepcopy(pool.options['device_control_mappings'])
        mapping=next(iter(canonical['device_control_mappings'].values()))
        mapping['power']='sensor.pool_power'
        self.source.configuration.options=lambda:deepcopy(canonical)
        self.source.report=lambda entity:self.rows.get(entity) or (
            dict(entity_id=entity,state=pool.hass.states.get(entity).state,
                 attributes=pool.hass.states.get(entity).attributes)
            if pool.hass.states.get(entity) else None)
        self.rows['select.mode']['state']='Standby'
        self.rows['number.charge']['state']='0'
        self.rows['sensor.battery']['state']='0'
        gateway=DeviceGateway(controller_inputs(pool.hass),pool.controller.options,pool.store,
            pool.controller.native_executor,authorize=lambda intent:None,
            before_external=self.source.external_ready,operations=MemoryOperations())
        await gateway.load()
        request=dict(request_id='missing-peak',device='pool',operation='apply',
            configuration_revision=1,policy_revision=1,headroom_reserved=True,
            parameters=dict(start=metadata.datetime.now(metadata.timezone.utc).isoformat(),heating_w=3300,
                pool_permitted=True,stop_temperature_c=30,models=pool.coordinator.optimisation_plan['device_models']))
        pending=await gateway.perform(request)
        self.assertEqual(pending['error']['kind'],'observation')
        self.assertEqual(pending['error']['entity'],'sensor.pool_power')
        self.assertTrue(pending['deadlines'])
        self.assertFalse(pool.calls)
        self.source.power_peaks['sensor.pool_power']=4000
        self.rows['sensor.pool_power']=dict(state='0',attributes={'unit_of_measurement':'W','state_class':'measurement'},
            last_reported=self.rows['sensor.house']['last_reported'])
        self.assertLessEqual(self.source.import_required(),self.service.import_limit_w)
        completed=await gateway.perform({**request,'request_id':'history-ready'})
        self.assertIsNone(completed['error'])
        self.assertEqual(pool.calls,[('switch.pool','on')])


class RecorderPeakTests(unittest.IsolatedAsyncioTestCase):
    async def test_recorder_aggregates_the_complete_history_in_watts(self):
        import logging
        from test_execution_mode_select import load_adapter
        from shs_core.household_ports import HouseholdReadError
        calls=[]
        async def execute(function):
            return function()
        def aggregate(hass,start,end,entity,kinds,units):
            calls.append((start,end,entity,kinds,units))
            return {'max':4321.5,'mean':12.0}
        adapter=load_adapter('recorder_source.py',dict(logging=logging,
            get_instance=lambda hass:SimpleNamespace(async_add_executor_job=execute),
            statistic_during_period=aggregate,HomeAssistantError=RuntimeError,HouseholdReadError=HouseholdReadError))
        result=await adapter.RecorderSource(object()).power_peaks({'sensor.pool'})
        self.assertEqual(result,{'sensor.pool':4321.5})
        self.assertEqual(calls,[(None,None,'sensor.pool',{'max'},{'power':'W'})])

    async def test_recorder_attributes_power_maxima_to_each_retained_setting_span(self):
        import logging
        from datetime import datetime, timedelta, timezone
        from test_execution_mode_select import load_adapter
        from shs_core.grid_capacity import positive_power, power_setting_value, setting_peak_key
        from shs_core.household_ports import HouseholdReadError
        now = datetime.now(timezone.utc)
        changes = [(now-timedelta(days=30),'8'), (now-timedelta(days=5),'12'), (now-timedelta(days=4),'12.0'),
                   (now-timedelta(days=3),'unavailable'), (now-timedelta(days=2),'12')]
        spans = []
        async def execute(function):
            return function()
        def states(hass,start,end,entities,**kwargs):
            self.assertEqual(entities,['number.setting'])
            self.assertTrue(kwargs['include_start_time_state'])
            return {'number.setting':[SimpleNamespace(state=value,last_changed=at) for at,value in changes]}
        def aggregate(hass,start,end,entity,kinds,units):
            spans.append((start,end))
            return {'max':{0:2000,1:3100,2:3300}[len(spans)-1]}
        adapter=load_adapter('recorder_source.py',dict(logging=logging,datetime=datetime,timedelta=timedelta,timezone=timezone,
            get_instance=lambda hass:SimpleNamespace(keep_days=10,async_add_executor_job=execute),
            get_significant_states=states,statistic_during_period=aggregate,HomeAssistantError=RuntimeError,
            HouseholdReadError=HouseholdReadError,positive_power=positive_power,power_setting_value=power_setting_value,
            setting_peak_key=setting_peak_key))
        result=await adapter.RecorderSource(object()).setting_power_peaks({('sensor.pool','number.setting')})
        self.assertEqual(result,{'sensor.pool@number.setting=8':2000,'sensor.pool@number.setting=12':3300})
        self.assertAlmostEqual((spans[0][1]-spans[0][0]).total_seconds(),timedelta(days=5).total_seconds(),delta=60)
        self.assertEqual(spans[1][1]-spans[1][0],timedelta(days=2))
        self.assertEqual(spans[1][0],changes[1][0])
        self.assertEqual(spans[2][0],changes[4][0])
