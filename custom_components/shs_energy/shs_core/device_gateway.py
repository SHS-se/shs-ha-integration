"""Unscheduled physical device transactions with one local ownership writer.

The app selects a semantic intention. This owner resolves canonical bindings,
rechecks permission at each native dispatch and retains physical obligations.
No cloud client, household coordinator, accounting archive or policy loop lives here.
"""
import asyncio
import sqlite3
from copy import deepcopy
from dataclasses import dataclass
from uuid import uuid4

from .command_journal import ObligationCommand
from datetime import datetime, timedelta, timezone

from .api_contract import INTEGRATION_VERSION
from .controller_metrics import ControllerMetrics
from .device_operations import (DeviceOperations, heat_pump_by_mode, ControlDeadlineError, ControlObservationError, ControlPlanError, ControlCommandError, PowerHistoryError,
                                correction_details, HeatingDeferred, PlanChangedError)
from .heating_overrides import active_heating
from .native_commands import finite
from .device_ownership import DeviceOwnership
from .operating_modes import device_mode
from .hot_water import HotWaterConfigurationError, is_hot_water
from .device_commands import actuator_targets
from .device_controls import pool_control_mapping
from .grid_capacity import EV_WATTS_PER_AMP
from .run_priority import valid_run
from .gateway_journal import AdmissionPending, ConfigurationPending, GatewayConflict, GatewayRejected, JournalStorageError
from .command_transport import CommandUncertain


@dataclass(frozen=True)
class DeviceIntent:
    """A closed device operation; entity/service names come from HA configuration."""
    request_id: str
    device: str
    operation: str
    configuration_revision: int
    policy_revision: int
    parameters: dict
    headroom_reserved: bool

    @classmethod
    def parse(cls, value):
        if type(value) is not dict or set(value) != set(cls.__dataclass_fields__):
            raise ValueError('Invalid device intention')
        result = cls(**deepcopy(value))
        if (type(result.request_id) is not str or not result.request_id or
                type(result.device) is not str or not result.device or
                result.operation not in ('apply', 'release', 'heat', 'curtail') or
                type(result.parameters) is not dict or type(result.headroom_reserved) is not bool or
                any(type(v) is not int or v < 0 for v in (result.configuration_revision, result.policy_revision))):
            raise ValueError('Invalid device intention')
        return result


