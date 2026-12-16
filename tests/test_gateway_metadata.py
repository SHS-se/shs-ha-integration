"""HA metadata events against the real battery fence, without installing HA."""
import asyncio
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from time import perf_counter, thread_time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import test_battery_gateway as battery_fixtures
from gateway_fixture import IDENTITY
from gateway_wire import filter_sources
from test_execution_mode_select import load_adapter
from shs_core.command_journal import OffTemperature
from shs_core.controller_inputs import configured_entity_ids
from shs_core.gateway_journal import digest, GatewayConflict
from shs_core.gateway_service import GatewayService
from shs_core.execution_configuration import ExecutionConfiguration
from shs_core.native_readings import power
from shs_core.grid_capacity import (battery_released, required_import, import_limit,
    empty_capacity, capacity_bound, commanded_controls, _current, EV_WATTS_PER_AMP, device_power_bound, observe_power_peak, observe_setting_peak, merge_power_peaks, capacity_key, house_meter_errors, HouseMeterError, GridCapacityConfigurationError, battery_import_bound, battery_discharge_ceiling, CHARGING_MODES)
from shs_core.device_commands import actuator_targets
from shs_core.device_controls import pool_control_mapping
from shs_core.device_draw import DrawBinding, HISTORY_WINDOW, REFRESH_INTERVAL, learn_device_draw
from shs_core.discovery import dashboard_meters, meter_room
from shs_core.operating_modes import device_mode
from shs_core.battery_mode import promised_credit_w
from shs_core.battery_supply import proportional_supply
from shs_core.connection_health import RetryBackoff
from shs_core.battery_native_adapter import SigenAdapter
from shs_core.native_numbers import service_watts, canonical_metadata, watts as native_watts
from shs_core.grid_capacity import capped_intention, ev_current_ceiling
from shs_core.device_gateway import DeviceIntent
from shs_core.gateway_journal import AdmissionPending
from shs_core.device_operations import ControlDeadlineError, ControlObservationError, HeatingDeferred, PowerHistoryError
from shs_core.native_commands import finite
from shs_core.source_admission import (validate_bindings, ordered, FACT_ATTRIBUTES, native_pool_idle, owned_device_sources,
    validate_pool_pause, temperature_available, temperature_metadata)

REGISTRY_UPDATED = 'entity_registry_updated'
CORE_CONFIG_UPDATE = 'core_config_updated'


class Hass:
    """The state machine, registries and bus the gateway source reads."""
    def __init__(self):
        self.config = SimpleNamespace(latitude=59, longitude=18, language='en', time_zone='Europe/Stockholm',
            units=SimpleNamespace(temperature_unit='°C'), internal_url='http://homeassistant.local:8123')
        self.names = {'switch.living_room_aircon':'Living room aircon'}
        self.areas = {}
        self.listeners = {}
        self.bus = SimpleNamespace(async_listen=self.listen)
        self.states = SimpleNamespace(get=lambda entity:None,
            async_all=lambda:[SimpleNamespace(entity_id=entity) for entity in self.names])

    def listen(self, event, handler, event_filter=None):
        self.listeners.setdefault(event, []).append(handler)
        return lambda:None

    def fire(self, event, **data):
        for handler in self.listeners[event]:
            handler(SimpleNamespace(event_type=event, data=data))


