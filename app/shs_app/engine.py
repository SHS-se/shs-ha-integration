"""App-owned household composition and explicit dormant-to-active migration."""
import asyncio
from contextlib import suppress
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import logging
import random
import time
from pathlib import Path
from uuid import uuid4

from shs_core.api import ShsApiClient, ShsApiError
from .runtime import AppBatteryRuntime
from .profiling import AppProfiler, profiled
from shs_core.command_journal import WriterLease
from shs_core.const import CONF_BASE_URL, CONF_DEVICE_TOKEN, PLAN_EXCHANGE_INTERVAL_MINUTES, PLAN_EXCHANGE_OFFSET_SECONDS, OPTIMISATION_STARTUP_DELAY_SECONDS, PUSH_TIME_HOUR, PUSH_TIME_MINUTE
from shs_core.controller import ScheduledController
from shs_core.controller_inputs import ControllerInputs
from shs_core.controller_scheduler import ControllerScheduler
from shs_core.durable_record import DurableRecord
from shs_core.execution_storage import ExecutionStorage
from shs_core.gateway_journal import AdmissionPending, ConfigurationPending, GatewayConflict, critical_gateway_error, validate_identity
from shs_core.household import Household
from shs_core.household_ports import HouseholdPorts
from shs_core.receipt_inbox import ReceiptInbox
from shs_core.resource_profiling import process_resources
from shs_core.car_plug_reminder import next_charge
from shs_core.planning_alert import planning_status
from shs_core.runtime_projection import runtime_projection
from .retention import RecentVerification
from shs_core.verification_storage import VerificationStorage
from shs_core.home_days import HomeDays
from shs_core.vacation import planned_for, planning_key

from .gateway_client import GatewayClient, GatewayDisconnected
from .migration_export import file_digest
from .migration_import import verify_import, regular_path
from .physical_ports import RemoteDevices, RemoteBattery
from .records import RecordStore
from shs_core.connection_health import RetryBackoff
from shs_core.api import ShsConnectionError
from .projection import display_plan, PlanView
from .sources import ObservationMirror, RemoteHistory
from .upgrades import open_runtime_schema
from .configuration import Configuration
from .room_thermometers import RoomThermometers, room_probes
from .entity_identities import EntityIdentities
from .device_identities import DeviceIdentities
from shs_core import device_meters, entity_renames
from .backends import Backends, BackendChanged, BackendSetupError, URLS
from shs_core.operating_modes import transfer_admissions
from shs_core.api_contract import validate_server_contract
from shs_core.optimisation import validate_plan_contract
from .indexed_storage import IndexedStorage
from .configuration_editor import ConfigurationEditor
from .room_connections import RoomConnections
from .heating_history_drain import HeatingHistoryDrain
from .entities import project_entities
from shs_core.native_configuration import native_options
from shs_core.source_admission import source_bindings, pool_paused
from shs_core.device_commands import slot_command
from shs_core.heating_overrides import heating_members
from shs_core.operational_attention import pipeline_issue, merge_attention
from shs_core.configuration_schema import resolve_configuration
from shs_core.controller_inputs import configured_entity_ids


def critical_runtime_error(error):
    """Only lost session authority or durable integrity requires restarting all lanes."""
    return (isinstance(error, (GatewayDisconnected, BackendChanged)) or critical_gateway_error(error))


LOGGER = logging.getLogger(__name__)
PERIODIC_PROFILES = {'battery_inputs':'battery_inputs',
                     'async_request_refresh':'cloud_refresh','async_replan_poll':'plan_exchange',
                     'plan_exchange':'plan_exchange'}


def encode(value):
    return json.dumps(value, separators=(',', ':'), allow_nan=False).encode()