class DeviceGateway(DeviceOperations):
    def __init__(self, inputs, options, ownership_store, native_executor, *, authorize, before_external, operations,
                 capacity=None, heating=None, configuration_pending=lambda: False, control_notices=lambda models: {}):
        self.inputs, self.options = inputs, options
        self.operations = operations
        self.capacity = capacity
        self.heating = heating
        self.ownership = DeviceOwnership(ownership_store)
        self.native_executor = native_executor
        self.authorize, self.external_ready = authorize, before_external
        self.configuration_pending = configuration_pending
        self.control_notices = control_notices
        self.reservation_required = False
        self.lock = asyncio.Lock()
        self.observation_changed = asyncio.Event()
        self.battery_writer_fence = None
        self.verifying = False
        self.closed = False
        self.restoring = False
        self.shadow = {}
        self.verification_observations = {}
        self.verification_commands = []
        self.command_times = {}
        self.metrics = ControllerMetrics(INTEGRATION_VERSION)
        self.scheduler = None
        self.diagnostic_evaluation = None
        self.intent = None
        self.plan = None
        self.slot = None
        self.active_options = None
        self.deadlines = {}
        self.reports = {}
        self.reads = set()
        self.sequence = 0
        self.local_obligation = False
        self.pool_pause = None
        self.heating_limit = None
        self.heating_needs_capacity = False

    def before_external_command(self, device, *, entity, value):
        thermostat_target = (self.intent.operation in ('apply', 'heat') and entity.startswith('climate.')
                             and isinstance(value, float) and self.capacity is not None)
        # A lower native target adds no demand, including while other room
        # overrides reserve capacity. Use the same live/pending-write proof as
        # the final native dispatcher; permission checks still run normally.
        if thermostat_target and self.capacity.lowers_heating_target(entity, value):
            return True
        if not self.local_obligation and self.intent.operation == 'heat':
            try:
                if self.external_ready(device, entity=entity, value=value, priority=True):
                    return True
            except ControlDeadlineError:
                pass
            self.heating_needs_capacity = True
            self.device_deadline('heating_capacity', datetime.now(timezone.utc) + timedelta(seconds=5))
            raise HeatingDeferred('Making room for the heating override')
        ev_spare = (self.intent.operation == 'apply' and device == 'ev' and isinstance(value, float)
                    and value > finite(self.intent.parameters['current_a']))
        if self.capacity is None and not self.local_obligation and not self.intent.headroom_reserved:
            self.reservation_required = True
            self.device_deadline("battery_headroom", datetime.now(timezone.utc)+timedelta(seconds=5))
            return False
        try:
            if (self.external_ready(device, entity=entity, value=value, require_battery_release=False)
                    if self.intent.operation == 'apply' and self.capacity is not None
                    else self.external_ready(device, entity=entity, value=value)):
                return True
            if ev_spare:
                raise ControlDeadlineError('Waiting for spare house import capacity')
            if self.capacity is not None and not self.local_obligation:
                self.reservation_required = self.capacity.claim_import(self.intent, entity, value)
            self.device_deadline("battery_headroom", datetime.now(timezone.utc)+timedelta(seconds=5))
            return False
        except ControlDeadlineError:
            self.device_deadline("battery_headroom", datetime.now(timezone.utc)+timedelta(seconds=5))
            if self.capacity is not None and not self.local_obligation and not ev_spare:
                self.reservation_required = self.capacity.claim_import(self.intent, entity, value)
            raise
        except PowerHistoryError:
            self.device_deadline("battery_headroom", datetime.now(timezone.utc)+timedelta(seconds=5))
            raise

    def shed_scheduled_heat(self, entity, state):
        """Live priority decides whether this scheduled heater yields its power now."""
        if self.capacity is None:
            return False
        try:
            return self.capacity.scheduled_heat_shed(self.device)
        finally:
            # Wake on every reading the shared decision used, also when one
            # of them is missing and this heater holds.
            for source in self.capacity.priority_sources():
                self.observed_state(source)

    async def load(self):
        await self.ownership.load()

    def execution_plan(self):
        return self.plan

    def binding_execution_plan(self, device, options):
        if device != self.device or options != self.active_options:
            raise GatewayConflict('Device operation changed')
        return self.plan, self.slot

    async def ev_import_current(self, entity, switch, current, minimum, *, maximum, spare_house_w,
                                hold_spare_increase=False):
        if self.capacity is None:
            return current
        self.observed_state(self.active_options.get('house_consumption_power_entity'))
        self.observed_state(self.active_options.get('grid_power_entity'))
        self.observed_state(self.capacity.describe_import('ev', switch, 'on')['sensor'])
        for source in self.capacity.battery_capacity_sources():
            self.observed_state(source)
        try:
            admitted = await self.capacity.limit_ev_current(entity, switch, current, minimum)
            if admitted < current or spare_house_w is None or maximum <= current:
                return admitted
            return self.capacity.ev_spare_current(entity, switch, admitted, maximum, spare_house_w,
                hold_increase=hold_spare_increase)
        finally:
            for source in self.capacity.priority_sources():
                self.observed_state(source)

    def ev_power_entity(self, options, switch):
        if self.capacity is None:
            return super().ev_power_entity(options, switch)
        try:
            return self.capacity.describe_import('ev', switch, 'on')['sensor']
        except (ValueError, KeyError, TypeError):
            return None

    def observed_state(self, entity):
        if entity:
            self.reads.add(entity)
        return super().observed_state(entity)

    def report(self, device, state, **details):
        self.reports[device] = {'state': state, **details}

    def holding(self, device, reason):
        return f'{reason}; holding the last setting SHS sent' if device in self.ownership.records else reason

    def device_deadline(self, name, when):
        self.deadlines[(self.device, name)] = when.isoformat() if when else None

    def command_identity(self):
        self.sequence += 1
        return f'device:{self.intent.request_id}:{self.sequence}'

    def check_authority(self):
        options = self.options()
        mode = device_mode(options, self.device)
        if mode == 'control_verification':
            raise ConfigurationPending('Verification ended device control')
        if self.local_obligation:
            if self.closed or self.configuration_pending() or options != self.active_options:
                raise GatewayConflict('Physical obligation permission changed')
            if not self.restoring:
                raise GatewayConflict('Only restoration and maximum-inhibit obligations run locally')
            return
        self.authorize(self.intent)
        if self.closed or options != self.active_options:
            raise ConfigurationPending('Canonical device configuration changed')
        if not self.restoring and mode != 'controlling':
            raise GatewayConflict('Local device control permission is absent')
        if self.restoring:
            return
        if self.device.startswith('device:'):
            key = self.device.removeprefix('device:')
            mapping = options.get('device_control_mappings', {}).get(key, {})
            excluded = key in options.get('excluded_device_readings', [])
            override = mapping.get('control_override_entity')
        else:
            excluded = '$'+self.device in options.get('excluded_device_readings', []) or not options.get(self.device+'_enabled', True)
            override = options.get(self.device+'_control_override_entity')
        global_override = options.get('control_override_entity')
        if excluded or (override and self.state(override).state != 'off') or (global_override and self.state(global_override).state != 'off'):
            raise GatewayConflict('Device is excluded, disabled or manually overridden')
        if self.heating is not None:
            active = active_heating(self.heating.value, options, self.device, self.heating.now())
            if self.intent.operation == 'heat':
                p = self.intent.parameters
                if not active or (active['revision'], active['target_c']) != (p['revision'], p['target_c']):
                    raise HeatingDeferred('Heating target changed')
            elif self.intent.operation in ('apply', 'curtail'):
                if active:
                    raise HeatingDeferred('Following the heating override')
                if (self.intent.operation == 'curtail' and self.heating_limit is None
                        or self.heating_limit and not self.capacity.heating_cap_current(self.heating_limit)):
                    raise HeatingDeferred('Heating priority changed')
        if self.intent.operation == 'apply':
            start = datetime.fromisoformat(self.slot['start'].replace('Z', '+00:00'))
            end = start + timedelta(minutes=15)
            now = datetime.now(timezone.utc)
            if not start <= now < end:
                raise PlanChangedError('slot_expired' if now >= end else 'slot_not_started',
                    'The device instruction is outside its binding quarter',
                    {'original_slot_start': start.isoformat(), 'original_slot_end': end.isoformat()})

    def _decode(self, intent):
        """Convert the finite semantic payload to the shared operation inputs."""
        p = intent.parameters
        if intent.operation == 'heat':
            if (set(p) - {'room_group'} != {'revision', 'target_c', 'models'} or not intent.device.startswith('device:')
                    or type(p['revision']) is not int or type(p['target_c']) not in (int, float)
                    or not any(model['key'] == intent.device.removeprefix('device:')
                               and model.get('category') in ('heating', 'pool_heating')
                               and model.get('control_type') in ('setpoint', 'switch_schedule')
                               for model in p['models'])):
                raise ValueError('Invalid room heating intention')
            return {'device_models': p['models'], 'room_group': p.get('room_group')}, None
        if intent.operation == 'curtail':
            if set(p) != {'models'} or type(p['models']) is not list:
                raise ValueError('Invalid heating relief intention')
            return {'device_models': p['models']}, None
        if intent.operation != 'apply':
            if p:
                raise ValueError('Release/inhibit do not take native settings')
            return {'device_models': []}, None
        if intent.device == 'ev':
            required = {'start', 'current_a', 'minimum_a', 'maximum_a', 'models'}
            spare_house_w = finite(p['spare_house_w']) if 'spare_house_w' in p else None
            if (set(p) - {'spare_house_w', 'hold_spare_increase', 'run'} != required
                    or not valid_run(p.get('run'))
                    or (spare_house_w is not None and spare_house_w < 0)
                    or type(p.get('hold_spare_increase', False)) is not bool):
                raise ValueError('Invalid EV intention')
            return {'device_models': p['models']}, dict(start=p['start'], ev_target_current_a=p['current_a'],
                ev_min_current_a=p['minimum_a'], ev_max_current_a=p['maximum_a'], spare_house_w=spare_house_w,
                hold_spare_increase=p.get('hold_spare_increase', False),
                device_loads_w={m['key']:0 for m in p['models']})
        if intent.device == 'pool':
            if set(p) != {'start', 'heating_w', 'pool_permitted', 'stop_temperature_c', 'models'}:
                raise ValueError('Invalid pool intention')
            if type(p['pool_permitted']) is not bool:
                raise ValueError('pool permission must be a boolean')
            return {'device_models':p['models'], 'pool':{'stop_temperature_c':p['stop_temperature_c']}}, dict(start=p['start'], pool_w=p['heating_w'], pool_permitted=p['pool_permitted'])
        if intent.device.startswith('device:'):
            key = intent.device.removeprefix('device:')
            if (set(p) - {'charge_setback', 'run', 'room_targets', 'room_control_targets', 'room_members', 'room_group', 'heating_curtailed'} != {'start', 'commands', 'models'}
                    or not valid_run(p.get('run'))
                    or type(p.get('charge_setback', False)) is not bool
                    or type(p.get('heating_curtailed', False)) is not bool or key not in p['commands']):
                raise ValueError('Invalid mapped device intention')
            return {'device_models':p['models'], 'room_members':p.get('room_members', {}), 'room_group':p.get('room_group')}, dict(
                start=p['start'], device_commands=p['commands'], room_targets=p.get('room_targets', {}),
                room_control_targets=p.get('room_control_targets', {}),
                heating_curtailed=p.get('heating_curtailed', False), charge_setback=p.get('charge_setback', False))
        raise ValueError('Battery control requires an admitted native transition')

    def capacity_reduction_available(self, owner, value):
        """Expose existing physical run protections without selecting a schedule."""
        if owner in ('ev','pool'):
            return True
        if value is None:
            return False
        key = owner.removeprefix('device:')
        model = next((m for m in value['parameters'].get('models',[]) if m['key']==key),None)
        record = self.ownership.records.get(owner)
        if model is None or record is None:
            return False
        if not is_hot_water(model):
            return True
        mapping = self.options().get('device_control_mappings',{}).get(key,{})
        try:
            return not self.heating_permission_for(mapping,record.get('last_commands',{}),False,self.watts(mapping['power']))
        except (ValueError,KeyError,TypeError,IndexError):
            return False  # Unknown physical evidence cannot promise relief.

    async def synchronize(self, models):
        """Canonical mode transitions and run clocks, without executing a plan."""
        async with self.lock:
            options = self.options()
            await self.abandon_verification(options)
            changed = False
            for device, record in self.ownership.records.items():
                if device_mode(options, device) == 'controlling' and record.pop('restoration_pending', None) is not None:
                    changed = True
            if changed:
                await self.ownership.save()
            recoveries = await self.capacity.capacity_recoveries() if self.capacity is not None else []
            return {**self.ownership.snapshot(), 'capacity_recoveries':recoveries,
                    'control_notices':self.control_notices(models)}

    async def abandon_verification(self, options):
        await self.ownership.abandon({device for device in self.ownership.records
                                      if device_mode(options, device) == 'control_verification'})

    def make_command(self, identity, phase, action):
        if self.local_obligation:
            return ObligationCommand(identity, 'controller', self.device, phase, action)
        return super().make_command(identity, phase, action)

    async def maintain_obligations(self):
        """Finish explicitly requested restoration offline.

        No schedule is selected here. A lost app session alone does not restore
        ordinary devices; their captured settings survive a restart as before.
        Verification relinquishes ownership without restoring settings.
        """
        async with self.lock:
            if self.configuration_pending():
                return
            self.active_options = deepcopy(self.options())
            await self.abandon_verification(self.active_options)
            self.plan, self.slot, self.active_slot = {'device_models':[]}, None, None
            for device,record in tuple(self.ownership.records.items()):
                if device == 'battery':
                    continue  # The admitted battery adapter owns its release.
                mode = device_mode(self.active_options,device)
                options = self.active_options
                if device.startswith('device:'):
                    key = device.removeprefix('device:')
                    mapping = options.get('device_control_mappings',{}).get(key,{})
                    excluded = key in options.get('excluded_device_readings',[])
                    override = mapping.get('control_override_entity')
                else:
                    excluded = '$'+device in options.get('excluded_device_readings',[]) or not options.get(device+'_enabled',True)
                    override = options.get(device+'_control_override_entity')
                row = self.inputs.read(override) if override else None
                # Unknown override reports retain the existing setting, matching
                # the controller's source-gap behavior.
                if override and (row is None or row.state in ('unknown','unavailable')):
                    continue
                global_override = options.get('control_override_entity')
                global_row = self.inputs.read(global_override) if global_override else None
                if global_override and (global_row is None or global_row.state in ('unknown','unavailable')):
                    continue
                release = mode != 'controlling' or excluded or bool(override and row.state != 'off') or bool(global_override and global_row.state != 'off')
                if not release and record.pop('restoration_pending', None) is not None:
                    await self.ownership.save()
                if not release:
                    continue
                self.intent = DeviceIntent(uuid4().hex,device,'release',0,0,{},True)
                self.device = device
                self.sequence = 0
                self.local_obligation = True
                try:
                    if self.heating is not None:
                        await self.heating.retire(self.active_options, released=device)
                    await self.restore(device)
                except Exception as error:
                    self.report(device,'pending',reason=str(error),**correction_details(error))
                finally:
                    self.local_obligation = False
                    self.restoring = False
    async def curtail(self):
        owner, cap, options = self.device, self.heating_limit, self.active_options
        record = self.ownership.records[owner]
        if owner == 'ev':
            switch = options['ev_charge_switch_entity']
            entity, _ = self.capacity.flexible_ev(options, record)
            self.check_targets(owner, [switch, entity])
            amps = cap['maximum_w'] / EV_WATTS_PER_AMP
            if amps == 0:
                await self.command(switch, 'off')
            elif self.actuator_state(switch).state == 'on' and self.number(entity) > amps:
                await self.command(entity, amps)
        elif owner == 'pool':
            _, mapping = pool_control_mapping(options, self.plan['device_models'])
            targets = actuator_targets(mapping)
            self.check_targets(owner, targets)
            await self.command(targets[0], 'off')
        else:
            key = owner.removeprefix('device:')
            mapping = options['device_control_mappings'][key]
            targets = actuator_targets(mapping)
            self.check_targets(owner, targets)
            if cap.get('thermostat'):
                model = next((item for item in self.plan['device_models'] if item['key'] == key), {})
                return await self.pause_thermostat(owner, options, targets[0],
                                                   by_mode=heat_pump_by_mode(model, mapping))
            if mapping['control_type'] not in ('switch_schedule', 'permit_inhibit'):
                raise HeatingDeferred('Device no longer offers heating capacity')
            model = next((item for item in self.plan['device_models'] if item['key'] == key), {})
            if is_hot_water(model) and self.heating_permission_for(
                    mapping, record.get('last_commands', {}), False, self.watts(mapping['power'])):
                raise HeatingDeferred('Hot water is completing its active cycle')
            await self.command(targets[0], 'off')
        return {'state': 'manual', 'reason': 'Making room for a heating override'}

    async def perform(self, value):
        intent = DeviceIntent.parse(value)
        response = await self._perform(intent, value)
        if not response.get('heating_needs_capacity'):
            return response

        self.authorize(intent)
        if await self.capacity.make_heating_room(value):
            return {**response, 'reservation_required': True}
        # A reducer may report immediately. Recheck the native guard in this
        # event, and rely on the observation wake if the watts are still pending.
        retry = {**value, 'request_id': uuid4().hex}
        return await self._perform(DeviceIntent.parse(retry), retry)

    async def _perform(self, intent, value):
        async with self.lock:
            self.intent, self.device = intent, intent.device
            self.plan, self.slot = self._decode(intent)
            self.active_slot = self.slot
            self.active_options = deepcopy(self.options())
            self.authorize(intent)
            effective = await self.capacity.capacity_intention(value) if self.capacity is not None else value
            self.heating_limit = (self.capacity.heating_cap(intent.device)
                                  if self.heating is not None and intent.operation in ('apply', 'curtail') else None)
            self.plan, self.slot = self._decode(DeviceIntent.parse(effective))
            self.active_slot = self.slot
            prior = await self.operations.begin(value)
            if prior['state'] == 'completed':
                return {**prior['result'], 'ownership':self.ownership.snapshot()}
            if prior['state'] != 'new':
                raise GatewayConflict('Interrupted device operation; reconcile physical observations before a new intention')
            self.sequence = 0
            self.reservation_required = False
            self.heating_needs_capacity = False
            self.reads = set()
            self.reports = {}
            self.deadlines = {}
            self.diagnostic_evaluation = {'commands': [], 'observations': {}}
            error, result = None, None
            try:
                if intent.operation == 'release':
                    if device_mode(self.options(), intent.device) == 'control_verification':
                        await self.ownership.abandon({intent.device})
                    else:
                        self.restoring = True
                        self.check_authority()
                        if self.heating is not None:
                            await self.heating.retire(self.active_options, released=intent.device)
                        await self.restore(intent.device)
                else:
                    self.check_authority()
                    if intent.operation == 'curtail':
                        result = await self.curtail()
                    elif intent.device == 'pool':
                        result = await self.execute_pool(self.active_options, self.slot)
                    elif intent.device == 'ev':
                        result = await self.execute_ev(self.active_options, self.slot)
                    elif intent.operation == 'heat':
                        result = await self.execute_device(intent.device, self.active_options, None,
                                                           target_c=intent.parameters['target_c'])
                        # A device changed by hand is held as set; a protected heat pump stays off.
                        if 'manual_override' not in result and 'heat_pump_protection' not in result:
                            result.update(state='manual', reason='Following the heating override')
                    else:
                        cap = self.heating_limit
                        result = await self.execute_device(intent.device, self.active_options, self.slot,
                                                           suspend_heat=bool(cap and cap.get('thermostat')))
            except Exception as exception:
                # In this owner transaction a permission change is a refused
                # command, not a lost app session. Durable corruption still faults it.
                if isinstance(exception, (JournalStorageError, sqlite3.DatabaseError)):
                    raise
                error = {'message':str(exception), 'kind':'heating' if isinstance(exception, HeatingDeferred) else 'plan' if isinstance(exception, ControlPlanError) else 'deadline' if isinstance(exception, ControlDeadlineError) else 'observation' if isinstance(exception, ControlObservationError) else 'configuration' if isinstance(exception, HotWaterConfigurationError) else 'admission' if isinstance(exception, AdmissionPending) else 'rejected' if isinstance(exception, (GatewayConflict, GatewayRejected, ControlCommandError, CommandUncertain)) else 'internal',
                         'details':correction_details(exception)}
                if isinstance(exception, ConfigurationPending):
                    error['details']['configuration_pending'] = True
                elif isinstance(exception, PlanChangedError):
                    error.update(kind='plan_changed', message=exception.message)
                elif isinstance(exception, ControlObservationError):
                    error.update(entity=exception.entity, unavailable=exception.unavailable)
            finally:
                self.restoring = False
            if self.capacity is not None and not self.reservation_required:
                self.capacity.clear_import_claim(intent.device)
            if result is not None and self.capacity is not None:
                if self.heating_limit:
                    result.update(heating_curtailed=True, reason='Making room for a heating override')
                condition = self.capacity.capacity_condition(value, effective)
                if condition is not None and result.get('execution_condition') is None:
                    result['capacity_curtailed'] = True
                    result['execution_condition'] = condition
                elif (result.get('state') == 'limited' and not self.heating_limit
                        and result.get('execution_condition') is None):
                    if (recheck := self.capacity.priority_recheck(intent.device)) is not None:
                        self.device_deadline('capacity_recheck', recheck)
                    if (moved := self.capacity.priority_condition(intent.device, result)) is not None:
                        # Move the blocked run while other accepted work continues.
                        result.pop('heating_curtailed', None)
                        result['execution_condition'] = moved
            response = dict(result=result, error=error, reservation_required=self.reservation_required,
                        reports=self.reports, reads=sorted(self.reads),
                        deadlines=[{'device':d,'name':n,'at':at} for (d,n),at in self.deadlines.items()],
                        diagnostics=deepcopy(self.diagnostic_evaluation))
            if self.heating_needs_capacity:
                response['heating_needs_capacity'] = True
            # Ownership is persisted separately and replay supplies its current view.
            ownership = self.ownership.snapshot()
            await self.operations.finish(value, response)
            if intent.device == 'pool':
                self.pool_pause = (dict(configuration_revision=intent.configuration_revision,
                    policy_revision=intent.policy_revision, start=self.slot['start'],
                    entity=result['control_entity'])
                    if error is None and result and intent.operation == 'apply'
                    and result['requested_power_w'] == 0 and result['requested_switch_state'] == 'off'
                    else None)
            return {**response, 'ownership':ownership}