class MetadataTests(unittest.IsolatedAsyncioTestCase):
    async def test_vehicle_readiness_reads_only_the_durable_clock(self):
        clock = {'entity_id':'device_tracker.synthetic_vehicle', 'home':False, 'elapsed_seconds':7200}
        self.source.service.stream.call = AsyncMock(return_value=clock)
        result = await self.source.request('vehicle_readiness', {})
        self.assertEqual(result, clock)
        self.source.service.stream.call.assert_awaited_once_with('load_record', 'ev_readiness')
        with self.assertRaises(ValueError):
            await self.source.request('vehicle_readiness', {'entity':'device_tracker.other'})

    async def test_probe_topology_request_is_targeted_read_only(self):
        facts = {'sensor.air':{'companions':['sensor.humidity'],'cohort_key':None}}
        self.source.history = SimpleNamespace(probe_sources=AsyncMock(return_value=facts))
        result = await self.source.request('probe_sources', {'entities':['sensor.air']})
        self.assertEqual(result, facts)
        self.source.history.probe_sources.assert_awaited_once_with({'sensor.air'})
        with self.assertRaises(ValueError):
            await self.source.request('probe_sources', {'entities':'sensor.air'})

    async def test_metadata_cannot_reopen_admission_during_a_verification_save(self):
        started, finish = asyncio.Event(), asyncio.Event()
        async def persist(_):
            started.set()
            await finish.wait()
        current = self.source.configuration.options()
        settled = self.source.configuration.value
        configuration = ExecutionConfiguration(SimpleNamespace(async_save=persist),
            self.source.invalidate, self.source.capture_configuration)
        configuration.value = {**settled, 'options':current, 'verification_revisions':{}}
        self.source.configuration = configuration
        self.service.installation_pending = configuration.lock.locked
        self.physical.abandon_verification = AsyncMock()
        options = deepcopy(current)
        options['device_modes']['$battery'] = 'control_verification'
        revision = settled['revision'] + 1
        async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
            tasks.create_task(configuration.install(dict(expected_revision=settled['revision'],
                revision=revision, options=options, digest=digest(options))))
            await started.wait()
            self.service.invalidate_context()
            await self.source.refresh_configuration()
            self.assertTrue(self.service.admission_pending())
            self.assertEqual(self.source.options()['device_modes']['$battery'], 'controlling')
            finish.set()
        self.assertFalse(self.service.admission_pending())
        self.assertEqual(configuration.value['verification_revisions'], {'$battery':revision})

    async def test_remapped_device_shows_previous_relay_until_it_is_off(self):
        options = self.source.options()
        options['device_modes']['heater'] = 'control_verification'
        options['device_control_mappings']['heater'] = {
            'control_type':'switch_schedule','actuator_entity_ids':['switch.new_heater']}
        self.source.configuration.options = lambda:deepcopy(options)
        self.source.report = self.rows.get
        self.rows['switch.old_heater'] = {'state':'on', 'attributes':{}}
        self.rows['switch.new_heater'] = {'state':'off', 'attributes':{}}
        self.source.capacity['devices']['old-heater'] = {'effects':{}, 'settled':{
            'logical':'device:heater', 'controls':{'switch.old_heater':'on'}}}
        notices = self.source.control_notices([])
        self.assertIn('switch.new_heater is off', notices['device:heater'])
        self.assertIn('Previous control entities still active · switch.old_heater', notices['device:heater'])
        self.rows['switch.old_heater']['state'] = 'off'
        self.assertNotIn('switch.old_heater', self.source.control_notices([])['device:heater'])

    async def test_the_catalog_names_the_permanent_id_of_each_energy_dashboard_meter(self):
        """Synthetic entities. The app keeps a device's identity by this ID when its meter is renamed."""
        energy, power, gone = 'sensor.synthetic_heater_energy', 'sensor.synthetic_heater_power', 'sensor.synthetic_gone_energy'
        entries = {energy: SimpleNamespace(entity_id=energy, area_id=None, id='registry-heater', platform='synthetic'),
                   power: SimpleNamespace(entity_id=power, area_id=None, id='registry-power', platform='synthetic')}
        preferences = {'device_consumption': [{'stat_consumption': energy, 'stat_rate': power, 'name': 'Heater'},
                                              {'stat_consumption': gone}]}
        source_globals = self.source.request.__globals__
        registry = source_globals['er'].async_get(self.hass)
        registry.async_get = entries.get
        source_globals.update(async_get_manager=AsyncMock(return_value=SimpleNamespace(data=preferences)),
                              dashboard_meters=dashboard_meters)
        self.hass.states.async_all = lambda: []
        with patch.object(self.source, 'context', return_value={}), \
                patch.dict(source_globals, entity_area_id=lambda _hass, _entity: None):
            catalog = await self.source.request('catalog', {})
        self.assertEqual(catalog['meter_registry_ids'], {energy: 'registry-heater'})
        self.assertEqual(catalog['preferences']['device_consumption'][0]['name'], 'Heater')

    async def test_device_room_updates_the_exact_energy_dashboard_pair(self):
        energy, power = 'sensor.boiler_energy', 'sensor.boiler_power'
        separate = 'sensor.other_power'
        entries = {entity: SimpleNamespace(entity_id=entity, area_id=None)
                   for entity in (energy, power, separate)}
        self.hass.areas['laundry'] = 'Laundry'
        preferences = {'device_consumption': [{'stat_consumption': energy, 'stat_rate': power}]}
        source_globals = self.source.request.__globals__
        registry = source_globals['er'].async_get(self.hass)
        registry.async_get = entries.get
        def update(entity, *, area_id):
            entries[entity] = SimpleNamespace(entity_id=entity, area_id=area_id)
        registry.async_update_entity = Mock(side_effect=update)
        source_globals.update(async_get_manager=AsyncMock(return_value=SimpleNamespace(data=preferences)),
                              dashboard_meters=dashboard_meters)
        body = {'device_key': energy, 'meters': [energy, power], 'area_id': 'laundry'}
        with self.assertRaisesRegex(ValueError, 'meters changed'):
            await self.source.request('device_room', {**body, 'meters': [energy, separate]})
        with self.assertRaisesRegex(ValueError, 'existing Home Assistant room'):
            await self.source.request('device_room', {**body, 'area_id': 'removed'})
        self.assertEqual(registry.async_update_entity.call_count, 0)
        del entries[power]
        with self.assertRaisesRegex(ValueError, 'needs a Home Assistant entity'):
            await self.source.request('device_room', body)
        self.assertEqual(registry.async_update_entity.call_count, 0)
        entries[power] = SimpleNamespace(entity_id=power, area_id='garage')
        before = meter_room((energy, power), {k: v.area_id for k, v in entries.items()}, self.hass.areas)
        self.assertTrue(before['different_areas'])
        self.assertIsNone(before['area_id'])
        def fail_power(entity, *, area_id):
            if entity == power:
                raise RuntimeError('Registry rejected update')
            update(entity, area_id=area_id)
        registry.async_update_entity.side_effect = fail_power
        with self.assertRaisesRegex(RuntimeError, 'Registry rejected update'):
            await self.source.request('device_room', body)
        self.assertIsNone(entries[energy].area_id)
        registry.async_update_entity.reset_mock()
        registry.async_update_entity.side_effect = update
        await self.source.request('device_room', body)
        await self.source.request('device_room', body)
        self.assertEqual(registry.async_update_entity.call_count, 2)
        self.assertIsNone(entries[separate].area_id)
        after = meter_room((energy, power), {k: v.area_id for k, v in entries.items()}, self.hass.areas)
        self.assertEqual(after['area_name'], 'Laundry')

    async def test_compact_thermostat_reports_keep_native_action_and_both_temperatures(self):
        now = datetime.now(timezone.utc)
        state = SimpleNamespace(state='heat', attributes=dict(temperature=21, current_temperature=20.5,
            hvac_action='idle', target_temp_step=1, min_temp=5, max_temp=90, unrelated='omit'),
            last_changed=now, last_updated=now, last_reported=now, context=SimpleNamespace(id='native'))
        report = self.source.report('climate.bathroom', state, compact=True)
        self.assertEqual(report['attributes']['hvac_action'], 'idle')
        self.assertEqual(report['attributes']['temperature'], 21)
        self.assertEqual(report['attributes']['current_temperature'], 20.5)
        self.assertNotIn('unrelated', report['attributes'])

    async def asyncSetUp(self):
        await battery_fixtures.BatteryGatewayTests.asyncSetUp(self)
        self.hass = Hass()
        self.tasks = []
        def background(hass, work, name):
            self.tasks.append(asyncio.create_task(work, name=name))
        entry = SimpleNamespace(async_on_unload=lambda remove:None, async_create_background_task=background)
        passthrough = lambda function:function
        registry = SimpleNamespace(async_get=lambda entity:None)
        adapter = load_adapter('gateway.py', dict(asyncio=asyncio, finite=finite, service_watts=service_watts, canonical_metadata=canonical_metadata, native_watts=native_watts, capped_intention=capped_intention, ev_current_ceiling=ev_current_ceiling, DeviceIntent=DeviceIntent, AdmissionPending=AdmissionPending, digest=digest, datetime=datetime, timedelta=timedelta, timezone=timezone, json=json,
            asdict=asdict, DrawBinding=DrawBinding, HISTORY_WINDOW=HISTORY_WINDOW, REFRESH_INTERVAL=REFRESH_INTERVAL,
            learn_device_draw=learn_device_draw,
            logging=logging, Path=Path, perf_counter=perf_counter, thread_time=thread_time, GatewayConflict=GatewayConflict,
            callback=passthrough, vol=SimpleNamespace(Required=lambda key:key),
            websocket_api=SimpleNamespace(require_admin=passthrough, async_response=passthrough,
                websocket_command=lambda schema:passthrough),
            er=SimpleNamespace(async_get=lambda hass:registry, EVENT_ENTITY_REGISTRY_UPDATED=REGISTRY_UPDATED),
            dr=SimpleNamespace(EVENT_DEVICE_REGISTRY_UPDATED='device_registry_updated'),
            ar=SimpleNamespace(EVENT_AREA_REGISTRY_UPDATED='area_registry_updated'),
            async_dispatcher_connect=lambda hass,signal,handler:hass.listen(signal,handler),
            SIGNAL_CONFIG_ENTRY_CHANGED='config_entry_changed',
            EVENT_STATE_CHANGED='state_changed', EVENT_STATE_REPORTED='state_reported',
            EVENT_CORE_CONFIG_UPDATE=CORE_CONFIG_UPDATE,
            json_bytes=lambda value:json.dumps(value).encode(), json_loads=json.loads,
            entity_display_name_by_id=lambda hass:dict(hass.names), area_name_by_id=lambda hass:dict(hass.areas),
            entity_area_id_by_id=lambda hass:dict(getattr(hass, 'entity_areas', {})), RecorderSource=lambda hass:None,
            filter_sources=filter_sources, configured_entity_ids=configured_entity_ids, power=power, battery_released=battery_released,
            pool_control_mapping=pool_control_mapping,
            required_import=required_import, import_limit=import_limit, SigenAdapter=SigenAdapter,
            ControlDeadlineError=ControlDeadlineError, HeatingDeferred=HeatingDeferred, empty_capacity=empty_capacity, capacity_bound=capacity_bound,
            commanded_controls=commanded_controls, _current=_current, EV_WATTS_PER_AMP=EV_WATTS_PER_AMP, actuator_targets=actuator_targets, device_power_bound=device_power_bound, PowerHistoryError=PowerHistoryError,
            OffTemperature=OffTemperature, observe_power_peak=observe_power_peak, observe_setting_peak=observe_setting_peak, merge_power_peaks=merge_power_peaks, RetryBackoff=RetryBackoff, capacity_key=capacity_key, house_meter_errors=house_meter_errors,
            HouseMeterError=HouseMeterError, GridCapacityConfigurationError=GridCapacityConfigurationError, ControlObservationError=ControlObservationError,
            battery_import_bound=battery_import_bound, battery_discharge_ceiling=battery_discharge_ceiling, CHARGING_MODES=CHARGING_MODES, device_mode=device_mode,
            promised_credit_w=promised_credit_w, proportional_supply=proportional_supply))
        for key,value in dict(validate_bindings=validate_bindings,ordered=ordered,FACT_ATTRIBUTES=FACT_ATTRIBUTES,
                native_pool_idle=native_pool_idle,owned_device_sources=owned_device_sources,validate_pool_pause=validate_pool_pause,
                temperature_available=temperature_available,temperature_metadata=temperature_metadata).items():
            adapter.HomeAssistantSource.report.__globals__[key]=value
        from math import isfinite
        from shs_core import run_priority
        from shs_core.device_operations import heat_pump_by_mode
        from zoneinfo import ZoneInfo
        from shs_core.heat_pump_protection import explain, ramping, withheld_until
        from shs_core.heating_overrides import active_heating, relay_heat, room_temperature
        adapter.HomeAssistantSource.report.__globals__.update(run_priority=run_priority, isfinite=isfinite,
            heat_pump_by_mode=heat_pump_by_mode, ramping=ramping, withheld_until=withheld_until,
            explain=explain, ZoneInfo=ZoneInfo,
            valid_run=run_priority.valid_run, active_heating=active_heating, relay_heat=relay_heat,
            room_temperature=room_temperature)
        self.source = adapter.HomeAssistantSource(self.hass, entry)
        self.service = GatewayService(self.stream, IDENTITY, self.source)
        self.service.physical, self.service.battery = self.physical, self.gateway
        self.physical.restoring = False
        self.source.service = self.service
        self.service.import_limit_w = 10000
        installed = dict(self.options, _observed_entities=[])
        self.source.configuration = SimpleNamespace(options=lambda:deepcopy(installed),
            value=dict(revision=1, digest=digest(installed)))
        self.source.attach()
        await self.source.refresh_configuration()

    async def test_planned_pool_starts_after_battery_charge_ceiling_and_flow_clear(self):
        import test_controller as pool_fixtures
        from test_device_gateway import MemoryOperations
        from command_fixture import controller_inputs
        from shs_core.device_gateway import DeviceGateway

        pool = pool_fixtures.ControllerTests()
        pool.setUp()
        pool.options['device_modes']['$pool'] = 'controlling'
        # The production source and executor use the same canonical mapping.
        canonical = self.source.configuration.options()
        canonical['device_control_mappings'] = deepcopy(pool.options['device_control_mappings'])
        self.source.configuration.options = lambda:deepcopy(canonical)
        self.source.report = lambda entity:self.rows.get(entity) or (
            dict(state=pool.hass.states.get(entity).state, attributes=pool.hass.states.get(entity).attributes)
            if pool.hass.states.get(entity) else None)
        self.rows['select.mode']['state'] = 'Command Charging (PV First)'
        self.rows['number.charge']['state'] = '2'
        self.rows['sensor.battery']['state'] = '2'
        # An unchanged, available reading remains usable at final dispatch too.
        self.rows['sensor.battery']['last_reported'] = '2026-01-01T00:00:00Z'
        gateway = DeviceGateway(controller_inputs(pool.hass), pool.controller.options, pool.store,
            pool.controller.native_executor, authorize=lambda intent:None,
            before_external=self.source.external_ready, operations=MemoryOperations())
        await gateway.load()
        request = dict(request_id='waiting', device='pool', operation='apply',
            configuration_revision=1, policy_revision=1, headroom_reserved=True,
            parameters=dict(start=datetime.now(timezone.utc).isoformat(), heating_w=3300,pool_permitted=True,
                stop_temperature_c=30, models=pool.coordinator.optimisation_plan['device_models']))
        waiting = await gateway.perform(request)
        self.assertEqual(waiting['error']['kind'], 'deadline')
        self.assertFalse(pool.calls)
        self.rows['number.charge']['state'] = '0'
        self.rows['sensor.battery']['state'] = '500'
        waiting = await gateway.perform({**request, 'request_id':'physical-response'})
        self.assertEqual(waiting['error']['kind'], 'deadline')
        self.assertFalse(pool.calls)
        self.rows['sensor.battery']['state'] = '2'
        started = await gateway.perform({**request, 'request_id':'start'})
        self.assertIsNone(started['error'])
        self.assertEqual(pool.calls, [('switch.pool', 'on')])
        self.assertEqual(started['ownership']['records']['pool']['originals'], {'switch.pool':'off'})

    async def test_external_load_check_refuses_unavailable_or_invalid_battery_power(self):
        self.source.report = self.rows.get
        self.rows['select.mode']['state'] = 'Command Charging (PV First)'
        self.rows['number.charge']['state'] = '0'
        for value in ('unavailable', 'unknown', 'nan'):
            with self.subTest(value=value):
                self.rows['sensor.battery']['state'] = value
                self.assertFalse(self.source.external_ready('pool'))
        self.rows['sensor.battery']['state'] = '0'
        self.rows['sensor.battery']['attributes']['unit_of_measurement'] = 'kWh'
        self.assertFalse(self.source.external_ready('pool'))

    async def test_planning_electrical_bounds_share_dispatch_evidence(self):
        options = self.source.options()
        mappings = options.get('device_control_mappings', {})
        self.source.refresh_capacity = AsyncMock()
        self.source.power_peaks = {'sensor.synthetic_pool':3600}
        candidate = {'synthetic': {'power':'sensor.synthetic_pool'}}
        self.source.options = lambda: {**options, 'device_control_mappings':candidate}
        result = await self.source.request('planning_power_bounds', {'mappings':candidate})
        self.assertEqual(result, {'synthetic':3600})
        self.source.refresh_capacity.assert_awaited_once()
        self.source.power_peaks = {}
        self.assertEqual(await self.source.request('planning_power_bounds', {'mappings':candidate}), {'synthetic':None})
        with self.assertRaises(GatewayConflict):
            await self.source.request('planning_power_bounds', {'mappings':mappings})

    async def test_statistics_wire_preserves_rows_and_logs_only_counts(self):
        rows = {'sensor.energy': [{'start': 1, 'end': 301, 'change': 0.125}]}
        self.source.history = SimpleNamespace(statistics=AsyncMock(return_value=rows))
        at = datetime.now(timezone.utc)
        body = dict(start=at.isoformat(), end=at.isoformat(), entities=['sensor.energy'],
                    period='5minute', units={'energy':'kWh'}, kinds=['change'])
        with self.assertLogs(level='DEBUG') as logs:
            result = await self.source.request('statistics', body)
        self.assertEqual(result, rows)
        self.source.history.statistics.assert_awaited_once_with(at, at, {'sensor.energy'}, '5minute', {'energy':'kWh'}, {'change'})
        self.assertIn('period=5minute rows=1', logs.output[0])
        self.assertNotIn('sensor.energy', logs.output[0])
        self.assertNotIn('0.125', logs.output[0])

    async def test_retained_owned_controls_and_overrides_stay_ordered_until_release(self):
        self.source.install_bindings(dict(revision=1,pool_pause=None,
            bindings={'switch.new':['device'],'sensor.temperature':['pool_temperature']}))
        self.physical.ownership.records['pool']=dict(originals={'switch.old':{}},
            options={'pool_control_override_entity':'input_boolean.old',
                     'pool_water_temperature_entity':'sensor.temperature'})
        self.assertTrue(self.source.execution_source('switch.old'))
        self.assertTrue(self.source.execution_source('input_boolean.old'))
        self.physical.ownership.records.pop('pool')
        self.assertFalse(self.source.execution_source('switch.old'))
        self.assertFalse(self.source.execution_source('input_boolean.old'))

    def test_retained_owned_filter_keeps_raw_override_source_ordered(self):
        self.hass.states.get=lambda entity:SimpleNamespace(attributes={'entity_id':'sensor.raw'}) if entity=='sensor.old' else None
        registry=SimpleNamespace(async_get=lambda entity:SimpleNamespace(platform='filter') if entity=='sensor.old' else None)
        self.source.report.__globals__['er'].async_get=lambda hass:registry
        self.physical.ownership.records['pool']=dict(originals={'switch.old':{}},
            options={'pool_control_override_entity':'sensor.old'})
        self.source.install_bindings(dict(revision=1,pool_pause=None,bindings={'switch.new':['device']}))
        self.assertIn('sensor.raw',self.source.entities)
        self.assertTrue(self.source.execution_source('sensor.raw'))
        self.physical.ownership.records.pop('pool')
        self.assertFalse(self.source.execution_source('sensor.raw'))

    async def test_active_filter_rebinding_promotes_raw_source_in_the_refresh_itself(self):
        now=datetime.now(timezone.utc)
        states={entity:SimpleNamespace(state='30',attributes={'unit_of_measurement':'°C'},
            last_changed=now,last_updated=now,last_reported=now,context=SimpleNamespace(id='report'))
            for entity in ('sensor.filtered','sensor.a','sensor.b')}
        states['sensor.filtered'].attributes['entity_id']='sensor.a'
        self.hass.states.get=states.get
        registry=SimpleNamespace(async_get=lambda entity:SimpleNamespace(platform='filter')
            if entity=='sensor.filtered' else None)
        self.source.report.__globals__['er'].async_get=lambda hass:registry
        self.physical.pool_pause=None
        self.physical.observation_changed=asyncio.Event()
        self.source.install_bindings(dict(revision=1,pool_pause=None,
            bindings={'sensor.filtered':['pool_temperature']}))
        await self.source.refresh_configuration()
        states['sensor.filtered'].attributes['entity_id']='sensor.b'
        self.hass.fire('state_reported',entity_id='sensor.filtered',new_state=states['sensor.filtered'])
        await asyncio.gather(*self.tasks)
        self.assertTrue(self.source.execution_source('sensor.b'))
        with self.journal.connect(readonly=True) as db:
            self.assertIsNotNone(db.execute("SELECT payload FROM latest WHERE entity='sensor.b'").fetchone())
        self.hass.fire('state_reported',entity_id='sensor.b',new_state=states['sensor.b'])
        await self.stream.queue.join()
        self.assertGreater(self.source.fact_versions['sensor.b'],0)

    async def test_live_barrier_discards_frozen_reading_promoted_to_ordered_during_wait(self):
        self.source.install_bindings(dict(revision=1,pool_pause=None,bindings={'sensor.a':['reference']}))
        async def barrier(*args):
            self.source.bindings['sensor.a']=frozenset({'capture'})
            return {'through':10}
        with patch.object(self.source,'report',return_value={'state':'old'}), patch.object(self.stream,'call',side_effect=barrier):
            frame=await self.source.request('live',{'after':None})
        self.assertEqual(frame['rows'],{})
        self.assertEqual(frame['configuration_revision'],1)

    async def test_live_reuses_owned_sources_only_on_one_side_of_barrier(self):
        self.source.install_bindings(dict(revision=1, pool_pause=None,
            bindings={'sensor.a':['reference'], 'sensor.b':['reference']}))
        self.source.entities = {'sensor.a', 'sensor.b'}

        async def barrier(*args):
            self.physical.ownership.records['pool'] = dict(originals={'sensor.a':{}}, options={})
            return {'through':10}

        with (patch.object(self.source, 'report', return_value={'state':'old'}),
              patch.object(self.stream, 'call', side_effect=barrier),
              patch.object(self.source, 'owned_sources', wraps=self.source.owned_sources) as owned):
            frame = await self.source.request('live', {'after':None})
        self.assertEqual(frame['rows'], {'sensor.b':{'state':'old'}})
        self.assertEqual(owned.call_count, 2)

    def test_new_policy_invalidates_declared_pool_pause_while_switch_stays_off(self):
        from datetime import timedelta
        now=datetime.now(timezone.utc)
        states={'switch.pool':SimpleNamespace(state='off',attributes={}),
                'sensor.temperature':SimpleNamespace(state='30',attributes={'unit_of_measurement':'°C'})}
        self.hass.states.get=states.get
        self.physical.pool_pause=None
        self.source.install_bindings(dict(revision=1,
            pool_pause=dict(entity='switch.pool',until=(now+timedelta(minutes=5)).isoformat()),
            pool_context={key:self.service.context()[key] for key in ('configuration_revision','policy_revision')},
            bindings={'sensor.temperature':['pool_temperature']}))
        self.assertFalse(self.source.execution_source('sensor.temperature'))
        self.service.policy_revision+=1
        self.assertTrue(self.source.execution_source('sensor.temperature'))

    async def test_quiet_filter_rebinding_refreshes_subscription_and_promotion_seeds_current_source(self):
        now=datetime.now(timezone.utc)
        states={entity:SimpleNamespace(state='1',attributes={'unit_of_measurement':'W'},
            last_changed=now,last_updated=now,last_reported=now,context=SimpleNamespace(id='report'))
            for entity in ('sensor.filtered','sensor.a','sensor.b')}
        states['sensor.filtered'].attributes['entity_id']='sensor.a'
        self.hass.states.get=states.get
        registry=SimpleNamespace(async_get=lambda entity:SimpleNamespace(platform='filter')
            if entity=='sensor.filtered' else None)
        self.source.report.__globals__['er'].async_get=lambda hass:registry
        self.source.install_bindings(dict(revision=1,pool_pause=None,bindings={'sensor.filtered':['reference']}))
        await self.source.refresh_configuration()
        states['sensor.filtered'].attributes['entity_id']='sensor.b'
        self.hass.fire('state_reported',entity_id='sensor.filtered',new_state=states['sensor.filtered'])
        await asyncio.gather(*self.tasks)
        self.assertIn('sensor.b',self.source.entities)
        await self.source.request('admission',dict(revision=1,pool_pause=None,bindings={'sensor.filtered':['capture']}))
        self.assertTrue(self.source.execution_source('sensor.b'))
        with self.journal.connect(readonly=True) as db:
            row=json.loads(db.execute("SELECT payload FROM latest WHERE entity='sensor.b'").fetchone()[0])
        self.assertEqual(row['state'],'1')

    async def test_reference_storm_is_filtered_before_encoding_and_required_battery_reports_keep_timestamps(self):
        now=datetime.now(timezone.utc)
        states={entity:SimpleNamespace(state='1',attributes={'unit_of_measurement':'W','ignored':object()},
            last_changed=now,last_updated=now,last_reported=now,context=SimpleNamespace(id='report'))
            for entity in ('sensor.power','sensor.reference')}
        self.hass.states.get=states.get
        self.service.physical.observation_changed=asyncio.Event()
        self.source.entities=set(states)
        self.source.install_bindings(dict(revision=1,pool_pause=None,
            bindings={'sensor.power':['capture'],'sensor.reference':['reference']}))
        from unittest.mock import patch
        with patch.object(self.source,'report',side_effect=AssertionError('filtered event was serialized')):
            for _ in range(100):
                self.hass.fire('state_reported',entity_id='sensor.reference',new_state=states['sensor.reference'])
        self.hass.fire('state_reported',entity_id='sensor.power',new_state=states['sensor.power'])
        await self.stream.queue.join()
        # The real native journal receives only the required report.
        with self.journal.connect(readonly=True) as db:
            row=json.loads(db.execute("SELECT payload FROM latest WHERE entity='sensor.power'").fetchone()[0])
            self.assertIsNone(db.execute("SELECT payload FROM latest WHERE entity='sensor.reference'").fetchone())
        self.assertEqual(row['last_reported'],now.isoformat())
        self.assertEqual(row['attributes'],{'unit_of_measurement':'W'})
        self.assertEqual(self.source.intake_counts['replaceable'],100)

    async def test_pending_admission_keeps_the_solar_forecast_in_ordered_reports(self):
        # 18 October 2026: while a new configuration waited for its admission,
        # every source travelled ordered and compact. The forecast's compact row
        # replaced the app's live one, and the replan found no `watts` at all.
        now=datetime.now(timezone.utc)
        watts={'2026-10-19T12:00:00+02:00':4200,'2026-10-19T12:15:00+02:00':4350}
        states={'sensor.forecast':SimpleNamespace(state='20.4',attributes={'unit_of_measurement':'kWh',
            'device_class':'energy','watts':watts,'wh_period':{'2026-10-19T12:00:00+02:00':1050}},
            last_changed=now,last_updated=now,last_reported=now,context=SimpleNamespace(id='forecast'))}
        self.hass.states.get=states.get
        self.service.physical.observation_changed=asyncio.Event()
        self.source.entities=set(states)
        self.source.install_bindings(dict(revision=1,pool_pause=None,bindings={'sensor.forecast':['reference']}))
        self.assertFalse(self.source.execution_source('sensor.forecast'))
        self.source.configuration.value['revision']=2
        self.assertTrue(self.source.execution_source('sensor.forecast'))
        self.hass.fire('state_changed',entity_id='sensor.forecast',new_state=states['sensor.forecast'])
        await self.stream.queue.join()
        with self.journal.connect(readonly=True) as db:
            row=json.loads(db.execute("SELECT payload FROM latest WHERE entity='sensor.forecast'").fetchone()[0])
        self.assertEqual(row['attributes']['watts'],watts)
        self.assertNotIn('wh_period',row['attributes'])

    def current(self):
        return self.gateway.fence.snapshot()['grant_current']

    async def test_events_about_other_entities_keep_the_grant_and_the_battery_settings(self):
        # 3 October 2026: an air-conditioner switch reconnected, its registry
        # entries were updated, and five seconds later HA handed the battery back.
        revision, policy = self.service.configuration_revision, self.service.policy_revision
        self.hass.fire(REGISTRY_UPDATED, action='update', entity_id='switch.living_room_aircon')
        self.hass.config.internal_url = 'http://192.168.10.20:8123'
        self.hass.fire(CORE_CONFIG_UPDATE)
        self.assertFalse(self.service.configuration_pending)
        self.assertTrue(self.current())
        self.assertFalse(self.tasks)
        self.assertEqual((self.service.configuration_revision, self.service.policy_revision), (revision, policy))
        await self.gateway.maintain_obligation()
        self.assertFalse(self.calls)
        self.assertTrue(self.gateway.obligation['pending'])

    async def test_changed_metadata_refuses_commands_until_captured_and_keeps_the_battery_settings(self):
        revision, policy = self.service.configuration_revision, self.service.policy_revision
        self.hass.names['switch.living_room_aircon'] = 'Heat pump'
        self.hass.fire(REGISTRY_UPDATED, action='update', entity_id='switch.living_room_aircon')
        # No await has run: pending configuration and the new policy revision
        # refuse every earlier grant, route, step and device intention.
        self.assertTrue(self.service.configuration_pending)
        self.assertEqual(self.service.policy_revision, policy+1)
        self.assertEqual(len(self.tasks), 1)
        await self.tasks[0]
        self.assertFalse(self.service.configuration_pending)
        self.assertEqual(self.service.configuration_revision, revision+1)
        self.assertEqual(self.source.last_context['entity_names'], {'switch.living_room_aircon':'Heat pump'})
        # A renamed entity is no reason to hand the battery back to its baseline.
        self.assertTrue(self.current())
        await self.gateway.maintain_obligation()
        self.assertFalse(self.calls)

    async def test_settings_revision_revokes_the_writer_without_handing_the_battery_back(self):
        self.source.invalidate()
        self.assertTrue(self.service.configuration_pending)
        self.assertFalse(self.current())
        await self.gateway.maintain_obligation()
        self.assertFalse(self.calls)
        # Only settings that take the battery out of Controlling return it.
        self.options['device_modes']['$battery'] = 'monitoring'
        await self.gateway.maintain_obligation()
        self.assertIn(('select.mode','Maximum Self Consumption'),
            [(data['entity_id'],data.get('option',data.get('value'))) for _,_,data in self.calls])

    async def test_changed_home_and_new_entities_are_still_captured(self):
        for change in (lambda:setattr(self.hass.config, 'latitude', 60),
                       lambda:self.hass.names.update({'sensor.new':'New sensor'})):
            revision = self.service.configuration_revision
            change()
            self.hass.fire(CORE_CONFIG_UPDATE)
            self.assertTrue(self.service.configuration_pending)
            await self.tasks.pop()
            self.assertEqual(self.service.configuration_revision, revision+1)

    async def test_each_temperature_sensors_permanent_id_reaches_the_app_and_follows_a_rename(self):
        """Synthetic sensors. The app follows a room's thermometer through a rename by this ID."""
        states = {'sensor.synthetic_air': {'device_class': 'temperature'}, 'sensor.synthetic_power': {'device_class': 'power'},
                  'sensor.synthetic_unregistered': {'device_class': 'temperature'}}
        identities = {'sensor.synthetic_air': 'registry-air', 'sensor.synthetic_power': 'registry-power'}
        self.hass.states.async_all = lambda: [SimpleNamespace(entity_id=entity, attributes=attributes) for entity, attributes in states.items()]
        registry = self.source.request.__globals__['er'].async_get(self.hass)
        registry.async_get = lambda entity: SimpleNamespace(id=identities[entity], platform='synthetic') if entity in identities else None
        self.hass.fire(REGISTRY_UPDATED, action='update', entity_id='sensor.synthetic_air')
        await self.tasks.pop()
        self.assertEqual(self.source.last_context['entity_registry_ids'], {'sensor.synthetic_air': 'registry-air'})
        states['sensor.synthetic_bedroom_air'] = states.pop('sensor.synthetic_air')
        identities['sensor.synthetic_bedroom_air'] = identities.pop('sensor.synthetic_air')
        self.hass.fire(REGISTRY_UPDATED, action='update', entity_id='sensor.synthetic_bedroom_air', old_entity_id='sensor.synthetic_air')
        await self.tasks.pop()
        self.assertEqual(self.source.last_context['entity_registry_ids'], {'sensor.synthetic_bedroom_air': 'registry-air'})

    async def test_each_configured_entitys_permanent_id_reaches_the_app_and_its_new_name_is_found(self):
        """Synthetic entities. Any entity the settings name is followed through a rename by this ID."""
        states = {'switch.synthetic_heater': {}, 'sensor.synthetic_power': {'device_class': 'power'}}
        identities = {'switch.synthetic_heater': 'registry-heater', 'sensor.synthetic_power': 'registry-power',
                      'sensor.synthetic_unconfigured': 'registry-other'}
        self.hass.states.async_all = lambda: [SimpleNamespace(entity_id=entity, attributes=attributes) for entity, attributes in states.items()]
        er = self.source.request.__globals__['er']
        registry = er.async_get(self.hass)
        registry.async_get = lambda entity: SimpleNamespace(id=identities[entity], platform='synthetic') if entity in identities else None
        self.source.sources = lambda: {'switch.synthetic_heater', 'sensor.synthetic_power', 'sensor.synthetic_missing'}
        self.hass.fire(REGISTRY_UPDATED, action='update', entity_id='switch.synthetic_heater')
        await self.tasks.pop()
        self.assertEqual(self.source.last_context['entity_registry_ids'],
                         {'switch.synthetic_heater': 'registry-heater', 'sensor.synthetic_power': 'registry-power'})
        by_identity = {'registry-heater': 'switch.synthetic_office_heater'}
        resolve = getattr(er, 'async_resolve_entity_id', None)
        er.async_resolve_entity_id = lambda registry, reference: by_identity.get(reference)
        try:
            self.assertEqual(await self.source.request('entity_names', {'registry_ids': ['registry-heater', 'registry-gone']}),
                             {'registry-heater': 'switch.synthetic_office_heater'})
            with self.assertRaises(ValueError):
                await self.source.request('entity_names', {'registry_ids': 'registry-heater'})
        finally:
            if resolve is None:
                del er.async_resolve_entity_id
            else:
                er.async_resolve_entity_id = resolve

    async def test_a_renamed_control_keeps_shs_s_captured_setting_before_the_new_context_settles(self):
        """Synthetic entities. Only the name changes: nothing is commanded or handed back."""
        from shs_core.device_ownership import DeviceOwnership
        saved = []
        ownership = DeviceOwnership(SimpleNamespace(async_save=AsyncMock(side_effect=lambda value: saved.append(deepcopy(value)))))
        ownership.records['pool'] = {'originals': {'switch.synthetic_pump': 'off'},
                                     'options': {'pool_pump_entity': 'switch.synthetic_pump'}}
        self.physical.ownership = ownership
        self.hass.fire(REGISTRY_UPDATED, action='update', entity_id='switch.synthetic_pool_pump', old_entity_id='switch.synthetic_pump')
        self.assertTrue(self.service.configuration_pending)
        await self.tasks.pop()
        self.assertEqual(ownership.records['pool'], {'originals': {'switch.synthetic_pool_pump': 'off'},
                                                     'options': {'pool_pump_entity': 'switch.synthetic_pool_pump'}})
        self.assertEqual(saved[-1]['records'], ownership.records)
        self.assertFalse(self.calls)

    async def test_each_temperature_sensors_device_and_whether_it_is_diagnostic_reach_the_app(self):
        """Synthetic sensors. A thermometer's own chip temperature is not a second thermometer for its room."""
        states = {'sensor.synthetic_air': {'device_class': 'temperature'}, 'sensor.synthetic_air_chip': {'device_class': 'temperature'},
                  'sensor.synthetic_alarm_air': {'device_class': 'temperature'}, 'sensor.synthetic_power': {'device_class': 'power'},
                  'sensor.synthetic_template_air': {'device_class': 'temperature'}}
        entries = {'sensor.synthetic_air': SimpleNamespace(id='registry-air', platform='synthetic', device_id='device-air', entity_category=None),
                   # Home Assistant gives the category as an enum; anything with that value counts.
                   'sensor.synthetic_air_chip': SimpleNamespace(id='registry-chip', platform='synthetic', device_id='device-air',
                                                                entity_category=SimpleNamespace(value='diagnostic')),
                   'sensor.synthetic_alarm_air': SimpleNamespace(id='registry-alarm', platform='synthetic', device_id='device-alarm', entity_category=None),
                   'sensor.synthetic_power': SimpleNamespace(id='registry-power', platform='synthetic', device_id='device-air', entity_category='diagnostic'),
                   'sensor.synthetic_template_air': SimpleNamespace(id='registry-template', platform='synthetic', device_id=None, entity_category='diagnostic')}
        self.hass.states.async_all = lambda: [SimpleNamespace(entity_id=entity, attributes=attributes) for entity, attributes in states.items()]
        registry = self.source.request.__globals__['er'].async_get(self.hass)
        registry.async_get = entries.get
        self.hass.fire(REGISTRY_UPDATED, action='update', entity_id='sensor.synthetic_air_chip')
        await self.tasks.pop()
        self.assertEqual(self.source.last_context['entity_device_ids'], {'sensor.synthetic_air': 'device-air',
            'sensor.synthetic_air_chip': 'device-air', 'sensor.synthetic_alarm_air': 'device-alarm'})
        self.assertEqual(self.source.last_context['diagnostic_entities'], ['sensor.synthetic_air_chip', 'sensor.synthetic_template_air'])

    async def test_the_phones_with_the_home_assistant_app_reach_the_app(self):
        entries = {'notify.synthetic_phone': SimpleNamespace(id='registry-phone', platform='mobile_app'),
                   'notify.synthetic_service': SimpleNamespace(id='registry-service', platform='synthetic')}
        self.hass.states.async_all = lambda: [SimpleNamespace(entity_id=entity, attributes={}) for entity in (*entries, 'notify.unregistered')]
        self.source.request.__globals__['er'].async_get(self.hass).async_get = entries.get
        self.assertEqual(self.source.context()['phones'], ['notify.synthetic_phone'])

    async def test_device_area_move_and_area_rename_reach_the_app_without_handover(self):
        self.hass.entity_areas = {'sensor.pool_heater_power': 'pool_pump_room'}
        self.hass.fire('device_registry_updated', action='update')
        await self.tasks.pop()
        self.assertEqual(self.source.last_context['entity_areas'], self.hass.entity_areas)
        self.hass.areas['pool_pump_room'] = 'Pool equipment'
        self.hass.fire('area_registry_updated', action='update')
        await self.tasks.pop()
        self.assertEqual(self.source.last_context['area_names'], self.hass.areas)
        self.assertTrue(self.current())
        self.assertFalse(self.calls)

    async def test_event_during_an_unsettled_capture_invalidates_again(self):
        self.service.invalidate_configuration()
        policy = self.service.policy_revision
        self.hass.fire(REGISTRY_UPDATED, action='update', entity_id='switch.living_room_aircon')
        self.assertEqual(self.service.policy_revision, policy+1)
        await self.tasks.pop()
        self.assertFalse(self.service.configuration_pending)

    async def test_unreadable_metadata_fences_instead_of_assuming_nothing_changed(self):
        def unreadable():
            raise RuntimeError('registry is loading')
        self.hass.states.async_all = unreadable
        policy = self.service.policy_revision
        self.hass.fire(REGISTRY_UPDATED, action='update', entity_id='switch.living_room_aircon')
        self.assertTrue(self.service.configuration_pending)
        self.assertEqual(self.service.policy_revision, policy+1)
        with self.assertRaises(RuntimeError):
            await self.tasks.pop()