def seconds_until_aligned(now: float, period: float, offset: float) -> float:
    """Seconds from `now` until the next instant `offset` past a multiple of
    `period` (epoch seconds), at least one second away."""
    following = ((now - offset) // period + 1) * period + offset
    return max(1.0, following - now)

class NoNativeServices:
    async def execute(self, *args, **kwargs):
        raise RuntimeError('The app cannot dispatch a native service; use its semantic physical port')


class OwnershipView:
    async def async_load(self):
        raise RuntimeError('Load physical ownership through the paired gateway')
    async def async_save(self, value):
        raise RuntimeError('Only HA can persist physical ownership')


class AppEngine:
    def __init__(self, root, session, url, token, *, paired_release, publish, app_url=None):
        self.profiler = AppProfiler()
        self.processed_receipts = 0
        self._processed_ack = None
        self._source_admission = None
        self.source_counts = {}
        self.live_revision = None
        self.root = regular_path(root)
        self.http, self.url, self.token = session, url, token
        self.paired_release, self.publish_ui = paired_release, publish
        self.app_url = app_url
        self.tasks = set()
        self._task_roles = {}
        self.operation_errors = {}
        self.timers = set()
        self.wake_projection = asyncio.Event()
        self.pool_power_entities = set()
        self.wake_battery = asyncio.Event()
        self.closed = False
        self.lease = None
        self.inbox = None
        self.identity = None
        self.gateway = None
        self.household = None
        self.controller = None
        self.battery = None
        self.writer = None
        self.scheduler = None
        self.mirror = ObservationMirror()
        self.repairs = {}
        self.cached = {}
        self.display_plan = PlanView(display_plan)
        self.started = False
        self.consume_lock = asyncio.Lock()
        self.configuration = None
        self.room_thermometers = None
        self.entity_identities = None
        self.device_identities = None
        # Devices whose meter Home Assistant's registry no longer has, as last asked.
        self.deleted_meters = set()
        # The context and lost entities last asked about, so a deleted entity is asked about once per context.
        self.rename_checked = None
        self.editor = ConfigurationEditor(self)
        self.record_stores = []
        self.backends = None
        self.households = {}
        self.history_drains = {}
        self.restart_requested = asyncio.Event()
        # The vacation a plan has last been asked for, so that one change asks once.
        self._vacation_requested = None

    def spawn(self, work, name='shs_app_work'):
        task = asyncio.create_task(work, name=name)
        self.tasks.add(task)
        self._task_roles[name] = task
        def completed(task):
            self.tasks.discard(task)
            if not task.cancelled() and self._task_roles.get(name) is task:
                error = task.exception()
                self.operation_error('task:'+name, error)
                if error is not None:
                    LOGGER.error('App task %s failed: %s: %s',task.get_name(),type(error).__name__,error,exc_info=(type(error),error,error.__traceback__))
        task.add_done_callback(completed)
        return task

    def operation_error(self, key, error, *, stage='background'):
        if isinstance(error, GatewayDisconnected):
            if self.household:
                self.household._pipeline_error("projection", ShsConnectionError(str(error)))
            return
        previous = self.operation_errors.get(key)
        if error is None:
            self.operation_errors.pop(key, None)
        else:
            detail = str(error) if stage == 'configuration_sync' else f'{key}: {type(error).__name__}: {error}'
            self.operation_errors[key] = pipeline_issue(stage, detail, key='app:'+key)
        if previous != self.operation_errors.get(key):
            self.wake_projection.set()

    def operational_attention(self):
        items = list(self.household.attention_items) if self.household else []
        for environment, household in self.households.items():
            if household is self.household:
                continue
            items.extend({**item, 'key':environment+':'+item['key'], 'severity':'warning',
                          'title':environment.capitalize()+': '+item['title']} for item in household.attention_items)
        return merge_attention(items, self.operation_errors.values())

    def at(self, when, action):
        loop = asyncio.get_running_loop()
        handle = None
        def run():
            self.timers.discard(handle)
            action()
        handle = loop.call_later(max(0,(when-datetime.now(timezone.utc)).total_seconds()),run)
        self.timers.add(handle)
        return handle.cancel

    def repair(self, key, severity, placeholders):
        self.repairs[key] = {'severity':severity, 'placeholders':deepcopy(placeholders)}
        self.wake_projection.set()

    @profiled('runtime_load')
    async def load(self):
        """Open verified app stores and current sources, without control or cloud jobs."""
        self.lease = await asyncio.to_thread(WriterLease, self.root/'runtime.lock')
        self.proof = json.loads((self.root/'import.json').read_bytes())
        self.identity = validate_identity({key:self.proof[key] for key in ('entry_id','migration_id','export_sha256','pair')})
        self.marker = RecordStore(self.root/'activation.json')
        self.activation = await self.marker.async_load()
        self.schema = await open_runtime_schema(self.root, self.identity, self.activation, self.paired_release)
        if self.activation is None:
            await asyncio.to_thread(verify_import,self.root,self.proof)
        elif self.activation['identity'] != self.identity:
            raise GatewayConflict('Runtime activation belongs to another migration')
        self.inbox = await asyncio.to_thread(ReceiptInbox(self.root/'receipts.sqlite', self.identity).open)
        self.gateway = GatewayClient(self.http,self.url,self.token,self.identity,self.inbox,paired_release=self.paired_release,profiler=self.profiler)
        await self.gateway.connect()
        snapshot = await self.gateway.snapshot()
        self.mirror.install_snapshot(snapshot)
        self.mirror.meters = self.meter_aliases
        history = RemoteHistory(self.gateway, self.meter_aliases)

        async def install_configuration(body):
            previous = self.configuration.options().get('device_modes', {})
            current = body['options'].get('device_modes', {})
            if any(mode == 'control_verification' and previous.get(owner) == 'controlling'
                   for owner, mode in current.items()):
                return await self.gateway.call('source', {'operation':'configure', 'body':body}, cancel_commands=True)
            return await history.source('configure',body)

        self.room_thermometers = RoomThermometers(RecordStore(self.root/'room_thermometers.json'),
            registry_ids=lambda:(self.mirror.context or {}).get('entity_registry_ids', {}))
        self.record_stores.append(self.room_thermometers.store)
        self.configuration = Configuration(self.root,self.identity,install_configuration,project=self.native_configuration,
                                           on_applied=self.configuration_applied,on_commit=self.room_thermometers.settings_saved)
        self.room_connections = RoomConnections(self)
        await self.configuration.load(dict(snapshot['configuration']['configuration_authority'],
            options=snapshot['configuration']['options']),lambda:history.source('credentials',{}))
        await self.room_thermometers.load(self.configuration.options())
        self.entity_identities = EntityIdentities(RecordStore(self.root/'entity_identities.json'))
        self.record_stores.append(self.entity_identities.store)
        await self.entity_identities.load()
        self.device_identities = DeviceIdentities(RecordStore(self.root/'device_identities.json'))
        self.record_stores.append(self.device_identities.store)
        await self.device_identities.load()
        self.backends = Backends(self.root, self.identity)
        await self.backends.load(self.configuration.credentials())
        self.environment = self.backends.controlling
        ports = HouseholdPorts(self.mirror.home,self.configuration.options,self.configuration.admit,self.mirror.read,
            lambda:set(self.mirror.view()['entity_ids']),lambda:self.mirror.view()['entity_names'],
            lambda:self.mirror.context['area_names'],lambda:self.mirror.view()['entity_areas'],
            self.editor.inventory,self.mirror.report,history,
            lambda:datetime.now(timezone.utc),lambda:not self.started,self.repair,self.wake_projection.set,self.spawn,
            lambda mappings:history.source("planning_power_bounds", {"mappings":mappings}),
            lambda mappings:history.source("planning_device_draws", {"mappings":mappings}))
        entry = self.identity['entry_id']
        stores = self.root/'stores'
        def record(prefix):
            store = RecordStore(stores/f'shs_energy.{prefix}{entry}')
            self.record_stores.append(store)
            return store
        # One keeper of the days at home for the house, whichever backends plan it.
        ports = replace(ports, home_days=HomeDays(record('home_days.')))
        async def refuse_admission(*_args):
            raise GatewayConflict('An observing backend cannot change physical admission')
        for environment, cloud_credentials in self.backends.data['credentials'].items():
            authority = environment == self.environment
            cloud_ports = ports if authority else replace(ports, admit=refuse_admission, repair=lambda *_args:None)
            # Each backend is given the rooms' dated thermometers only once it has shown that it reads them.
            cloud_ports = replace(cloud_ports,
                room_thermometers=lambda environment=environment:self.room_thermometers.current_for(environment),
                room_thermometer_support=lambda supported,environment=environment:
                    self.room_thermometers.note_support(environment,supported,self.spawn),
                # The wire does not change for a room's further thermometers, so every backend is given them.
                room_thermometer_groups=self.room_thermometers.further,
                # What this backend confirmed for each hour a history repair checked.
                history_ledger=record(f'cloud.{environment}.history_ledger.'))
            client = ShsApiClient(self.http,cloud_credentials[CONF_BASE_URL],cloud_credentials[CONF_DEVICE_TOKEN],
                app_version=(self.paired_release or {}).get('app_version'))
            household = Household(cloud_ports,client,
                store=DurableRecord(record(f'cloud.{environment}.'),encode,json.loads),
                battery_inputs_store=record('battery_live_inputs.' if authority else f'cloud.{environment}.battery_inputs.'),
                connection_store=record(f'cloud.{environment}.connections.'),
                control_authority=authority)
            self.households[environment] = household
            self.history_drains[environment] = HeatingHistoryDrain(household,
                lambda:self.configuration.revision,
                lambda error, environment=environment:self.operation_error(
                    "heating_history:"+environment,error,stage="heating_inputs"), critical_runtime_error)
            await household.async_restore_plan()
            household.connection_health.verified("projection")
        h = self.household = self.households[self.environment]
        if self.backends.data['admitted_for'] != self.environment:
            choices = await h.async_cached_planning_configuration()
            options = self.configuration.options()
            transferred = transfer_admissions(options, choices['devices'], choices['home'])
            if transferred != options:
                await self.configuration.commit(self.configuration.revision,transferred,
                    'backend-admission-'+str(self.backends.data['revision']))
            # An observing plan has no physical battery generation. Keep the
            # command journal, hold the last setting and request a fresh plan.
            h._plan_configuration_changed = True
        self.devices = RemoteDevices(self.gateway, h, wake_battery=self.wake_battery.set, vacation=self.vacation_seen)
        verification_store = VerificationStorage(stores/f'shs_energy.verification.{entry}.sqlite',asyncio.to_thread,
            record('verification.'),encode)
        controller = self.controller = ScheduledController(
            ControllerInputs(self.mirror.read,lambda:self.mirror.context['home']['temperature_unit'],
                lambda entity:self.mirror.context['platforms'].get(entity)),h,OwnershipView(),h.resolved_options,
            RecentVerification(verification_store,record('verification_samples.')),
            native_executor=NoNativeServices(),devices=self.devices)
        h.controller = controller
        controller.metrics.performance = {'verification_storage':verification_store.metrics}
        path = stores/f'shs_energy.execution.{entry}.sqlite'
        self.battery = h.battery_runtime = AppBatteryRuntime(h,controller,IndexedStorage(path,asyncio.to_thread,self.mirror),
            lambda:int(datetime.now(timezone.utc).timestamp()*1000))
        # Observing backends use the same measured plant without receiving
        # execution authority or access to the controlling request generation.
        for household in self.households.values():
            household.battery_model_runtime = self.battery
        self.battery.profiler = self.profiler
        self.writer = h.battery_writer = RemoteBattery(self.gateway,self.battery,self.battery.now,context=lambda:self.devices.context)
        self.battery.physical = self.writer
        self.battery.receipt_driven = True
        await self.battery.load()
        self.battery.reconcile(self.battery_verification_revision())
        self.checkpoint_digest = await asyncio.to_thread(self.battery.store.checkpoint_digest)
        self.scheduler = ControllerScheduler(controller,self.mirror.subscribe,self.at,self.spawn,
            configuration_attention=lambda error: self.operation_error('configuration_sync', error,
                                                                         stage='configuration_sync'))
        h.async_add_control_listener(self.scheduler.coordinator_updated)
        h.async_add_battery_listener(controller.publish_battery_status)
        controller.add_listener(self.wake_projection.set)

    async def receive_through(self, through, *, establish_delivery=False):
        # Even an empty suffix establishes delivery in this new socket epoch.
        # The persisted inbox cursor alone cannot authorize HA receipt retirement.
        while establish_delivery or await asyncio.to_thread(self.inbox.through) < through:
            await self.gateway.receive()
            establish_delivery = False

    def battery_verification_revision(self):
        return self.mirror.context['configuration_authority'].get('verification_revisions', {}).get('$battery', -1)

    @profiled('runtime_activate')
    async def activate(self):
        """Persist matching activation identities before starting any runtime job."""
        result = await self.gateway.call('reconcile',{'checkpoint_sha256':self.checkpoint_digest})
        reconciliation = result['reconciliation']
        self.mirror.install_snapshot(result['snapshot'])
        self.battery.reconcile(self.battery_verification_revision())
        self.controller.adopt_ownership(result['ownership'])
        # The reconciled snapshot can already display the saved plan and source
        # readings. Native projections and commands still wait for accounting.
        await self.project()
        await self.receive_through(reconciliation['proof']['through'], establish_delivery=True)
        previous = self.activation
        activation_id = previous['activation_id'] if previous else uuid4().hex
        self.activation = dict(identity=self.identity,activation_id=activation_id,state='pending',proof=reconciliation['proof'])
        await self.marker.async_save(self.activation)
        if result['snapshot']['activation'] is None:
            await self.gateway.call('activate',{'activation_id':activation_id,'proof':reconciliation['proof']})
        else:
            if result['snapshot']['activation'] != activation_id:
                raise GatewayConflict('HA activation differs from this app runtime')
            await self.gateway.call('resume',{'reconciliation_id':reconciliation['id']})
        self.activation['state'] = 'active'
        await self.marker.async_save(self.activation)
        # Restore the mirror at the consumed prefix. Facts arriving after that
        # point reach accounting one receipt at a time, even after a partial commit.
        checkpoint = self.battery._processing
        through = checkpoint['receipt']-int(not checkpoint['complete']) if checkpoint else 0
        saved=self.battery.store.source_checkpoint
        if saved is None:
            # Explicit one-time upgrade from the original transport archive.
            self.mirror.rows = {}
            cursor = 0
        else:
            self.mirror.context=deepcopy(saved['context'])
            self.mirror.rows=deepcopy(saved['rows'])
            self.mirror.revision=saved['receipt']
            cursor=saved['receipt']
            if cursor!=through: raise GatewayConflict('Source checkpoint does not match completed execution')
        self.mirror.durable_rows=self.mirror.rows
        self.mirror.row_receipts={entity:cursor for entity in self.mirror.rows}
        while cursor < through:
            rows = await asyncio.to_thread(self.inbox.after,cursor)
            if not rows:
                raise GatewayConflict('Execution checkpoint is ahead of the receipt inbox')
            for row in rows:
                if row['ordinal'] > through:
                    break
                self.mirror.apply(row,notify=False)
                cursor = row['ordinal']
        # HomeHost restores old grants as revoked. The remote writer stays
        # disabled until all the already received observations have been consumed.
        await self.battery.start()
        await self.consume()
        if self.battery._processing != self.battery.received_checkpoint():
            raise GatewayConflict('Startup accounting prefix is not durably committed')
        self.writer.enabled = True
        await self.devices.synchronize((self.household.optimisation_plan or {}).get('device_models',[]),
                                       options=self.household.resolved_options())
        self.started = True
        await self.controller.async_start(reason='app_migration_or_restart')
        await self.admit_sources()

    async def admit_sources(self):
        # Bindings and the configuration revision form one installation. A
        # settings save must not overtake this request on its way to HA.
        async with self.configuration.lock:
            h = self.household
            slot = h.current_plan_slot
            paused = pool_paused(self.controller.status.get('pool',{}),slot,h.optimisation_plan,
                self.mirror.read,self.controller.ownership)
            value = dict(revision=self.configuration.revision,
                bindings=source_bindings(h.resolved_options(),(h.optimisation_plan or {}).get('device_models', [])),
                pool_pause=(dict(entity=self.controller.status['pool']['control_entity'],
                    until=(datetime.fromisoformat(slot['start'].replace('Z','+00:00'))+timedelta(minutes=15)).isoformat()) if paused else None))
            if value != self._source_admission:
                await self.gateway.call('source',dict(operation='admission',body=value))
                self._source_admission = value
                self.live_revision = None

    async def consume(self):
        async with self.consume_lock:
            return await self._consume()

    @profiled('receipt_consume')
    async def _consume(self):
        previous = self.battery.received_checkpoint()
        cursor = previous['receipt']-int(not previous['complete']) if previous else 0
        target = await asyncio.to_thread(self.inbox.through)
        while cursor < target:
            rows = await asyncio.to_thread(self.inbox.after,cursor)
            if not rows:
                raise GatewayConflict('Receipt inbox lost its committed prefix')
            for row in rows:
                if row['ordinal'] > target:
                    break
                with self.profiler.measure('receipt_apply'):
                    self.mirror.apply(row,notify=self.started)
                await self.battery.ingest_receipt(self.identity,row,replay=not self.started)
                cursor = row['ordinal']
                self.processed_receipts += 1
                if self.started and row['kind']=='configuration':
                    self._source_admission = None
                    self.scheduler.request('configuration_update')
                    self.wake_projection.set()
                    if self.household.options_update_requires_reload():
                        await self.replan_all()
                elif self.started and row['kind'] == 'observation':
                    observation = row['payload']
                    if observation['kind'] == 'state_change' and observation['entity_id'] in self.pool_power_entities:
                        self.wake_projection.set()
            # Reuse the inbox's bounded pages. Startup saves once per page;
            # live operation keeps its existing five-second durability cadence.
            await self.battery.commit_evidence(force=not self.started)
            await self.acknowledge_processed()
        await self.battery.commit_evidence(force=not self.started)
        await self.acknowledge_processed()
        return cursor

    async def acknowledge_processed(self):
        saved=self.battery.store.source_checkpoint
        if saved is not None:
            completed=saved['receipt']
            if completed != self._processed_ack:
                await asyncio.to_thread(self.inbox.retire,completed)
                await self.gateway.call('ack_processed',{'through':completed})
                self._processed_ack = completed

    async def receipts(self):
        after = {'receipts':0, 'requests':0, 'heating':0, 'heating_capacity':0}
        while True:
            changed = await self.gateway.call('updates', {'after':after})
            if changed['requests'] != after['requests']:
                for request in await self.gateway.call('requests',{}):
                    self.spawn(self.answer(request),'shs_app_request_'+request['operation'])
            if changed['heating'] != after['heating']:
                self.scheduler.request('heating_override')
                self.wake_projection.set()
            if changed['receipts'] != after['receipts']:
                page = await self.gateway.receive()
                while page['through'] < page['high']:
                    page = await self.gateway.receive()
            await self.consume()
            if changed['heating_capacity'] != after['heating_capacity']:
                zones = heating_members(self.devices.heating)
                slot = self.household.current_plan_slot or {}
                commands = slot.get('device_commands')
                if isinstance(commands, dict):
                    zones.update('device:' + key for key, command in commands.items()
                                 if isinstance(command, dict) and
                                 (command.get('type') in ('room_relay', 'heating_schedule', 'switch_schedule') or 'room_target_c' in command))
                if zones:
                    self.scheduler.request('heating_capacity', zones)
            after = changed

    async def battery_inputs(self):
        await self.admit_sources()
        live = await self.gateway.call('source',dict(operation='live',body={'after':self.live_revision}))
        await self.receive_through(live['through'])
        await self.consume()
        if (live['configuration_revision'] == self.configuration.revision
                == self.mirror.context['configuration_authority']['revision']):
            self.mirror.apply_live(live['rows'], through=live['through'])
            self.live_revision = live['revision']
        else:
            self.live_revision = None
        self.source_counts = live['counts']
        await self.battery.commit_evidence()
        await self.household.async_battery_inputs_refresh()
        await self.consume()

    def native_configuration(self,options):
        home=self.mirror.context['home']
        resolved=resolve_configuration(options,home['latitude'],home['longitude'])
        return {**native_options(resolved),'_observed_entities':sorted(configured_entity_ids(resolved))}

    def configuration_applied(self):
        for drain in self.history_drains.values():
            drain.wake.set()
        if self.started:
            self.scheduler.request('configuration_applied')

    async def evaluate_controller(self):
        try:
            await self.controller.async_tick()
        except ConfigurationPending:
            self.scheduler.request('configuration_update')

    def meter_aliases(self):
        """``{device key: entity}`` for each device whose meter no longer has the key as its name."""
        data = self.configuration.data if self.configuration is not None else None
        meters = data['applied_options'].get(device_meters.OPTION) if data else None
        return meters if isinstance(meters, dict) else {}

    async def follow_entity_renames(self):
        """Rewrite the settings for entities renamed in Home Assistant. Never stops a projection.

        A device's meter is the exception: the device keeps its key, and the
        settings record which entity the meter is now (shs_core.device_meters).
        """
        if self.entity_identities is None or self.configuration is None or not self.mirror.context:
            return
        try:
            await self._follow_entity_renames()
        finally:
            self.note_deleted_meters()

    async def _follow_entity_renames(self):
        checked = None
        try:
            context = self.mirror.context
            options = self.configuration.options()
            configured = configured_entity_ids(options)
            present = context.get('entity_ids') or ()
            known = await self.entity_identities.remember(configured, context.get('entity_registry_ids') or {})
            devices = self.device_identities.devices if self.device_identities is not None else {}
            keys = entity_renames.device_keys(options) | set(devices)
            # A device's key is not an entity to rename: its meter is followed below.
            lost = {entity: identity for entity, identity in entity_renames.lost(known, configured, present).items()
                    if entity not in keys}
            meters = device_meters.aliases(options)
            lost_meters = device_meters.lost(keys, meters, devices, known, present)
            checked = (tuple(sorted(lost.items())), tuple(sorted(lost_meters.items())), id(context))
            if not lost and not lost_meters:
                self.deleted_meters = set()
                return
            if checked == self.rename_checked:
                return
            current = await self.gateway.call('source', {'operation': 'entity_names',
                'body': {'registry_ids': sorted({*lost.values(), *lost_meters.values()})}})
            self.rename_checked = checked
            names = entity_renames.renames(lost, current)
            followed, deleted = device_meters.followed(meters, lost_meters, current)
            rewritten = device_meters.with_aliases(entity_renames.renamed(options, names), followed)
            self.deleted_meters = deleted
            if rewritten != options:
                await self.configuration.commit(self.configuration.revision, rewritten, uuid4().hex)
                logging.getLogger(__name__).info('Settings follow entities renamed in Home Assistant: %s; device meters: %s',
                                                 names, {key: followed.get(key, key) for key in lost_meters if key not in deleted})
        except Exception as error:
            # An older gateway does not offer the lookup; the entity then reads as missing, as before.
            self.rename_checked = checked
            logging.getLogger(__name__).warning('Renamed entities could not be followed: %s', error)

    async def assign_meters(self, dashboard_ids, registry_ids, present):
        """Which device each Energy Dashboard meter is: ``[(dashboard ID, device key, entity or None)]``.

        A meter seen for the first time and a meter under a new name are recorded
        before the answer, so a device is only named once its readings can be
        found. Never raises: what cannot be recorded now is recorded next time.
        """
        identities = self.device_identities
        if identities is None or self.configuration is None:
            return [(entity, entity, entity) for entity in dict.fromkeys(dashboard_ids)]
        options = self.configuration.options()
        meters = device_meters.aliases(options)
        known = self.entity_identities.current() if self.entity_identities is not None else {}
        present = set(present or ())
        current = {}
        by_meter = {entity: key for key, entity in meters.items()}
        asked = sorted({identity for entity in dashboard_ids if entity not in present and entity not in (registry_ids or {})
                        and (identity := identities.devices.get(identities.listed.get(entity) or by_meter.get(entity, entity))
                             or known.get(entity))})
        try:
            if asked:
                current = await self.gateway.call('source', {'operation': 'entity_names', 'body': {'registry_ids': asked}})
            website = set()
            for household in self.households.values():
                website |= await household.async_known_device_keys()
            rows, after, record, listed = device_meters.assigned(dashboard_ids, meters=meters, record=identities.devices,
                adopted=identities.adopted, registry_ids=registry_ids, current=current, listed=identities.listed,
                last_seen=known, present=present, settings_keys=entity_renames.device_keys(options) | website)
            if rows or identities.adopted:
                await identities.remember(record, listed)
            if after != meters:
                await self.configuration.admit(options, device_meters.with_aliases(options, after))
        except Exception as error:
            logging.getLogger(__name__).warning('Device meters could not be recorded: %s', error)
            rows = [(entity, key, meter) for entity, key, meter in
                    device_meters.assigned(dashboard_ids, meters=meters, record=identities.devices, adopted=True,
                        registry_ids=registry_ids, current=current, listed=identities.listed, last_seen=known,
                        present=present, settings_keys=set(dashboard_ids))[0]]
        applied = self.meter_aliases()
        return [(entity, key, meter) for entity, key, meter in rows
                if meter is None or meter == key or applied.get(key) == meter]

    def note_deleted_meters(self):
        """A warning for each Energy Dashboard device whose energy meter was deleted from Home Assistant.

        Only a device the dashboard still lists is named: settings left behind
        by a device that is gone from it are not a fault to report.
        """
        changed = False
        names = getattr(self.editor, 'device_names', {})
        deleted = self.deleted_meters & set(names)
        for key in [key for key in self.operation_errors if key.startswith('deleted_meter:')]:
            if key.removeprefix('deleted_meter:') not in deleted:
                self.operation_errors.pop(key)
                changed = True
        for device in sorted(deleted):
            name = names.get(device) or 'A device'
            item = dict(key='app:deleted_meter:'+device, stage='configuration', severity='warning',
                title=f'{name}: its energy meter is no longer in Home Assistant',
                detail='The energy meter this device was read from was deleted from Home Assistant. SHS keeps the device, '
                       'its settings and the last setting it sent, but has no electricity readings for it.',
                next_step='Restore the meter in Home Assistant, or remove the device from the Energy Dashboard if it is gone. '
                          'A different meter chosen there is a new device to SHS.',
                fix={'kind': 'none'})
            if self.operation_errors.get('deleted_meter:'+device) != item:
                self.operation_errors['deleted_meter:'+device] = item
                changed = True
        if changed:
            self.wake_projection.set()

    async def tend_room_thermometers(self):
        """Follow renamed thermometers and note ones Home Assistant moved to another room. Never stops a projection."""
        if self.room_thermometers is None or self.configuration is None:
            return
        try:
            async def rewrite(names):
                options = self.configuration.options()
                rooms = {room: ({**bindings, 'temperature_entity_id': names[bindings['temperature_entity_id']]}
                    if isinstance(bindings, dict) and bindings.get('temperature_entity_id') in names else bindings)
                    for room, bindings in (options.get('rooms') or {}).items()}
                if rooms != options.get('rooms'):
                    await self.configuration.commit(self.configuration.revision, {**options, 'rooms': rooms}, uuid4().hex)
            await self.room_thermometers.follow_renames(rewrite)
            await self.room_thermometers.note_areas(room_probes(self.configuration.options()),
                (self.mirror.context or {}).get('entity_areas', {}))
        except Exception as error:
            logging.getLogger(__name__).warning('Room thermometers could not be tended: %s', error)

    def next_car_charge(self, options):
        """The accepted plan's next charging period, for the reminder to plug in the car."""
        try:
            plan, slot = self.household.binding_plan_for('ev', options)
            return next_charge(plan, datetime.now(timezone.utc)) if slot else None
        except Exception:
            LOGGER.exception('The next planned car charge could not be read; only the plug-in reminder is affected')
            return None

    def planning_status(self, options):
        """Whether the server could make a plan, for the planning alert. None while planning is turned off."""
        try:
            if options.get('planning_mode', 'live') != 'live':
                return None
            return planning_status(self.household.optimisation_plan, self.household.attention_items)
        except Exception:
            LOGGER.exception('The planning status could not be read; only the planning alert is affected')
            return None

    @profiled('projection')
    async def project(self):
        await self.follow_entity_renames()
        await self.tend_room_thermometers()
        try:
            h = self.household
            self.cached = dict(devices=await h.async_cached_device_configuration(),
                               planning=await h.async_cached_planning_configuration())
            if h.optimisation_plan is not self.display_plan.source:
                with self.profiler.measure('display_plan_build'):
                    self.display_plan.get(h.optimisation_plan)
            with self.profiler.measure('projection_build'):
                value = runtime_projection(h,self.cached,self.repairs,plan=self.display_plan.value)
            value['app_url'] = self.app_url
            value['configuration'] = self.configuration.status()
            if self.started:
                devices = await self.editor.devices(self.cached['planning'], include_suggestions=False,
                                                    context=self.mirror.context)
                value['execution_devices'] = [{key:deepcopy(device.get(key)) for key in
                    ('key','name','planned','system_member','permission','mode','category','equipment_area')}
                    for device in devices]
                with self.profiler.measure('native_projection_build'):
                    native = project_entities(self,devices)
                    self.pool_power_entities = set()
                    for sensor in native['sensors']:
                        if sensor.get('equipment_owner') == 'pool':
                            source = native['values'][sensor['unique_id']]['attributes']['power_source']
                            if source:
                                self.pool_power_entities.add(source)
                    options = h.resolved_options()
                    car_charge = self.next_car_charge(options)
                    planning = self.planning_status(options)
                    names = self.mirror.context.get('area_names', {})
                    for device in value['execution_devices']:
                        owner = device['permission']['controller_id']
                        mapping = options.get('device_control_mappings', {}).get(device['key'], {})
                        kind = mapping.get('control_type')
                        if owner.startswith('device:') and (device['category'] == 'heating'
                                or device['category'] == 'pool_heating' and kind == 'setpoint'):
                            area = mapping.get('room_area_id')
                            if area and kind in ('setpoint', 'switch_schedule'):
                                device.update(room_area_id=area, room_name=names.get(area))
                            selected, slot = h.binding_plan_for(owner, options)
                            if area and selected and slot:
                                from shs_core.room_targets import room_target
                                try:
                                    target = room_target(selected, slot, area, device['key'])
                                    device.update(planned_room_target_c=target.target_c, scheduled_floor_c=target.floor_c, scheduled_room_mode=target.mode)
                                except ValueError:
                                    pass
                            try:
                                command = slot_command(slot or {}, device['key'])
                            except ValueError:
                                continue
                            if command.get('type') == 'heating_schedule':
                                device['scheduled_heating'] = command['heating']
                            elif command.get('type') == 'switch_schedule':
                                device['scheduled_heating'] = command['on_seconds'] > 0
                            elif command.get('type') == 'setpoint':
                                device['planned_target_c'] = command['target_c']
                                if 'room_target_c' in command:
                                    device['planned_room_target_c'] = command['room_target_c']
                            elif command.get('type') == 'room_relay' and command['room_key'] == area:
                                device['planned_room_target_c'] = command['target_c']
            self.publish_ui(value)
        except Exception as error:
            self.operation_error('projection_build', error)
            raise
        else:
            self.operation_error('projection_build', None)
        if self.started:
            try:
                await self.gateway.project(dict(schema=2,entities=native,car_charge=car_charge,planning=planning,execution_devices=value['execution_devices'],
                    configuration=value['configuration'],repairs=value['repairs'],app_url=self.app_url))
            except AdmissionPending:
                # Metadata is still being captured. Publish the next projection
                # on the normal cadence once the gateway can accept it.
                self.wake_projection.set()
            except Exception as error:
                self.operation_error('projection', error, stage='projection')
                raise
            else:
                self.operation_error('projection', None, stage='projection')

    async def projections(self):
        retries = RetryBackoff()
        while True:
            await self.wake_projection.wait()
            self.wake_projection.clear()
            try:
                await self.project()
            except Exception as error:
                if critical_runtime_error(error):
                    raise
                LOGGER.warning('Status projection failed; execution continues: %s', error)
                await asyncio.sleep(retries.next())
                self.wake_projection.set()
            else:
                retries.reset()
                await asyncio.sleep(1)

    async def periodic(self, operation, seconds, offset=None, *, wake=None):
        """Run `operation` every `seconds`. With `offset`, each run starts that
        many seconds after a multiple of `seconds`, so the cadence cannot drift
        by the operation's own run time."""
        profile = PERIODIC_PROFILES.get(operation.__name__)
        while True:
            if wake is not None:
                wake.clear()
            try:
                if profile:
                    with self.profiler.measure(profile):
                        await operation()
                else:
                    await operation()
                self.operation_error('periodic:'+operation.__name__, None)
            except Exception as error:
                self.operation_error('periodic:'+operation.__name__, error)
                if critical_runtime_error(error): raise
                LOGGER.warning('Background operation %s failed: %s: %s',operation.__name__,type(error).__name__,error,exc_info=LOGGER.isEnabledFor(logging.DEBUG))
            delay = seconds if offset is None else seconds_until_aligned(time.time(), seconds, offset)
            if wake is None:
                await asyncio.sleep(delay)
            else:
                with suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), delay)

    async def planning(self, household):
        await asyncio.sleep(OPTIMISATION_STARTUP_DELAY_SECONDS)
        await self.complete_backend_selection(household)
        # Only the selected backend can request a replacement here. An
        # observer's recommendation leaves its plan in place, so continue on
        # the regular exchange cadence while waiting for a new plan.
        while household is self.household and household._plan_configuration_changed:
            await self.request_plan(household)
            if household._plan_configuration_changed:
                await asyncio.sleep(5)
        drain = next(value for value in self.history_drains.values() if value.household is household)
        await self.periodic(drain.plan_exchange,PLAN_EXCHANGE_INTERVAL_MINUTES*60,
            offset=random.uniform(*PLAN_EXCHANGE_OFFSET_SECONDS))

    async def complete_backend_selection(self, household):
        if household is not self.household or self.backends.data['admitted_for'] == self.environment:
            return
        # Selecting a source is an explicit request for its executable plan.
        # A background force_plan exchange only recommends a manual replan.
        # Keep the durable selection unsettled until the fresh plan is accepted,
        # so a restart resumes pending work rather than losing the handover.
        while household._plan_configuration_changed:
            exchange = await household.async_cached_exchange_status()
            if not (exchange['planning_job'] or exchange['planning_submission']):
                await self.request_plan(household)
            if household._plan_configuration_changed:
                await asyncio.sleep(5)
        await self.backends.settled()

    async def request_plan(self, h):
        if h is not self.household:
            await h.async_optimisation_push(force_plan=True)
            return True
        exchange = await h.async_cached_exchange_status()
        if exchange['planning_job'] or exchange['planning_submission']:
            return True
        request_id = await h.client.request_replan()
        if await h.async_answer_replan(request_id):
            return True
        # The server retains an unacknowledged observer request. Re-answer it
        # with current execution evidence after promotion; never discard its
        # identity or replace a job concurrently admitted by the listener.
        exchange = await h.async_cached_exchange_status()
        if not (exchange['planning_job'] or exchange['planning_submission']):
            await h.async_optimisation_push(force_plan=True,replan_request_id=request_id)
        return True

    async def cloud_job(self, environment, operation, *, stage):
        """A failed cloud session cannot stop its sibling or the physical owner."""
        retries = RetryBackoff()
        while True:
            try:
                await operation()
                return
            except Exception as error:
                self.households[environment]._pipeline_error(stage, error)
                self.wake_projection.set()
                await asyncio.sleep(retries.next())

    async def restart(self):
        await self.restart_requested.wait()
        raise BackendChanged()

    def request_restart(self):
        asyncio.get_running_loop().call_later(0.5,self.restart_requested.set)

    def vacation_seen(self, value):
        """Vacation mode is the household's own instruction: a change asks for a plan itself.

        Owner decision, 5 December 2026 (docs/vacation-mode.md). What the newest snapshot sent
        to each backend was made under is kept by that backend's household, so a change made
        while the app was stopped is still planned for when it starts.
        """
        for household in self.households.values():
            household.vacation = value
        key = planning_key(value)
        now = datetime.now(timezone.utc)
        if key == self._vacation_requested or all(planned_for(h.vacation_submitted, key, now) for h in self.households.values()):
            return
        self._vacation_requested = key
        for environment, household in self.households.items():
            if not planned_for(household.vacation_submitted, key, now):
                self.spawn(self.cloud_job(environment, lambda h=household: self.vacation_plan(h, key), stage='upload'),
                    'vacation_replan_'+environment)

    async def vacation_plan(self, h, key, *, wait=30, longest=900):
        """Ask until a snapshot carries the change: a plan already being made was captured before it."""
        while planning_key(h.vacation) == key and not planned_for(h.vacation_submitted, key, datetime.now(timezone.utc)):
            h._plan_configuration_changed = True
            await self.request_plan(h)
            if not planned_for(h.vacation_submitted, key, datetime.now(timezone.utc)):
                await asyncio.sleep(wait)
                wait = min(longest, wait * 2)

    async def replan_all(self):
        for environment, household in self.households.items():
            household._plan_configuration_changed = True
            self.spawn(self.cloud_job(environment,lambda h=household:self.request_plan(h),stage='upload'),
                'configuration_replan_'+environment)

    async def select_backend(self, body):
        environment = body['environment']
        if environment not in self.households:
            raise BackendSetupError('Pair this backend before selecting its plan',
                {f'backend_{environment}_pairing_code':'Pairing is required'})
        h = self.households[environment]
        status = await h.client.status()
        validate_server_contract(status)
        if not status.get('subscription_active'):
            raise ValueError('Activate a subscription on the selected backend billing page')
        await h.async_refresh_device_configuration()
        choices = await h.async_cached_planning_configuration()
        transfer_admissions(self.configuration.options(),choices['devices'],choices['home'])
        if not h.optimisation_plan or h._plan_configuration_changed or h.optimisation_plan.get('status') != 'ready':
            raise ValueError('Wait for this backend to finish a fresh plan before selecting it')
        validate_plan_contract(h.optimisation_plan,datetime.now(timezone.utc))
        await self.backends.change(environment,body['backend_revision'],body['request_id'])

    async def pair_backend(self, body):
        environment = body['environment']
        if environment not in URLS:
            raise ValueError('Choose production or test')
        client = ShsApiClient(self.http,URLS[environment],'',app_version=(self.paired_release or {}).get('app_version'))
        code = body.get('pairing_code')
        if not isinstance(code,str) or not code.strip():
            raise BackendSetupError('Enter the pairing code from this backend',
                {f'backend_{environment}_pairing_code':'Pairing code is required'})
        try:
            result = await client.pair(code.strip(),'SHS Energy App '+environment)
        except ShsApiError as error:
            raise BackendSetupError(str(error),{f'backend_{environment}_pairing_code':str(error)}) from error
        current_home = self.backends.credentials().get('home_id')
        if not current_home or result.get('home_id') != current_home:
            raise ValueError('Pair the same home on both backends')
        await self.backends.change(environment,body['backend_revision'],body['request_id'],
            credentials={**result,CONF_BASE_URL:URLS[environment]})

    async def resources(self):
        values = await asyncio.to_thread(process_resources)
        received = await asyncio.to_thread(self.inbox.through)
        checkpoint = self.battery.store.source_checkpoint
        completed = checkpoint['receipt'] if checkpoint else 0
        self.profiler.sample(values,{**self.battery.resource_counts(),
            **{'source_'+key:value for key,value in self.source_counts.items()},
            'app_processed_receipts':self.processed_receipts,'app_receipt_backlog':max(0,received-completed)})
        self.profiler.log_sample()
        self.wake_projection.set()

    async def answer(self, request):
        h, op, body = self.household, request['operation'], request['body']
        result, error = None, None
        try:
            if op == 'configuration':
                result = await self.editor.action(body['operation'],body['body'])
                if body['operation'] == 'control': result = {'revision':result['revision']}
            elif op == 'refresh': result = await h.async_request_refresh()
            elif op == 'refresh_devices': result = await h.async_refresh_device_configuration()
            elif op == 'cached_devices': result = await h.async_cached_device_configuration()
            elif op == 'cached_home': result = await h.async_cached_home_configuration()
            elif op == 'cached_planning': result = await h.async_cached_planning_configuration()
            elif op == 'cached_exchange': result = await h.async_cached_exchange_status()
            elif op == 'report_mapping': result = await h.async_report_device_mapping(body['device_key'],body['mappings'])
            elif op == 'replan':
                result = await self.request_plan(h)
                if h.last_optimisation_error: raise ValueError(h.last_optimisation_error)
            elif op == 'backfill_prices': result = await h.async_backfill_prices(body['days'])
            elif op == 'tick':
                snapshot = await self.gateway.snapshot()
                await self.receive_through(snapshot['through'])
                await self.consume()
                if body.get('configuration_changed'): h._plan_configuration_changed = True
                await h.async_battery_inputs_refresh()
                await self.evaluate_controller()
            elif op == 'optimisation': result = await h.async_optimisation_push(force_plan=body['force_plan'])
            elif op == 'runtime_report': result = await h.async_report_runtime()
            elif op == 'profile':
                seconds = body.get('allocation_seconds',0)
                if seconds: self.battery.profiler.start_allocations(seconds,asyncio.to_thread)
                result = self.profiler.snapshot(self.battery.resource_counts(),include_samples=True)
            elif op == 'configuration_changed':
                h._plan_configuration_changed = True
                result = await h.async_refresh_device_configuration()
            else: raise ValueError('App request is not implemented: '+op)
            await self.project()
        except Exception as exception:
            error = str(exception)
            LOGGER.warning('App request %s failed: %s: %s',op,type(exception).__name__,exception,exc_info=LOGGER.isEnabledFor(logging.DEBUG))
        await self.gateway.call('reply',{'request_id':request['id'],'result':result,'error':error})

    async def calendar(self):
        # Each backend owns its successful clocks. A failed source cannot
        # advance its clock or prevent a healthy backend from being refreshed.
        last_quarter, last_day = {}, {}
        while True:
            for environment, household in self.households.items():
                stage = 'price_sensors'
                try:
                    now = household.local_now()
                    quarter = (now.date(),now.hour,now.minute//15,now.fold)
                    new_quarter = quarter != last_quarter.get(environment)
                    if new_quarter:
                        await household.async_price_refresh()
                        household._pipeline_error(stage, None)
                        last_quarter[environment] = quarter
                    daily_due = last_day.get(environment) != now.date() and (now.hour,now.minute) >= (PUSH_TIME_HOUR,PUSH_TIME_MINUTE)
                    history = daily_due or (new_quarter and any(
                        item.get('stage') in ('history_pricing','history_upload') for item in household.attention_items))
                    if history:
                        stage = 'history_upload'
                        with self.profiler.measure('history_upload'):
                            await household.async_scheduled_push()
                    if daily_due:
                        last_day[environment] = now.date()
                except Exception as error:
                    if critical_runtime_error(error):
                        raise
                    household._pipeline_error(stage,error)
                    self.wake_projection.set()
                    LOGGER.warning('%s calendar %s failed; other backends continue: %s',environment,stage,error)
            await asyncio.sleep(5)

    async def run(self):
        try:
            LOGGER.debug('Restoring saved runtime and connecting to the HA gateway')
            await self.load()
            LOGGER.info('Runtime loaded; reconciling ownership and replaying queued observations')
            await self.activate()
            LOGGER.info('Runtime active; battery_mode=%s plan_id=%s processed_receipts=%s',
                self.battery.snapshot().get('mode'),(self.household.optimisation_plan or {}).get('plan_id'),self.processed_receipts)
            # Cloud jobs start only after the durable ownership handover.
            self.wake_projection.set()
            jobs = [self.spawn(self.receipts(),'receipts'),self.spawn(self.projections(),'projections'),
                self.spawn(self.periodic(self.battery_inputs,5,wake=self.wake_battery),'battery_inputs'),
                self.spawn(self.periodic(self.resources,60),'runtime_resources'),self.spawn(self.calendar(),'calendar'),
                self.spawn(self.restart(),'backend_restart')]
            self.spawn(self.cloud_job(self.environment, self.editor.import_device_setups, stage='website_choices'),
                       'device_settings_import')
            for environment, h in self.households.items():
                async def sync_rooms(environment=environment, household=h):
                    async def publish():
                        await self.room_connections.sync(environment)
                        household._pipeline_error('room_connections', None)
                    await self.cloud_job(environment, publish, stage='room_connections')
                operations = [('planning','upload',lambda h=h:self.planning(h)),
                    ('heating_history','heating_inputs',self.history_drains[environment].run),
                    ('room_connections','room_connections',lambda sync=sync_rooms:self.periodic(sync,15)),
                    ('cloud_refresh','cloud_status',lambda h=h:self.periodic(h.async_request_refresh,60)),
                    ('room_observations','room_observations',lambda h=h:self.periodic(h.async_room_observations,60)),
                    ('input_accuracy','cloud_status',lambda h=h:self.periodic(h.async_report_input_accuracy,60)),
                    ('replan_listener','notifications',h.async_replan_listener),('planning_delivery','delivery',h.async_planning_delivery)]
                for name, stage, operation in operations:
                    jobs.append(self.spawn(self.cloud_job(environment,operation,stage=stage),name+'_'+environment))
            done,_ = await asyncio.wait(jobs,return_when=asyncio.FIRST_EXCEPTION)
            for task in done: task.result()
        finally:
            await self.close()

    async def close(self):
        if self.closed: return
        self.closed = True
        if self.writer: self.writer.revoke()
        if self.scheduler: self.scheduler.close()
        for handle in self.timers: handle.cancel()
        for task in tuple(self.tasks): task.cancel()
        await asyncio.gather(*self.tasks,return_exceptions=True)
        if self.battery: await self.battery.close(release=False)
        if self.controller: await self.controller.async_stop()
        for h in self.households.values(): await h.connection_health.close()
        for store in self.record_stores: await store.async_close()
        for h in self.households.values(): h.battery_live_inputs.close()
        if self.gateway: await self.gateway.close()
        if self.inbox: await asyncio.to_thread(self.inbox.close)
        if self.lease: await asyncio.to_thread(self.lease.close)
