"""Real cold import, app composition and gateway activation without a cloud call."""
import asyncio
from copy import deepcopy
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.append(str(Path(__file__).parents[2]/'tests'))
import test_migration_export as export_fixtures
from shs_app.migration_import import import_export
from shs_app.gateway_seed import seed_gateway
from shs_app.engine import AppEngine, seconds_until_aligned
from shs_core.const import CONF_BASE_URL, CONF_DEVICE_TOKEN
from shs_core.gateway_journal import AdmissionPending, ConfigurationPending, GatewayJournal, GatewayConflict, digest
from shs_core.gateway_service import GatewayService, AppConnection
from shs_core.gateway_stream import GatewayStream, GatewayRecord, GatewayOperations, GatewayCommands
from shs_core.device_gateway import DeviceGateway
from shs_core.battery_gateway import BatteryGateway
from shs_core.controller_inputs import ControllerInputs
from shs_core.command_transport import CommandTransport
from shs_core.native_commands import NativeExecutor
from shs_core.configuration_schema import resolve_configuration
from shs_core.command_journal import CommandJournal
from shs_core.household_ports import HomeFacts
from shs_core.execution_configuration import ExecutionConfiguration
from shs_wire.protocol import offer


class InProcessClient:
    service = None
    def __init__(self,session,url,token,identity,inbox,paired_release=None,profiler=None):
        self.profiler = profiler
        self.identity,self.inbox = identity,inbox
        self.peer = AppConnection(self.service)
        self.connected = None
        self.number = 0
    async def call(self,operation,body,*,cancel_commands=False):
        self.number += 1
        return (await self.peer.request({'id':self.number,'operation':operation,'body':body}))['result']
    async def connect(self):
        self.connected = await self.call('connect',{'identity':self.identity,'instance':'app'})
    async def project(self,value):return await self.call('projection',{'value':value})
    async def snapshot(self):return await self.call('snapshot',{})
    async def receive(self):
        page = await self.call('receipts',{'after':self.inbox.through(),'limit':256})
        through = self.inbox.receive(page)
        await self.call('ack_delivery',{'through':through})
        return page
    async def close(self):
        self.connected = None
        await self.peer.close()


class LoopbackSocket:
    """HA's WebSocket envelope around the real gateway service, with a busy journal."""
    def __init__(self,service):
        self.peer = AppConnection(service)
        self.replies = asyncio.Queue()
        self.replies.put_nowait({'type':'auth_required'})
        self.busy = {}
        self.work = set()
    def hold(self,operation):
        self.busy[operation] = asyncio.Event()
        return self.busy[operation]
    async def receive_json(self, **kwargs):
        reply = await self.replies.get()
        if reply is None:raise TypeError('Received message 8:1000 is not str')
        return reply
    async def send_json(self,value, **kwargs):
        if value['type'] == 'auth':
            self.replies.put_nowait({'type':'auth_ok'})
            return
        task = asyncio.create_task(self.answer(value))
        self.work.add(task)
        task.add_done_callback(self.work.discard)
    async def answer(self,value):
        request = {key:value[key] for key in ('id','operation','body')}
        connecting = request['operation'] == 'connect'
        if connecting:
            request['body'] = {key:item for key,item in request['body'].items() if key != 'contract'}
        try:
            if request['operation'] in self.busy:
                await self.busy[request['operation']].wait()
            result = (await self.peer.request(request))['result']
            if connecting:result['contract'] = offer('companion')
            reply = dict(success=True,result=result)
        except (ValueError,KeyError,TypeError,RuntimeError) as error:
            stale = self.peer.closed or self.peer.service.closed or self.peer.service.connection is not self.peer
            reply = dict(success=False,error=dict(code='shs_gateway_stale' if stale else
                'shs_gateway_configuration_pending' if isinstance(error, ConfigurationPending) else
                'shs_gateway_admission' if isinstance(error, AdmissionPending) else 'shs_gateway_rejected',message=str(error)))
        self.replies.put_nowait(dict(id=value['id'],type='result',**reply))
    async def close(self):
        self.peer.disconnected()
        await self.peer.close()
        self.replies.put_nowait(None)


class EngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await export_fixtures.ExportTests.asyncSetUp(self)
        self.entry['data'] = {CONF_BASE_URL:'https://vxqpgbzseckgceopitpm.supabase.co/functions/v1',CONF_DEVICE_TOKEN:'fixture-secret'}
        self.entry['options'] = {'planning_mode':'off'}
        (self.storage/'core.config_entries').write_text(json.dumps({'data':{'entries':[self.entry]}}))
        writer = self.storage/'shs_energy.battery_writer.entry'
        writer.write_text(json.dumps({'version':1,'key':writer.name,'data':dict(schema='battery-writer-v1',owner='legacy',epoch=0,surfaces=[])}))
        exported = export_fixtures.ExportTests.capture(self)
        self.pair = dict(protocol=2,app_version='app',integration_version='companion',core_sha256='a'*64)
        self.imported = import_export(exported,self.root/'runtime',source_release='preparation',pair=self.pair)
        gateway_path = seed_gateway(self.imported,self.storage,require_core_stopped=lambda:None)
        self.gateway_journal = GatewayJournal(gateway_path).open()
        self.addCleanup(self.gateway_journal.close)
        self.stream = GatewayStream(self.gateway_journal)
        self.stream.start()
        self.addAsyncCleanup(self.stream.close)
        proof = json.loads((self.imported/'import.json').read_bytes())
        identity = {key:proof[key] for key in ('entry_id','migration_id','export_sha256','pair')}
        self.native_calls = []
        self.external_import_w = 1000
        self.grid_charge_hold = False
        self.import_limit_w = 10000
        async def send(*args):self.native_calls.append(args)
        async def request(operation,body):
            if operation=='credentials':return self.entry['data']
            if operation=='battery_capacity':
                return {'external_import_w':self.external_import_w, 'import_limit_w':self.import_limit_w,
                        'observed_house_w':1000, 'grid_charge_hold':self.grid_charge_hold}
            if operation=='catalog':return dict(context=self.context,states={},preferences={},meter_areas={})
            if operation in ('states','statistics'):return {}
            if operation == 'configure': return await self.configuration.install(body)
            if operation == 'admission':
                from shs_core.source_admission import validate_bindings
                validate_bindings(body['bindings'])
                self.assertEqual(body['revision'],self.configuration.value['revision'])
                await self.stream.call('save_record','source_admission',body)
                return {}
            if operation == 'live':
                snapshot = await self.stream.call('snapshot',self.service.session())
                return dict(through=snapshot['through'],revision=0,
                            configuration_revision=self.configuration.value['revision'],rows={},counts={})
            raise AssertionError('unexpected source request '+operation)
        source = SimpleNamespace(options=lambda:resolve_configuration(self.entry['options'],59,18),
            physical_controls=lambda:{},request=request,publish=__import__("unittest.mock",fromlist=["AsyncMock"]).AsyncMock())
        self.service = GatewayService(self.stream,identity,source)
        self.context = dict(home=dict(latitude=59,longitude=18,language='en',timezone='Europe/Stockholm',temperature_unit='°C'),
            entity_ids=[],entity_names={},area_names={},entity_areas={},platforms={})
        async def capture():
            await self.service.configuration_changed(dict(self.context,options=self.configuration.options(),
                configuration_authority={k:self.configuration.value[k] for k in ('revision','digest')}))
        self.configuration = ExecutionConfiguration(GatewayRecord(self.stream,'execution_configuration'),
            self.service.invalidate_configuration,capture)
        await self.configuration.load(self.entry['options'])
        source.options = lambda:resolve_configuration(self.configuration.options(),59,18)
        native_journal = GatewayCommands(self.stream)
        native = NativeExecutor(CommandTransport(native_journal,native_journal.execute),lambda e:None,lambda:'°C',send)
        self.service.physical = DeviceGateway(ControllerInputs(lambda e:None,lambda:'°C',lambda e:None),source.options,
            GatewayRecord(self.stream,'ownership'),native,authorize=self.service.authorize_device,before_external=lambda device, **command:True,
            operations=GatewayOperations(self.stream,self.service.session))
        self.service.battery = BatteryGateway(self.stream,self.service.physical,source.options,lambda e:None,
            lambda:int(datetime.now(timezone.utc).timestamp()*1000),authorize=self.service.authorize,
            session=self.service.session,context=self.service.context)
        await self.service.physical.load()
        await self.service.battery.open()
        await capture()
        InProcessClient.service = self.service
        self.patcher = patch('shs_app.engine.GatewayClient',InProcessClient)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.published = []

    def engine(self):
        engine = AppEngine(self.imported,object(),'fixture','fixture',paired_release=self.pair,publish=self.published.append)
        self.addAsyncCleanup(engine.close)
        return engine

    def dashboard(self, engine):
        from shs_app.server import Dashboard
        (self.root/'bundle.json').write_text(json.dumps({'protocol':2,'integration_version':'companion'}))
        (self.root/'app.json').write_text('{"version":"app"}')
        dashboard=Dashboard(self.root,self.root)
        dashboard.engine=engine
        engine.publish_ui=dashboard.publish_runtime
        return dashboard

    async def test_room_connections_action_uses_local_authority_without_changing_permissions(self):
        from unittest.mock import AsyncMock
        engine = self.engine()
        await engine.load()
        await engine.activate()
        engine.editor.context = {'area_names': {'hall': 'Hall', 'office': 'Office'}}
        client = engine.household.client
        with (patch.object(client, 'read_room_connections', AsyncMock(return_value={'connections': []})),
              patch.object(client, 'publish_room_connections', AsyncMock(side_effect=lambda document: document))):
            await engine.room_connections.sync(engine.environment)
        before = deepcopy(engine.configuration.options())
        native = deepcopy(self.configuration.options())
        with (patch.object(engine.editor, 'refresh_catalog', AsyncMock()),
              patch.object(engine.editor, 'view', AsyncMock(return_value={'saved': True}))):
            result = await engine.editor.action('save_room_connections', {
                'expected_revision': engine.configuration.revision, 'request_id': 'save-map',
                'connections': [{'rooms': ['office', 'hall']}]})
        self.assertEqual(result, {'saved': True})
        after = engine.configuration.options()
        self.assertEqual(after['room_connections']['connections'], [{'rooms': ['hall', 'office']}])
        self.assertEqual({k: v for k, v in after.items() if k != 'room_connections'},
                         {k: v for k, v in before.items() if k != 'room_connections'})
        self.assertEqual(self.configuration.options(), native)
        self.assertEqual(self.native_calls, [])

    async def test_ha_projection_failure_is_visible_without_a_successful_ha_publication(self):
        from unittest.mock import AsyncMock
        engine=self.engine()
        await engine.load();await engine.activate()
        engine.gateway.connected['contract']={'companion_version':'companion'}
        dashboard=self.dashboard(engine)
        engine.gateway.project=AsyncMock(side_effect=GatewayConflict('HA projection rejected'))
        with self.assertRaisesRegex(GatewayConflict,'HA projection rejected'):
            await engine.project()
        self.assertIsNotNone(dashboard.snapshot,'Local dashboard publication was held behind HA')
        issue=next(i for i in dashboard.payload()['attention'] if i['key']=='pipeline:app:projection')
        self.assertIn('HA projection rejected',issue['detail'])
        engine.gateway.project.side_effect=None
        await engine.project()
        self.assertFalse(any(i['key']=='pipeline:app:projection' for i in dashboard.payload()['attention']))

    async def test_room_save_succeeds_while_ha_captures_the_new_area(self):
        from aiohttp.test_utils import TestClient, TestServer
        from shs_app.server import create_app
        from unittest.mock import AsyncMock

        engine = self.engine()
        await engine.load()
        await engine.activate()
        engine.gateway.connected['contract'] = {'companion_version':'companion'}
        dashboard = self.dashboard(engine)
        source = self.service.source
        request = source.request
        room = {'device_key':'sensor.aircon_energy',
                'meters':['sensor.aircon_energy', 'sensor.aircon_power'], 'area_id':'entrance_hall'}
        areas = dict.fromkeys(room['meters'], 'garage')

        async def move_meters(operation, body):
            if operation != 'device_room':
                return await request(operation, body)
            self.assertEqual(body, room)
            areas.update(dict.fromkeys(body['meters'], body['area_id']))
            # The registry events immediately pause gateway admission while HA
            # captures the new metadata. The two entity updates already succeeded.
            self.service.invalidate_context()
            return {}

        source.request = move_meters
        source.publish.reset_mock()
        engine.wake_projection.clear()
        with (patch.object(engine.editor, 'view', AsyncMock(side_effect=lambda: {'areas': areas.copy()})),
              patch.object(engine, 'cloud_job', AsyncMock())):
            async with TestClient(TestServer(create_app(dashboard, self.root, trusted_peer='127.0.0.1'))) as client:
                async with client.post('/api/configuration/device_room', json=room) as response:
                    result = await response.json()
                    self.assertEqual(response.status, 200, result)
                    self.assertEqual(result['areas'], dict.fromkeys(room['meters'], 'entrance_hall'))

        self.assertTrue(self.service.configuration_pending)
        self.assertTrue(engine.wake_projection.is_set())
        engine.wake_projection.clear()
        await engine.project()
        self.assertTrue(engine.wake_projection.is_set())
        source.publish.assert_not_awaited()
        self.assertNotIn('projection', engine.operation_errors)
        self.service.configuration_pending = False
        await engine.project()
        source.publish.assert_awaited_once()
        self.assertFalse(self.native_calls)

    async def test_room_probe_endpoint_commits_only_selected_source_and_reads_it_back(self):
        from aiohttp.test_utils import TestClient, TestServer
        from shs_app.server import create_app
        from unittest.mock import AsyncMock

        engine = self.engine()
        await engine.load()
        await engine.activate()
        engine.gateway.connected['contract'] = {'companion_version': 'companion'}
        dashboard = self.dashboard(engine)
        room, air, water = 'synthetic_room', 'sensor.synthetic_air', 'sensor.synthetic_water'
        chip = 'sensor.synthetic_air_chip'
        self.context['area_names'][room] = 'Synthetic room'
        for entity in (air, chip):
            self.context['entity_areas'][entity] = room
            self.context['entity_names'][entity] = 'Synthetic air'
            self.context['entity_ids'].append(entity)
        # The thermometer's own chip temperature, on the same device and under the same name.
        self.context['entity_device_ids'] = {air: 'device-air', chip: 'device-air'}
        self.context['diagnostic_entities'] = [chip]
        request = self.service.source.request

        async def catalog(operation, body):
            if operation == 'catalog':
                return dict(context=self.context, states={entity: {
                    'entity_id': entity, 'state': '21', 'last_updated': datetime.now(timezone.utc).isoformat(),
                    'attributes': {'unit_of_measurement': '°C', 'device_class': 'temperature', 'state_class': 'measurement'},
                } for entity in (air, chip)}, preferences={}, meter_areas={})
            return await request(operation, body)

        self.service.source.request = catalog
        before = {**engine.configuration.options(), 'rooms': {room: {'temperature_entity_id': water}},
                  'pool_water_temperature_entity': water}
        await engine.configuration.commit(engine.configuration.revision, before, 'synthetic-source-setup')
        await engine.editor.view()
        before = deepcopy(engine.configuration.options())
        revision = engine.configuration.revision
        expected = {**before, 'rooms': {room: {'temperature_entity_id': air}}}
        body = {'expected_revision': revision, 'request_id': 'synthetic-probe-save',
                'room_key': room, 'temperature_entity_id': air}
        with patch.object(engine, 'cloud_job', AsyncMock()):
            async with TestClient(TestServer(create_app(dashboard, self.root, trusted_peer='127.0.0.1'))) as client:
                # A device's own internal temperature is not accepted as the room's probe.
                response = await client.post('/api/configuration/save_room_probe',
                                             json={**body, 'request_id': 'synthetic-chip', 'temperature_entity_id': chip})
                refused = await response.json()
                self.assertEqual(response.status, 409, refused)
                self.assertIn('own internal temperature', refused['field_errors']['temperature_entity_id'][0])
                self.assertEqual(engine.configuration.revision, revision)
                response = await client.post('/api/configuration/save_room_probe', json=body)
                saved = await response.json()
                self.assertEqual(response.status, 200, saved)
                self.assertEqual(saved['revision'], revision + 1)
                response = await client.post('/api/configuration/get', json={})
                readback = await response.json()
                self.assertEqual(response.status, 200, readback)
                self.assertEqual(readback['configuration']['rooms'][room], expected['rooms'][room])
                self.assertEqual(readback['configuration']['pool_water_temperature_entity'], water)
                self.assertEqual(engine.configuration.options(), expected)
                response = await client.post('/api/configuration/save_room_probe', json=body)
                self.assertEqual(response.status, 200, await response.json())
                self.assertEqual(engine.configuration.revision, revision + 1, 'Lost-reply retry is idempotent')
                response = await client.post('/api/configuration/save_room_probe', json={**body, 'request_id': 'stale-edit'})
                self.assertEqual(response.status, 409, await response.json())
                self.assertEqual(engine.configuration.options(), expected)
        self.assertFalse(self.native_calls, 'Changing an observation never commands a heater')

    async def test_settings_follow_any_entity_home_assistant_renamed_and_a_device_keeps_its_key(self):
        """Synthetic entities. A rename is followed by Home Assistant's permanent ID, also after a restart.

        User requirement, 15 December 2026: a device keeps its identity when its
        meter is renamed, and nobody is asked to rename it back.
        """
        engine = self.engine()
        await engine.load()
        await engine.activate()
        outdoor, humidity, meter = 'sensor.synthetic_outdoor', 'sensor.synthetic_humidity', 'sensor.synthetic_heater_energy'
        options = {**engine.configuration.options(), 'outdoor_temperature_entity': outdoor,
                   'rooms': {'synthetic_room': {'humidity_entity_id': humidity}},
                   'device_modes': {meter: 'monitoring'}, 'excluded_device_readings': [meter],
                   'entities_heating': [meter]}
        await engine.configuration.commit(engine.configuration.revision, options, 'synthetic-rename-setup')
        identities = {outdoor: 'registry-outdoor', humidity: 'registry-humidity', meter: 'registry-meter'}
        engine.mirror.context = {**engine.mirror.context, 'entity_ids': sorted(identities), 'entity_registry_ids': dict(identities),
                                 'entity_names': {}}
        await engine.follow_entity_renames()
        self.assertEqual(engine.entity_identities.current(), identities)
        asked = []
        request = self.service.source.request
        names = {'registry-outdoor': 'sensor.synthetic_garden', 'registry-humidity': 'sensor.synthetic_bath_humidity',
                 'registry-meter': 'sensor.synthetic_office_heater_energy'}

        async def renamed(operation, body):
            if operation == 'entity_names':
                asked.append(body['registry_ids'])
                return {identity: names[identity] for identity in body['registry_ids'] if identity in names}
            return await request(operation, body)

        self.service.source.request = renamed
        # The app learns of the renames after a restart: the IDs were kept.
        from shs_app.entity_identities import EntityIdentities
        engine.entity_identities = EntityIdentities(engine.entity_identities.store)
        await engine.entity_identities.load()
        self.assertEqual(engine.entity_identities.current(), identities)

        def home_assistant_has(*entities):
            engine.mirror.context = {**engine.mirror.context, 'entity_ids': list(entities),
                'entity_registry_ids': {entity: identity for identity, entity in names.items() if entity in entities},
                'entity_names': {names.get('registry-meter', ''): 'Office heater energy'}}

        new = names['registry-meter']
        home_assistant_has(*names.values())
        await engine.follow_entity_renames()
        options = engine.configuration.options()
        self.assertEqual(options['outdoor_temperature_entity'], 'sensor.synthetic_garden')
        self.assertEqual(options['rooms'], {'synthetic_room': {'humidity_entity_id': 'sensor.synthetic_bath_humidity'}})
        # The device keeps its key wherever the settings name it, and the settings say which entity its meter is now.
        self.assertEqual(options['device_modes'], {meter: 'monitoring'})
        self.assertEqual(options['excluded_device_readings'], [meter])
        self.assertEqual(options['entities_heating'], [meter])
        self.assertEqual(options['device_meters'], {meter: new})
        self.assertFalse([key for key in engine.operation_errors if 'meter' in key], 'A renamed meter needs no warning')
        self.assertEqual(asked, [['registry-humidity', 'registry-meter', 'registry-outdoor']])
        # The renamed entity is observed, and read under the device's key.
        self.assertIn(new, engine.native_configuration(options)['_observed_entities'])
        row = {'entity_id': new, 'state': '12.5', 'attributes': {'unit_of_measurement': 'kWh'},
               'last_updated': '2026-12-15T10:00:00+00:00', 'last_reported': '2026-12-15T10:00:00+00:00',
               'last_changed': '2026-12-15T10:00:00+00:00', 'kind': 'state_report', 'event_id': None}
        engine.mirror.rows[new] = row
        self.assertEqual(engine.mirror.read(meter).state, '12.5')
        self.assertIs(engine.mirror.report(meter), row)
        self.assertIn(meter, engine.mirror.view()['entity_ids'])
        self.assertEqual(engine.mirror.view()['entity_names'][meter], 'Office heater energy')
        self.assertNotIn(meter, engine.mirror.context['entity_ids'], 'Home Assistant\'s own context is left as it is')
        # Nothing is asked again while nothing changed.
        await engine.follow_entity_renames()
        await engine.follow_entity_renames()
        self.assertEqual(len(asked), 1)
        # A second rename, again while the app was stopped, moves the same device on.
        engine.entity_identities = EntityIdentities(engine.entity_identities.store)
        await engine.entity_identities.load()
        names['registry-meter'] = 'sensor.synthetic_study_heater_energy'
        home_assistant_has(*names.values())
        await engine.follow_entity_renames()
        self.assertEqual(engine.configuration.options()['device_meters'], {meter: 'sensor.synthetic_study_heater_energy'})
        self.assertEqual(engine.configuration.options()['device_modes'], {meter: 'monitoring'})
        # Renamed back to the name its key has: the setting is no longer needed.
        names['registry-meter'] = meter
        home_assistant_has(*names.values())
        await engine.follow_entity_renames()
        self.assertNotIn('device_meters', engine.configuration.options())
        # Deleted from Home Assistant: the device and its settings stay, with one warning that names no entity or key.
        del names['registry-meter']
        home_assistant_has(*names.values())
        await engine.follow_entity_renames()
        self.assertEqual(engine.configuration.options()['device_modes'], {meter: 'monitoring'})
        self.assertFalse([key for key in engine.operation_errors if 'meter' in key],
                         'Settings left by a device the Energy Dashboard no longer lists are not reported')
        # The dashboard still lists the device: it is named, also when the inventory is read after the lookup.
        engine.editor.device_names = {meter: 'Office heater'}
        await engine.follow_entity_renames()
        notice = engine.operation_errors['deleted_meter:'+meter]
        self.assertEqual(notice['severity'], 'warning')
        self.assertIn('Office heater', notice['title'])
        self.assertNotIn('sensor.', notice['title'] + notice['detail'] + notice['next_step'])
        # The warning clears once the meter is back.
        names['registry-meter'] = meter
        home_assistant_has(*names.values())
        await engine.follow_entity_renames()
        self.assertNotIn('deleted_meter:'+meter, engine.operation_errors)
        self.assertFalse(self.native_calls, 'Following a rename never commands a device')

    async def test_a_device_keeps_its_key_through_meter_renames_and_is_named_as_the_energy_dashboard_names_it(self):
        """Synthetic entities. User requirement, 15 December 2026 (docs/entity-renames.md)."""
        engine = self.engine()
        await engine.load()
        await engine.activate()
        old, new, pump = 'sensor.synthetic_heater_energy', 'sensor.synthetic_office_heater_energy', 'sensor.synthetic_pump_energy'
        world = {'states': {old: 'Synthetic heater Energy'}, 'registry': {old: 'registry-heater'},
                 'rows': [{'stat_consumption': old, 'name': 'Office heater'}]}
        request = self.service.source.request

        async def home_assistant(operation, body):
            if operation == 'catalog':
                return dict(context={**self.context, 'area_names': {'synthetic_room': 'Synthetic room'},
                        'entity_areas': {entity: 'synthetic_room' for entity in world['states']}},
                    states={entity: {'entity_id': entity, 'state': '1', 'last_updated': datetime.now(timezone.utc).isoformat(),
                        'attributes': {'friendly_name': name, 'unit_of_measurement': 'kWh', 'device_class': 'energy'}}
                        for entity, name in world['states'].items()},
                    preferences={'device_consumption': deepcopy(world['rows'])}, meter_areas={},
                    meter_registry_ids={entity: identity for entity, identity in world['registry'].items()
                                        if any(row['stat_consumption'] == entity for row in world['rows'])})
            if operation == 'entity_names':
                current = {identity: entity for entity, identity in world['registry'].items()}
                return {identity: current[identity] for identity in body['registry_ids'] if identity in current}
            return await request(operation, body)

        self.service.source.request = home_assistant
        options = {**engine.configuration.options(), 'device_modes': {old: 'monitoring'},
                   'device_control_mappings': {old: {'control_type': 'switch_schedule'}}}
        await engine.configuration.commit(engine.configuration.revision, options, 'synthetic-device-setup')

        async def devices():
            return {device['key']: device for device in await engine.editor.inventory()}

        # A device known before keeps the key it had, and is named as the dashboard names it.
        listed = await devices()
        self.assertEqual(list(listed), [old])
        self.assertEqual((listed[old]['statistic_id'], listed[old]['name']), (old, 'Office heater'))
        self.assertNotIn('device_meters', engine.configuration.options())
        self.assertEqual(engine.device_identities.current(), {old: 'registry-heater'})
        # Renamed in the dashboard: the new name is the device's name. Without one, the dashboard shows the meter's name.
        world['rows'][0]['name'] = 'Study heater'
        self.assertEqual((await devices())[old]['name'], 'Study heater')
        del world['rows'][0]['name']
        self.assertEqual((await devices())[old]['name'], 'Synthetic heater')
        world['rows'][0]['name'] = 'Study heater'
        # The meter is renamed while the app is stopped, and the dashboard still lists its old name.
        from shs_app.device_identities import DeviceIdentities
        engine.device_identities = DeviceIdentities(engine.device_identities.store)
        await engine.device_identities.load()
        world['states'], world['registry'] = {new: 'Synthetic office heater Energy'}, {new: 'registry-heater'}
        listed = await devices()
        self.assertEqual(list(listed), [old], 'The same device, not a new one')
        self.assertEqual((listed[old]['statistic_id'], listed[old]['name']), (old, 'Study heater'))
        self.assertEqual(listed[old]['meter_room']['area_id'], 'synthetic_room')
        after = engine.configuration.options()
        self.assertEqual(after['device_meters'], {old: new})
        self.assertEqual((after['device_modes'], after['device_control_mappings']),
                         (options['device_modes'], options['device_control_mappings']))
        self.assertIn(new, engine.native_configuration(after)['_observed_entities'])
        # The dashboard is edited to the new name, or lists both: still the one device under its key.
        for rows in ([{'stat_consumption': new, 'name': 'Study heater'}],
                     [{'stat_consumption': old, 'name': 'Study heater'}, {'stat_consumption': new}]):
            world['rows'] = rows
            listed = await devices()
            self.assertEqual(list(listed), [old])
            self.assertEqual((listed[old]['statistic_id'], listed[old]['name']), (old, 'Study heater'))
        self.assertEqual(engine.configuration.options()['device_meters'], {old: new})
        # The room is saved against the meter the dashboard lists.
        world['rows'] = [{'stat_consumption': new, 'name': 'Study heater'}]
        await devices()
        sent = []
        async def room(operation, body):
            if operation == 'device_room':
                sent.append(body)
                return {}
            return await home_assistant(operation, body)
        self.service.source.request = room
        from unittest.mock import AsyncMock
        with patch.object(engine.editor, 'view', AsyncMock(return_value={})), patch.object(engine.editor, 'publish_device_settings'):
            await engine.editor.action('device_room', {'device_key': old, 'meters': [new], 'area_id': 'synthetic_room'})
        self.assertEqual(sent, [{'device_key': new, 'meters': [new], 'area_id': 'synthetic_room'}])
        self.service.source.request = home_assistant
        # A device first seen now gets a key made from the meter's permanent ID, and is read from the start.
        world['states'][pump], world['registry'][pump] = 'Synthetic pump Energy', 'Registry-PUMP'
        world['rows'].append({'stat_consumption': pump, 'name': 'Pump'})
        listed = await devices()
        permanent = 'sensor.shs_meter_registry_pump'
        self.assertEqual(list(listed), [old, permanent])
        self.assertEqual((listed[permanent]['statistic_id'], listed[permanent]['name']), (permanent, 'Pump'))
        self.assertEqual(engine.configuration.options()['device_meters'], {old: new, permanent: pump})
        engine.mirror.rows[pump] = {'entity_id': pump, 'state': '3', 'attributes': {},
            'last_updated': '2026-12-15T10:00:00+00:00', 'last_reported': '2026-12-15T10:00:00+00:00',
            'last_changed': '2026-12-15T10:00:00+00:00', 'kind': 'state_report', 'event_id': None}
        self.assertEqual(engine.mirror.read(permanent).state, '3')
        # Another entity that later takes the first device's old name is another device.
        world['states'][old], world['registry'][old] = 'Synthetic other Energy', 'registry-other'
        world['rows'].append({'stat_consumption': old})
        listed = await devices()
        self.assertEqual(list(listed), [old, permanent, 'sensor.shs_meter_registry_other'])
        self.assertEqual(listed[old]['name'], 'Study heater')
        self.assertEqual(listed['sensor.shs_meter_registry_other']['name'], 'Synthetic other')
        world['rows'].pop()
        del world['states'][old], world['registry'][old]
        # The pump's meter is renamed and then deleted: the device stays listed under its key, never retired by a name.
        renamed = 'sensor.synthetic_circulation_pump_energy'
        world['states'][renamed], world['registry'][renamed] = world['states'].pop(pump), world['registry'].pop(pump)
        self.assertEqual(list(await devices()), [old, permanent])
        self.assertEqual(engine.configuration.options()['device_meters'][permanent], renamed)
        del world['states'][renamed], world['registry'][renamed]
        listed = await devices()
        self.assertEqual(list(listed), [old, permanent])
        self.assertEqual(listed[permanent]['name'], 'Pump')
        self.assertFalse(self.native_calls, 'Following a meter never commands a device')

    async def test_a_rename_lookup_the_gateway_does_not_offer_does_not_stop_the_projection(self):
        engine = self.engine()
        await engine.load()
        await engine.activate()
        options = {**engine.configuration.options(), 'outdoor_temperature_entity': 'sensor.synthetic_outdoor'}
        await engine.configuration.commit(engine.configuration.revision, options, 'synthetic-old-gateway')
        engine.mirror.context = {**engine.mirror.context, 'entity_ids': ['sensor.synthetic_outdoor'],
                                 'entity_registry_ids': {'sensor.synthetic_outdoor': 'registry-outdoor'}}
        await engine.follow_entity_renames()
        engine.mirror.context = {**engine.mirror.context, 'entity_ids': [], 'entity_registry_ids': {}}
        await engine.follow_entity_renames()  # The fixture gateway refuses the unknown request.
        self.assertEqual(engine.configuration.options()['outdoor_temperature_entity'], 'sensor.synthetic_outdoor')

    async def test_a_rooms_humidity_sensor_is_optional_and_kept_beside_its_thermometer(self):
        from aiohttp.test_utils import TestClient, TestServer
        from shs_app.server import create_app
        from unittest.mock import AsyncMock

        engine = self.engine()
        await engine.load()
        await engine.activate()
        engine.gateway.connected['contract'] = {'companion_version': 'companion'}
        dashboard = self.dashboard(engine)
        room, air, other_air = 'synthetic_room', 'sensor.synthetic_air', 'sensor.synthetic_other_air'
        damp, elsewhere = 'sensor.synthetic_humidity', 'sensor.synthetic_hall_humidity'
        self.context['area_names'][room] = 'Synthetic room'
        self.context['area_names']['synthetic_hall'] = 'Synthetic hall'
        for entity, area in ((air, room), (other_air, room), (damp, room), (elsewhere, 'synthetic_hall')):
            self.context['entity_areas'][entity] = area
            self.context['entity_names'][entity] = entity
            self.context['entity_ids'].append(entity)
        request = self.service.source.request
        temperature = {'unit_of_measurement': '°C', 'device_class': 'temperature', 'state_class': 'measurement'}
        humidity = {'unit_of_measurement': '%', 'device_class': 'humidity', 'state_class': 'measurement'}

        async def catalog(operation, body):
            if operation == 'catalog':
                return dict(context=self.context, states={entity: {
                    'entity_id': entity, 'state': '50', 'last_updated': datetime.now(timezone.utc).isoformat(),
                    'attributes': attributes,
                } for entity, attributes in ((air, temperature), (other_air, temperature), (damp, humidity), (elsewhere, humidity))},
                    preferences={}, meter_areas={})
            return await request(operation, body)

        self.service.source.request = catalog
        before = {**engine.configuration.options(), 'rooms': {room: {'temperature_entity_id': air}}}
        await engine.configuration.commit(engine.configuration.revision, before, 'synthetic-humidity-setup')
        await engine.editor.view()
        revision = engine.configuration.revision
        body = {'expected_revision': revision, 'request_id': 'synthetic-humidity-save',
                'room_key': room, 'humidity_entity_id': damp}
        with patch.object(engine, 'cloud_job', AsyncMock()):
            async with TestClient(TestServer(create_app(dashboard, self.root, trusted_peer='127.0.0.1'))) as client:
                # A thermometer, or a humidity sensor in another room, is not the room's humidity.
                for wrong in (other_air, elsewhere):
                    response = await client.post('/api/configuration/save_room_humidity',
                                                 json={**body, 'request_id': 'wrong-' + wrong, 'humidity_entity_id': wrong})
                    refused = await response.json()
                    self.assertEqual(response.status, 409, refused)
                    self.assertIn('humidity sensor in this room', refused['field_errors']['humidity_entity_id'][0])
                self.assertEqual(engine.configuration.revision, revision)
                response = await client.post('/api/configuration/save_room_humidity', json=body)
                self.assertEqual(response.status, 200, await response.json())
                self.assertEqual(engine.configuration.options()['rooms'][room],
                                 {'temperature_entity_id': air, 'humidity_entity_id': damp})
                # Changing the thermometer keeps the humidity sensor, and the reverse.
                response = await client.post('/api/configuration/save_room_probe', json={
                    'expected_revision': revision + 1, 'request_id': 'synthetic-probe-change',
                    'room_key': room, 'temperature_entity_id': other_air})
                self.assertEqual(response.status, 200, await response.json())
                self.assertEqual(engine.configuration.options()['rooms'][room],
                                 {'temperature_entity_id': other_air, 'humidity_entity_id': damp})
                response = await client.post('/api/configuration/save_room_probe', json={
                    'expected_revision': revision + 2, 'request_id': 'synthetic-probe-clear',
                    'room_key': room, 'temperature_entity_id': ''})
                self.assertEqual(response.status, 200, await response.json())
                self.assertEqual(engine.configuration.options()['rooms'][room], {'humidity_entity_id': damp})
                # Clearing the humidity sensor leaves nothing behind for the room.
                response = await client.post('/api/configuration/save_room_humidity', json={
                    **body, 'expected_revision': revision + 3, 'request_id': 'synthetic-humidity-clear', 'humidity_entity_id': ''})
                self.assertEqual(response.status, 200, await response.json())
                self.assertNotIn(room, engine.configuration.options().get('rooms', {}))
        self.assertFalse(self.native_calls, 'Choosing an observation never commands a heater')

    async def test_a_rooms_further_thermometers_are_added_and_removed_beside_the_settings(self):
        from aiohttp.test_utils import TestClient, TestServer
        from shs_app.server import create_app
        from unittest.mock import AsyncMock

        engine = self.engine()
        await engine.load()
        await engine.activate()
        engine.gateway.connected['contract'] = {'companion_version': 'companion'}
        dashboard = self.dashboard(engine)
        room, air, alarm, elsewhere = 'synthetic_room', 'sensor.synthetic_air', 'sensor.synthetic_alarm_air', 'sensor.synthetic_other_air'
        chip, plug = 'sensor.synthetic_air_chip', 'sensor.synthetic_plug_chip'
        self.context['area_names'][room] = 'Synthetic room'
        # What the gateway says of each temperature sensor: its device, and whether it is a device's internal temperature.
        self.context['entity_device_ids'] = {air: 'device-air', chip: 'device-air', alarm: 'device-alarm', plug: 'device-plug'}
        self.context['diagnostic_entities'] = [plug]
        for entity, area in ((air, room), (alarm, room), (chip, room), (plug, room), (elsewhere, 'another_room')):
            self.context['entity_areas'][entity] = area
            self.context['entity_names'][entity] = entity
            self.context['entity_ids'].append(entity)
        request = self.service.source.request

        async def catalog(operation, body):
            if operation == 'catalog':
                return dict(context=self.context, states={entity: {
                    'entity_id': entity, 'state': '21', 'last_updated': datetime.now(timezone.utc).isoformat(),
                    'attributes': {'unit_of_measurement': '°C', 'device_class': 'temperature', 'state_class': 'measurement'},
                } for entity in (air, alarm, chip, plug, elsewhere)}, preferences={}, meter_areas={})
            return await request(operation, body)

        self.service.source.request = catalog
        await engine.configuration.commit(engine.configuration.revision,
            {**engine.configuration.options(), 'rooms': {room: {'temperature_entity_id': air}}}, 'synthetic-room-setup')
        before, revision = deepcopy(engine.configuration.options()), engine.configuration.revision
        with patch.object(engine, 'cloud_job', AsyncMock()):
            async with TestClient(TestServer(create_app(dashboard, self.root, trusted_peer='127.0.0.1'))) as client:
                async def post(operation, **body):
                    response = await client.post(f'/api/configuration/{operation}', json={'room_key': room, **body})
                    return response.status, await response.json()
                # Only another thermometer Home Assistant has in this room can be added: not another reading
                # from the probe's own device, and not a device's own internal temperature.
                for refused, reason in ((elsewhere, 'in this room'), (air, 'already the room'), ('sensor.synthetic_unknown', 'in this room'),
                                        (chip, 'same device as the room'), (plug, 'own internal temperature')):
                    status, reply = await post('add_room_group_thermometer', entity_id=refused)
                    self.assertEqual(status, 409, reply)
                    self.assertIn(reason, reply['field_errors']['room_group_thermometer'][0])
                listed = {entity['entity_id']: entity for entity in (await engine.editor.view())['entities']}
                self.assertEqual((listed[chip]['device_id'], listed[plug]['diagnostic']), ('device-air', True))
                self.assertNotIn('diagnostic', listed[alarm])
                status, reply = await post('add_room_group_thermometer', entity_id=alarm)
                self.assertEqual(status, 200, reply)
                shown = reply['room_thermometers'][room]['more']
                self.assertEqual([member['entity_id'] for member in shown], [alarm])
                self.assertEqual(engine.room_thermometers.further()[room][0]['until'], None)
                # Each household is handed the room's further thermometers.
                self.assertEqual(engine.household.ports.room_thermometer_groups()[room][0]['entity_id'], alarm)
                since = '2026-01-05T10:00:00+00:00'
                status, reply = await post('redate_room_group_thermometer', index=0, since=since)
                self.assertEqual(status, 200, reply)
                self.assertEqual(reply['room_thermometers'][room]['more'][0]['from'], since)
                status, reply = await post('remove_room_group_thermometer', index=0)
                self.assertEqual(status, 200, reply)
                self.assertNotIn('more', reply['room_thermometers'][room])
                status, reply = await post('remove_room_group_thermometer', index=0)
                self.assertEqual(status, 409, reply)
        self.assertEqual(engine.configuration.options(), before, 'no setting changes')
        self.assertEqual(engine.configuration.revision, revision)
        self.assertFalse(self.native_calls, 'Changing an observation never commands a heater')

    async def test_category_save_updates_inventory_and_fields_for_a_renamed_meter(self):
        from aiohttp.test_utils import TestClient, TestServer
        from shs_app.server import create_app
        from unittest.mock import AsyncMock

        engine = self.engine()
        await engine.load()
        await engine.activate()
        engine.gateway.connected['contract'] = {'companion_version': 'companion'}
        dashboard = self.dashboard(engine)
        key = 'sensor.boiler_energy'
        meter = {'stat_consumption': key, 'name': 'Boiler'}
        source = self.service.source
        request = source.request

        async def catalog(operation, body):
            if operation == 'catalog':
                return dict(context=self.context, states={}, meter_areas={},
                            preferences={'device_consumption': [meter]})
            return await request(operation, body)

        source.request = catalog
        mapping = {'control_type': 'switch_schedule', 'actuator_entity_ids': ['switch.boiler']}
        options = {**engine.configuration.options(),
                   'device_control_mappings': {key: mapping},
                   '_device_inclusion_initialised': [key],
                   'excluded_device_readings': [key]}
        await engine.configuration.commit(engine.configuration.revision, options, 'fixture-device')

        def device(data):
            return next(row for row in data['devices'] if row['key'] == key)

        with patch.object(engine, 'cloud_job', AsyncMock()) as sync:
            async with TestClient(TestServer(create_app(dashboard, self.root, trusted_peer='127.0.0.1'))) as client:
                response = await client.post('/api/configuration/get', json={})
                before = await response.json()
                self.assertEqual(response.status, 200, before)
                self.assertEqual(device(before)['category'], 'hot_water')
                self.assertNotIn('temperature_entity_id', {field['key'] for field in device(before)['fields']})
                edit = {'device_key': key, 'expected_revision': before['revision'], 'request_id': 'category-edit'}
                response = await client.post('/api/configuration/save_device', json={**edit, 'settings': {'category': 'battery'}})
                self.assertEqual(response.status, 409, await response.json())
                self.assertEqual(engine.configuration.options(), options)
                response = await client.post('/api/configuration/save_device', json={**edit, 'settings': {'category': 'heating'}})
                saved = await response.json()
                self.assertEqual(response.status, 200, saved)
                self.assertEqual(device(saved)['category'], 'heating')
                self.assertIn('temperature_entity_id', {field['key'] for field in device(saved)['fields']})
                self.assertFalse(device(saved)['included'])
                self.assertEqual(engine.configuration.options(), {**options, 'device_category_overrides': {key: 'heating'}})
                self.assertNotIn('device_category_overrides', self.configuration.options())
                meter['name'] = 'Pool power'
                response = await client.post('/api/configuration/get', json={})
                self.assertEqual(device(await response.json())['category'], 'heating')
        sync.assert_awaited_once()
        self.assertFalse(self.native_calls)

    async def test_device_setup_import_and_edits_preserve_choices_and_fence_changed_control(self):
        from unittest.mock import AsyncMock

        engine = self.engine()
        await engine.load()
        await engine.activate()
        active, retired = 'sensor.heater_energy', 'sensor.spare_energy'
        source = self.service.source
        request = source.request

        async def catalog(operation, body):
            if operation == 'catalog':
                entities = {
                    'switch.heater': ('off', {}),
                    'climate.heater': ('heat', {}),
                    'sensor.room': ('20', {'unit_of_measurement': '°C'}),
                    'sensor.house': ('1000', {'unit_of_measurement': 'W', 'state_class': 'measurement'}),
                }
                states = {key: dict(entity_id=key, state=value, attributes=attributes,
                                    last_updated=datetime.now(timezone.utc).isoformat())
                          for key, (value, attributes) in entities.items()}
                context = {**self.context,
                    'entity_names': {key: key for key in entities},
                    'entity_areas': {'climate.heater': 'room', 'sensor.room': 'room'},
                    'area_names': {'room': 'Room'},
                }
                return dict(context=context, states=states, meter_areas={},
                            preferences={'device_consumption': [
                                {'stat_consumption': active, 'name': 'Heater'},
                                {'stat_consumption': retired, 'name': 'Spare heater'},
                            ]})
            return await request(operation, body)

        source.request = catalog
        household = engine.household
        home = {'battery': {'included': False}}
        selected = dict(key=active, statistic_id=active, name='Heater', category='heating',
                        control_type='switch_schedule', load_type='fixed_full_load',
                        planning_role='controllable', planning_choice_at=None)
        await household._store.async_save({'optimisation_device_configuration': {active: selected},
                                         'home_planning_configuration': home})
        mapping = {'control_type': 'switch_schedule', 'actuator_entity_ids': ['switch.heater']}
        initial = {**engine.configuration.options(),
                   'device_control_mappings': {active: mapping},
                   'house_consumption_power_entity': 'sensor.house',
                   'device_modes': {active: 'controlling'},
                   'planning_admissions': {active: [[active, None, 'switch_schedule']]},
                   '_device_inclusion_initialised': [active, retired], 'excluded_device_readings': [retired]}
        await engine.configuration.commit(engine.configuration.revision, initial, 'fixture-setup')
        imported = [
            {'key': active, 'control_type': 'switch_schedule', 'load_type': 'fixed_full_load', 'revision': 1},
            {'key': retired, 'control_type': 'setpoint', 'load_type': 'inverter', 'revision': 3},
        ]
        with (patch.object(household.client, 'read_device_setups', AsyncMock(return_value=imported)) as download,
              patch.object(engine.editor, 'publish_device_settings')):
            await engine.editor.import_device_setups()
            await engine.editor.import_device_setups()
            download.assert_awaited_once()
            self.assertEqual(engine.configuration.options()['device_modes'], {active: 'controlling'})
            choices = await household.async_cached_planning_configuration()
            self.assertEqual(next(d for d in choices['devices'] if d['key'] == retired)['control_type'], 'setpoint')

            async def edit(settings, request_id, **rest):
                return await engine.editor.action('save_device', {
                    'device_key': active, 'settings': settings, 'request_id': request_id,
                    'expected_revision': engine.configuration.revision, **rest,
                })

            await edit({'load_type': 'inverter'}, 'change-load')
            self.assertEqual(engine.configuration.options()['device_modes'], {active: 'controlling'})
            working = engine.configuration.options()
            revision = engine.configuration.revision
            with self.assertRaises(ValueError) as rejected:
                await edit({'control_type': 'setpoint'}, 'change-method', mapping={'control_type': 'setpoint'})
            self.assertIn('actuator_entity_ids', rejected.exception.field_errors)
            self.assertIn('temperature_entity_id', rejected.exception.field_errors)
            self.assertEqual(engine.configuration.options(), working)
            self.assertEqual(engine.configuration.revision, revision)
            submitted = {'control_type': 'setpoint', 'actuator_entity_ids': ['climate.heater'],
                         'temperature_entity_id': 'sensor.room', 'power': 1000}
            intent = {'device_key': active, 'settings': {'control_type': 'setpoint'}, 'request_id': 'change-method',
                      'expected_revision': revision, 'mapping': submitted}
            saved = await engine.editor.action('save_device', intent)
            self.assertEqual(engine.configuration.revision, revision + 1)
            await engine.editor.action('save_device', intent)
            self.assertEqual(engine.configuration.revision, revision + 1)
            self.assertEqual(engine.configuration.options()['rooms']['room']['temperature_entity_id'], 'sensor.room')
            view = next(d for d in saved['devices'] if d['key'] == active)
            self.assertEqual((view['control_type'], view['load_type']), ('setpoint', 'inverter'))
            self.assertEqual(view['mode'], 'control_verification')
            self.assertIn('temperature_entity_id', {field['key'] for field in view['fields']})
            stored_mapping = engine.configuration.options()['device_control_mappings'][active]
            self.assertEqual(stored_mapping['control_type'], 'setpoint')
            self.assertEqual(stored_mapping['actuator_entity_ids'], ['climate.heater'])
            self.assertEqual(stored_mapping['power'], 1000)
            self.assertEqual(self.configuration.options()['device_modes'], {active: 'control_verification'})

            stored = await household._store.async_read()
            inventory = await household._prepared_device_inventory(stored)
            self.assertEqual([row['key'] for row in inventory], [active])
            self.assertEqual(inventory[0]['app_setup']['control_type'], 'setpoint')
            await household._record_device_exchange(stored, inventory, {
                'device_configuration': [selected], 'home_configuration': home,
            })
            self.assertEqual(engine.configuration.options()['planning_admissions'][active][0][2], 'setpoint')
            self.assertEqual(engine.configuration.options()['device_modes'], {active: 'control_verification'})
        self.assertFalse(self.native_calls)

    async def test_background_failure_is_visible_during_startup_and_a_replacement_clears_it(self):
        engine=self.engine();dashboard=self.dashboard(engine)
        async def broken():raise ValueError('Receipt ingestion stopped')
        task=engine.spawn(broken(),'receipt-fixture')
        with self.assertRaises(ValueError):await task
        await asyncio.sleep(0)
        self.assertIsNone(dashboard.snapshot)
        self.assertIn('Receipt ingestion stopped',dashboard.payload()['attention'][0]['detail'])
        async def restored():return None
        await engine.spawn(restored(),'receipt-fixture');await asyncio.sleep(0)
        self.assertEqual(dashboard.payload()['attention'],[])

    async def test_device_intent_retries_an_installed_revision_after_lost_acknowledgement(self):
        engine = self.engine()
        await engine.load()
        await engine.activate()
        configuration = engine.configuration
        basis = configuration.revision
        install = configuration.install
        preparations = []

        async def prepare(options):
            preparations.append(basis)
            return {**options, 'device_category_overrides': {'sensor.fixture': 'heating'}}

        async def lose_reply(body):
            await install(body)
            raise TimeoutError('Synthetic lost acknowledgement')

        intent = {'device_key': 'sensor.fixture', 'settings': {'category': 'heating'}}
        with patch.object(configuration, 'install', lose_reply):
            with self.assertRaises(TimeoutError):
                await configuration.commit(basis, prepare, 'device-fixture', intent=intent)
        self.assertEqual(configuration.status()['state'], 'pending')
        self.assertNotIn('device_category_overrides', configuration.options())
        await configuration.commit(basis, prepare, 'device-fixture', intent=intent)
        self.assertEqual(configuration.revision, basis + 1)
        await configuration.commit(configuration.revision, configuration.options(), 'later-fixture')
        await configuration.commit(basis, prepare, 'device-fixture', intent=intent)
        self.assertEqual(configuration.revision, basis + 2)
        self.assertEqual(preparations, [basis])
        with self.assertRaises(GatewayConflict):
            await configuration.commit(basis, prepare, 'device-fixture', intent={**intent, 'settings': {}})
        self.assertFalse(self.native_calls)

    async def test_a_superseded_task_failure_cannot_overwrite_its_successful_replacement(self):
        engine=self.engine();dashboard=self.dashboard(engine)
        entered,release=asyncio.Event(),asyncio.Event()
        async def old():
            entered.set();await release.wait();raise ValueError('Superseded task failed')
        previous=engine.spawn(old(),'replaceable')
        await entered.wait()
        async def current():return None
        await engine.spawn(current(),'replaceable');await asyncio.sleep(0)
        release.set()
        with self.assertRaises(ValueError):await previous
        await asyncio.sleep(0)
        self.assertEqual(dashboard.payload()['attention'],[])

    async def test_periodic_failure_is_retained_while_retry_is_running_and_then_clears(self):
        engine=self.engine();dashboard=self.dashboard(engine)
        retry,release,recovered=asyncio.Event(),asyncio.Event(),asyncio.Event()
        calls=0
        async def operation():
            nonlocal calls
            calls+=1
            if calls==1:raise ValueError('Source bindings could not be installed')
            if calls==2:
                retry.set();await release.wait();return
            recovered.set();await asyncio.Future()
        task=asyncio.create_task(engine.periodic(operation,0))
        try:
            await asyncio.wait_for(retry.wait(),1)
            self.assertIn('Source bindings could not be installed',dashboard.payload()['attention'][0]['detail'])
            release.set();await asyncio.wait_for(recovered.wait(),1)
            self.assertEqual(dashboard.payload()['attention'],[])
        finally:
            task.cancel();await asyncio.gather(task,return_exceptions=True)

    async def test_periodic_unexpected_source_error_retries_without_ending_its_lane(self):
        engine=self.engine();dashboard=self.dashboard(engine)
        retried=asyncio.Event()
        calls=0
        async def operation():
            nonlocal calls
            calls+=1
            if calls==1:raise KeyError('Synthetic optional source')
            retried.set();await asyncio.Future()
        task=asyncio.create_task(engine.periodic(operation,0))
        try:
            await asyncio.wait_for(retried.wait(),1)
            self.assertFalse(task.done())
            self.assertIn('Synthetic optional source',dashboard.payload()['attention'][0]['detail'])
        finally:
            task.cancel();await asyncio.gather(task,return_exceptions=True)

    async def test_projection_retries_current_inputs_and_keeps_sibling_work_alive(self):
        from unittest.mock import AsyncMock
        engine=self.engine();dashboard=self.dashboard(engine)
        retry,release,recovered=asyncio.Event(),asyncio.Event(),asyncio.Event()
        calls=0
        async def project():
            nonlocal calls
            calls+=1
            if calls==1:
                engine.operation_error('projection_build',TypeError('Synthetic device display'))
                raise TypeError('Synthetic device display')
            retry.set();await release.wait()
            engine.operation_error('projection_build',None)
            recovered.set();await asyncio.Future()
        engine.project=project
        engine.wake_projection.set()
        with patch('shs_app.engine.RetryBackoff',return_value=SimpleNamespace(next=lambda:0,reset=lambda:None)):
            task=asyncio.create_task(engine.projections())
            sibling=asyncio.create_task(asyncio.Event().wait())
            try:
                await asyncio.wait_for(retry.wait(),1)
                self.assertFalse(task.done());self.assertFalse(sibling.done())
                self.assertIn('Synthetic device display',dashboard.payload()['attention'][0]['detail'])
                release.set();await asyncio.wait_for(recovered.wait(),1)
                self.assertEqual(dashboard.payload()['attention'],[])
            finally:
                task.cancel();sibling.cancel()
                await asyncio.gather(task,sibling,return_exceptions=True)

    async def test_critical_session_or_storage_error_still_ends_auxiliary_lane(self):
        import sqlite3
        engine=self.engine()
        for error in (GatewayConflict('Synthetic lost session'),sqlite3.DatabaseError('Synthetic control DB')):
            async def operation():raise error
            with self.assertRaises(type(error)):
                await engine.periodic(operation,0)

    async def test_source_admission_finishes_before_a_new_configuration_is_installed(self):
        engine=self.engine()
        await engine.load();await engine.activate()
        engine._source_admission=None
        entered,finish=asyncio.Event(),asyncio.Event()
        request=self.service.source.request
        async def delayed(operation,body):
            if operation=='admission':
                entered.set();await finish.wait()
            return await request(operation,body)
        self.service.source.request=delayed
        admission=asyncio.create_task(engine.admit_sources())
        await asyncio.wait_for(entered.wait(),1)
        revision=engine.configuration.revision
        edit=asyncio.create_task(engine.configuration.commit(revision,
            dict(engine.configuration.options(),pool_volume_m3=25),'edit-during-source-admission'))
        try:
            done,_=await asyncio.wait({edit},timeout=.05)
            self.assertFalse(done,'HA configuration changed while old source bindings were being admitted')
        finally:
            finish.set()
            results=await asyncio.gather(admission,edit,return_exceptions=True)
        for result in results:
            if isinstance(result,BaseException):raise result
        self.assertEqual(engine.configuration.revision,revision+1)
        await engine.admit_sources()
        self.assertEqual(engine._source_admission['revision'],revision+1)
        self.assertEqual(engine.configuration.options()['pool_volume_m3'],25)
        self.assertFalse(self.native_calls)

    async def test_room_sensor_save_retries_stale_execution_without_room_warnings(self):
        from shs_app.gateway_client import GatewayClient
        from shs_core.native_configuration import native_options

        engine = self.engine()
        socket = LoopbackSocket(self.service)

        async def connect(*args, **kwargs):
            return socket

        engine.http = SimpleNamespace(ws_connect=connect)
        with patch('shs_app.engine.GatewayClient', GatewayClient):
            await engine.load()
        engine.controller.verification = None
        await engine.activate()
        self.assertTrue(engine.controller.initialized, engine.controller.status)
        dashboard = self.dashboard(engine)
        revision = engine.configuration.revision
        applied, finish = asyncio.Event(), asyncio.Event()
        save = engine.configuration.record.async_save

        async def delayed_save(value):
            if value['applied_revision'] > revision:
                applied.set()
                await finish.wait()
            await save(value)

        engine.configuration.record.async_save = delayed_save
        mark, guest = 'sensor.marks_heater_energy', 'sensor.guest_heater_energy'
        engine.controller.report('device:' + mark, 'commanded')
        engine.controller.report('device:' + guest, 'commanded')
        previous = deepcopy(engine.controller.status)
        options = engine.configuration.options()
        options['device_control_mappings'] = {mark: {'temperature_entity_id': 'sensor.marks_new_temperature'}}
        edit = asyncio.create_task(engine.configuration.commit(revision, options, 'room-temperature'))
        try:
            await asyncio.wait_for(applied.wait(), 2)
            engine.scheduler.request('test')
            await asyncio.wait_for(engine.scheduler.task, 2)
            self.assertEqual(engine.controller.status, previous)
            self.assertTrue(engine.scheduler.pending)
            self.assertIsNone(self.service.policy)
            self.assertFalse([item for item in dashboard.payload()['attention']
                              if item['stage'] in ('execution', 'configuration_sync')])
            self.assertFalse(self.native_calls)
        finally:
            finish.set()
            await edit
        await asyncio.wait_for(engine.scheduler.task, 2)
        self.assertEqual(self.service.policy['options'], digest(native_options(engine.household.resolved_options())))
        self.assertEqual(engine.controller.status['device:' + guest], previous['device:' + guest])
        self.assertFalse(engine.scheduler.pending)
        self.assertNotIn((None, 'tick_retry'), engine.scheduler.deadlines)

    async def test_sensor_projection_shares_calculations_only_within_one_pass(self):
        from contextlib import ExitStack
        from unittest.mock import PropertyMock
        from shs_app.entities import EntityContext, project_entities
        engine = self.engine()
        await engine.load()
        household = engine.household
        household.latest_calculation = {'total_amount_sek':12}
        household.tariff_components = {
            key:{'label':key,'category':'fixed'} for key in ('one','two')}
        derived = {
            'grid_prices':{'import_price_sek_per_kwh':1,'export_price_sek_per_kwh':0.2},
            'total_price_forecast':[{'start':'2026-10-04T10:00:00Z',
                                    'import_price_sek_per_kwh':2,'export_price_sek_per_kwh':0.5}],
            'latest_display_components':[],
        }
        with ExitStack() as stack:
            calculations = {name:stack.enter_context(patch.object(type(household),name,
                new_callable=PropertyMock,return_value=value)) for name,value in derived.items()}
            with patch.object(EntityContext,'_shared_display_values',frozenset()):
                expected = project_entities(engine,[])
            self.assertEqual(calculations['total_price_forecast'].call_count,2)
            self.assertGreater(calculations['grid_prices'].call_count,1)
            self.assertGreater(calculations['latest_display_components'].call_count,1)
            for calculation in calculations.values():calculation.reset_mock()
            self.assertEqual(project_entities(engine,[]),expected)
            for calculation in calculations.values():calculation.assert_called_once_with()
            # No values, including empty results, survive into the next pass.
            calculations['grid_prices'].return_value = None
            calculations['total_price_forecast'].return_value = []
            refreshed = project_entities(engine,[])
            self.assertIsNone(refreshed['values']['entry_grid_import_price']['value'])
            self.assertEqual(refreshed['values']['entry_total_import_price']['attributes']['forecast'],[])
            for calculation in calculations.values():self.assertEqual(calculation.call_count,2)

    async def test_heating_projection_exposes_interval_requests_without_numeric_targets(self):
        from unittest.mock import AsyncMock
        engine = self.engine()
        await engine.load()
        await engine.activate()
        devices = [dict(key=key, name=key, planned=True, category='heating', mode='controlling',
                       permission={'controller_id': 'device:' + key, 'reason': None}) for key in ('thermostat', 'relay')]
        engine.editor.devices = AsyncMock(return_value=devices)
        for heating in (False, True):
            slot = {'device_commands': {
                'thermostat': {'type': 'heating_schedule', 'heating': heating},
                'relay': {'type': 'switch_schedule', 'on_seconds': 900 if heating else 0}}}
            with patch.object(engine.household, 'binding_plan_for', return_value=({}, slot)):
                await engine.project()
            rows = self.published[-1]['execution_devices']
            self.assertEqual([row['scheduled_heating'] for row in rows], [heating, heating])
            for row in rows:
                self.assertNotIn('planned_target_c', row)
                self.assertNotIn('planned_room_target_c', row)

    async def test_heating_projection_carries_the_compiled_goal_separately_from_floor_and_native_settings(self):
        from unittest.mock import AsyncMock
        engine = self.engine()
        await engine.load()
        await engine.activate()
        keys = ('thermostat', 'relay')
        engine.editor.devices = AsyncMock(return_value=[dict(key=key,name=key,planned=True,category='heating',
            mode='controlling',permission={'controller_id':'device:'+key,'reason':None}) for key in keys])
        options = engine.household.resolved_options()
        options['device_control_mappings'] = {key:{'room_area_id':'room-a',
            'control_type':'setpoint' if key=='thermostat' else 'switch_schedule'} for key in keys}
        selected = {'room_members':{'room-a':list(keys)}}
        slot = {'room_targets':{'room-a':{'mode':'low-temp','target_c':18}},
            'room_control_targets':{'room-a':21.4}, 'device_commands':{
                'thermostat':{'type':'heating_schedule','heating':True},
                'relay':{'type':'switch_schedule','on_seconds':0}}}
        with patch.object(engine.household,'resolved_options',return_value=options), \
             patch.object(engine.household,'binding_plan_for',return_value=(selected,slot)):
            await engine.project()
        rows = self.published[-1]['execution_devices']
        self.assertEqual([row['planned_room_target_c'] for row in rows],[21.4,21.4])
        self.assertEqual([row['scheduled_floor_c'] for row in rows],[18,18])
        self.assertEqual([row['scheduled_heating'] for row in rows],[True,False])

    async def test_the_next_planned_car_charge_reaches_home_assistant(self):
        engine = self.engine()
        await engine.load()
        await engine.activate()
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        start = now - timedelta(minutes=now.minute % 15)
        slots = [dict(start=(start + timedelta(minutes=15 * index)).isoformat(), ev_target_current_a=10 if index in (4, 5) else 0)
                 for index in range(8)]
        plan = {'plans':{'priority':{'slots':slots}}}
        with patch.object(engine.household, 'binding_plan_for', return_value=(plan, slots[0])):
            await engine.project()
        self.assertEqual(self.service.projection['car_charge'], dict(start=slots[4]['start'], end=slots[6]['start']))
        with patch.object(engine.household, 'binding_plan_for', return_value=(plan, None)):
            await engine.project()
        self.assertIsNone(self.service.projection['car_charge'], 'A plan that may not be followed announces nothing')
        with patch.object(engine.household, 'binding_plan_for', return_value=(plan, slots[0])), \
             patch('shs_app.engine.next_charge', side_effect=KeyError('start')), self.assertLogs('shs_app.engine', 'ERROR'):
            await engine.project()
        self.assertIsNone(self.service.projection['car_charge'], 'The projection itself is never lost')

    async def test_a_planning_failure_reaches_home_assistant(self):
        engine = self.engine()
        await engine.load()
        await engine.activate()
        h = engine.household
        await engine.project()
        self.assertIsNone(self.service.projection['planning']['failure'])
        h._pipeline_error('planning', 'no_candidate')
        await engine.project()
        self.assertEqual(self.service.projection['planning']['failure'], 'no_candidate')
        h._pipeline_error('planning', None)
        await engine.project()
        self.assertIsNone(self.service.projection['planning']['failure'])
        options = h.resolved_options()
        with patch.object(h, 'resolved_options', return_value={**options, 'planning_mode':'off'}):
            await engine.project()
        self.assertIsNone(self.service.projection['planning'], 'Planning that is turned off has not failed')
        with patch('shs_app.engine.planning_status', side_effect=KeyError('key')), self.assertLogs('shs_app.engine', 'ERROR'):
            await engine.project()
        self.assertIsNone(self.service.projection['planning'], 'The projection itself is never lost')

    async def test_pool_projects_separate_heater_and_pump_meter_readings(self):
        from unittest.mock import AsyncMock
        from shs_app.entities import project_entities
        engine = self.engine()
        await engine.load()
        await engine.activate()
        devices = []
        for member, value, unit in (('heater', '2.9', 'kW'), ('pump', '413', 'W')):
            power_id = f'sensor.pool_{member}_power'
            energy_id = f'sensor.pool_{member}_energy'
            engine.mirror.rows[power_id] = dict(state=value, last_reported='2026-10-04T10:00:00Z',
                attributes={'unit_of_measurement': unit, 'state_class': 'measurement'})
            devices.append(dict(key=energy_id, statistic_id=energy_id, name=f'Pool {member}', planned=True,
                permission={'controller_id': 'pool', 'reason': None}, mapping={'power': power_id}))
        native = project_entities(engine, devices)
        pool = [row for row in native['sensors'] if row.get('equipment_owner') == 'pool']
        self.assertEqual([row['name'] for row in pool], ['Pool heater power', 'Pool pump power'])
        self.assertEqual([native['values'][row['unique_id']]['value'] for row in pool], [2900, 413])
        engine.editor.devices = AsyncMock(return_value=devices)
        await engine.project()
        self.assertEqual([row['key'] for row in self.published[-1]['execution_devices']],
                         ['sensor.pool_heater_energy', 'sensor.pool_pump_energy'])
        self.assertEqual(engine.pool_power_entities, {'sensor.pool_heater_power', 'sensor.pool_pump_power'})
        engine.mirror.rows['sensor.pool_pump_power']['state'] = 'unavailable'
        native = project_entities(engine, devices)
        self.assertFalse(native['values'][pool[1]['unique_id']]['available'])

    async def test_restart_acknowledges_delivery_even_without_new_receipts(self):
        from unittest.mock import AsyncMock
        engine=self.engine()
        engine.inbox=SimpleNamespace(through=lambda:42)
        engine.gateway=SimpleNamespace(receive=AsyncMock())
        await engine.receive_through(42, establish_delivery=True)
        engine.gateway.receive.assert_awaited_once()
        engine.inbox=None;engine.gateway=None

    async def test_dormant_load_activates_once_and_restart_resumes_app_stores(self):
        engine = self.engine()
        await engine.load()
        self.assertFalse(self.service.active)
        self.assertFalse(engine.started)
        self.assertFalse(self.native_calls)
        self.assertIsNone(engine.battery.host)
        await engine.activate()
        self.assertTrue(self.service.active)
        self.assertTrue(engine.started)
        await engine.project()
        self.assertEqual(self.published[-1]['schema'],1)
        first = engine.activation['activation_id']
        consumed = engine.battery._processing['receipt']
        self.assertEqual(engine.inbox.progress()['floor'],consumed)
        self.assertEqual(engine.battery.store.source_checkpoint['receipt'],consumed)
        await engine.close()
        self.assertEqual(CommandJournal(self.journal_path).state()['owner'],'fenced')
        replacement = self.engine()
        replacement.paired_release = dict(self.pair,app_version='app-fix',integration_version='transport-fix',core_sha256='b'*64)
        await replacement.load()
        await replacement.activate()
        self.assertEqual(replacement.activation['activation_id'],first)
        self.assertGreater(replacement.battery._processing['receipt'],consumed)
        self.assertFalse(self.native_calls)

    async def queue_observations(self, count):
        at = datetime.now(timezone.utc).isoformat()
        await asyncio.gather(*(self.stream.capture('observation',dict(
            entity_id='sensor.replay_power',state=str(index),attributes={'unit_of_measurement':'W'},
            last_reported=at,last_changed=at,last_updated=at,kind='state_report')) for index in range(count)))

    async def test_dashboard_opens_before_accounting_and_keeps_commands_and_settings_gated(self):
        from shs_app.server import Dashboard, create_app
        from aiohttp.test_utils import TestClient, TestServer
        from unittest.mock import AsyncMock
        from dataclasses import replace
        engine = self.engine()
        await engine.load()
        engine.gateway.connected['contract'] = {'companion_version':'companion'}
        fixture = json.loads((Path(__file__).parents[2]/'tests/fixtures/schema-9-mixed-mode-plan.json').read_text())
        engine.household.optimisation_plan = fixture['plan']
        engine.household.ports = replace(engine.household.ports,
            utcnow=lambda:datetime.fromisoformat(fixture['validation_time']))
        (self.root/'bundle.json').write_text(json.dumps({'protocol':2,'integration_version':'companion'}))
        (self.root/'app.json').write_text('{"version":"app"}')
        dashboard = Dashboard(self.root,self.root)
        dashboard.engine = engine
        engine.publish_ui = dashboard.publish_runtime
        entered, proceed = asyncio.Event(), asyncio.Event()
        consume = engine.consume
        async def wait_for_accounting():
            entered.set()
            await proceed.wait()
            return await consume()
        task = None
        with (patch.object(engine,'consume',side_effect=wait_for_accounting),
              patch.object(engine.gateway,'project',AsyncMock()) as native_projection):
            try:
                task = asyncio.create_task(engine.activate())
                await asyncio.wait_for(entered.wait(),3)
                payload = dashboard.payload()
                self.assertIsNotNone(payload['snapshot']['entries'][0]['schedule'])
                self.assertEqual(payload['connection']['state'],'recovering')
                self.assertFalse(payload['snapshot']['entries'][0]['operation']['actionable'])
                self.assertEqual(payload['snapshot']['entries'][0]['controllers'],{})
                self.assertIsNotNone(payload['recovery'])
                self.assertFalse(engine.writer.enabled)
                self.assertFalse(engine.started)
                native_projection.assert_not_awaited()
                async with TestClient(TestServer(create_app(dashboard,self.root,trusted_peer='127.0.0.1'))) as client:
                    async with client.post('/api/configuration/save',json={}) as response:
                        self.assertEqual(response.status,503)
                self.assertFalse(self.native_calls)
            finally:
                proceed.set()
                if task is not None:
                    await task
            await engine.project()
            self.assertEqual(dashboard.payload()['connection']['state'],'connected')
            self.assertIsNone(dashboard.payload()['recovery'])
            native_projection.assert_awaited_once()

    async def test_startup_replay_batches_a_backlog_and_recovers_lost_processing_ack(self):
        await self.queue_observations(600)
        engine = self.engine()
        await engine.load()
        call = engine.gateway.call
        committed = []
        async def lose_ack(operation, body):
            if operation == 'ack_processed':
                committed.append(engine.battery.store.source_checkpoint['receipt'])
                self.assertEqual(committed[-1],body['through'])
                raise OSError('processing acknowledgement lost')
            return await call(operation, body)
        with patch.object(engine.gateway,'call',side_effect=lose_ack):
            with self.assertRaisesRegex(OSError,'acknowledgement lost'):
                await engine.activate()
        self.assertFalse(engine.writer.enabled)
        self.assertGreater(committed[0],0)
        self.assertEqual(engine.inbox.progress()['floor'],committed[0])
        await engine.close()
        replacement = self.engine()
        await replacement.load()
        self.assertEqual(replacement.battery.store.source_checkpoint['receipt'],committed[0])
        before = replacement.battery.store.resource_counts()['storage_commits']
        await replacement.activate()
        self.assertTrue(replacement.started)
        self.assertEqual(replacement.mirror.report('sensor.replay_power')['state'],'599')
        self.assertEqual(replacement.inbox.progress()['floor'],replacement.battery._processing['receipt'])
        self.assertLess(replacement.battery.store.resource_counts()['storage_commits'] - before,10)
        self.assertFalse(self.native_calls)

    async def test_startup_failed_batch_replays_uncommitted_prefix_without_retiring_it(self):
        await self.queue_observations(300)
        engine = self.engine()
        await engine.load()
        before = engine.battery.store.source_checkpoint
        with patch.object(engine.battery.store,'_commit',side_effect=OSError('batch interrupted')):
            with self.assertRaisesRegex(OSError,'batch interrupted'):
                await engine.activate()
        self.assertFalse(engine.writer.enabled)
        self.assertEqual(engine.battery.store.source_checkpoint,before)
        self.assertEqual(engine.inbox.progress()['floor'],0)
        await engine.close()
        replacement = self.engine()
        await replacement.load()
        await replacement.activate()
        self.assertEqual(replacement.mirror.report('sensor.replay_power')['state'],'299')
        self.assertEqual(replacement.inbox.progress()['floor'],replacement.battery._processing['receipt'])
        self.assertFalse(self.native_calls)

    async def test_projection_upgrade_restarts_without_changing_ownership_or_sending_commands(self):
        from shs_core.native_configuration import native_options
        def previous_projection(options):
            return {key: value for key, value in native_options(options).items()
                    if key not in ('house_consumption_power_entity', 'solar_production_power_entity')}
        engine = self.engine()
        with (patch('shs_app.engine.native_options', previous_projection),
              patch('shs_app.physical_ports.native_options', previous_projection),
              patch('shs_core.gateway_service.native_options', previous_projection)):
            await engine.load()
            await engine.configuration.commit(engine.configuration.revision,
                dict(engine.configuration.options(), house_consumption_power_entity='sensor.house_power',
                     solar_production_power_entity='sensor.solar_power'),
                'saved-power-sensors')
            await engine.activate()
            self.assertNotIn('solar_production_power_entity', self.service.source.options())
        saved = deepcopy(engine.configuration.options())
        revision = engine.configuration.revision
        activation = engine.activation['activation_id']
        ownership = deepcopy(self.service.physical.ownership.records)
        await engine.close()
        replacement = self.engine()
        await replacement.load()
        await replacement.activate()
        self.assertEqual(replacement.configuration.revision, revision + 1)
        self.assertEqual(replacement.configuration.options(), saved)
        self.assertEqual(self.service.source.options()['solar_production_power_entity'], 'sensor.solar_power')
        self.assertEqual(replacement.activation['activation_id'], activation)
        self.assertEqual(self.service.physical.ownership.records, ownership)
        self.assertFalse(self.native_calls)

    def battery_rig(self):
        from test_battery_runtime import Rig
        rig = Rig()
        # Use the same finite native rows on opposite sides of the wire codec.
        self.entry['options'] = rig.options
        self.service.source.options = lambda:deepcopy(rig.options)
        self.service.battery.options = self.service.source.options
        self.service.battery.reports = lambda entity:rig.rows.get(entity)
        self.service.battery.now = lambda:rig.now
        self.service.battery.fence._now_ms = lambda:rig.now
        native = self.service.physical.native_executor
        native.read_state = lambda entity:SimpleNamespace(state=rig.rows[entity]['state'],attributes=rig.rows[entity]['attributes'])
        async def send(domain, action, data):
            self.native_calls.append((domain,action,data))
            rig.rows[data['entity_id']]['state'] = str(data.get('value',data.get('option')))
        native.send = send
        return rig

    async def remote_battery(self, rig, *, resume=False):
        """The real multiplexed client and remote writer over HA's result envelope."""
        from shs_app.gateway_client import GatewayClient
        from shs_app.physical_ports import RemoteBattery
        socket = LoopbackSocket(self.service)
        async def ws_connect(*args,**kwargs):return socket
        client = GatewayClient(SimpleNamespace(ws_connect=ws_connect),'loopback','token',self.service.identity,None,
            paired_release={'app_version':'app'})
        self.addAsyncCleanup(client.close)
        await client.connect()
        page = await client.call('receipts',dict(after=0,limit=256))
        await client.call('ack_delivery',dict(through=page['through']))
        reconciliation = (await client.call('reconcile',dict(checkpoint_sha256='a'*64)))['reconciliation']
        if resume:
            await client.call('resume',dict(reconciliation_id=reconciliation['id']))
        else:
            await client.call('activate',dict(activation_id='battery-test',proof=reconciliation['proof']))
        writer = RemoteBattery(client,rig.runtime,lambda:rig.now,context=self.service.context)
        writer.enabled = True
        rig.coordinator.battery_writer = writer
        rig.runtime.physical = writer
        self.addAsyncCleanup(rig.runtime.close,release=False)
        return socket,client,writer

    async def test_remote_capacity_reservations_reduce_and_restore_charge(self):
        rig = self.battery_rig()
        await self.remote_battery(rig)
        rig.rows['sensor.pv']['state'] = '500'
        self.external_import_w = 9000  # Native/pending loads exceed their meters.
        await rig.runtime.open()
        for external, limit, charge in ((9000, 10000, .95), (1000, 10000, 1.899),
                                       (9500, 10000, .475), (1000, 2000, .95)):
            with self.subTest(external_import_w=external, import_limit_w=limit):
                self.external_import_w = external
                self.import_limit_w = limit
                for _ in range(3):
                    await rig.advance(5000)
                self.assertEqual(float(rig.rows['number.charge']['state']), charge)
                self.assertEqual(rig.runtime.host.state.frame.external.import_w, external)
                self.assertEqual(rig.runtime.host.state.frame.limits.import_w, limit)
                self.assertEqual(rig.runtime.host.state.groups[0].status, 'adopted')
                self.assertFalse(rig.runtime.host.state.groups[0].release_pending)
                published=(await self.stream.call('load_record','grid_capacity'))['coordination']['withdrawal']
                current=rig.runtime.host.state.groups[0].desired
                self.assertEqual((published['request_id'],published['request_revision']),
                                 (current.id,current.revision))
                self.assertEqual(published['controls'],self.service.battery.target_controls(current))

    async def test_gateway_start_hold_uses_bounded_demand_and_retires_without_a_timer(self):
        rig = self.battery_rig()
        await self.remote_battery(rig)
        self.external_import_w = 3400
        self.grid_charge_hold = True
        await rig.runtime.open()
        for _ in range(3):
            await rig.advance(1000)
        state = rig.runtime.host.state
        self.assertEqual(state.frame.external.import_w, 3400)
        self.assertEqual(state.frame.limits.import_w, 3400)
        self.assertEqual(state.execution.assessment.charge_dc_w, 0)

        rig.rows['sensor.house']['state'] = '1300'
        for event in await rig.runtime._observe('battery'):
            await rig.runtime.host.accept(event)
        self.assertEqual(rig.runtime.host.state.frame.external.import_w, 3700)

        # The native effect still reserves the device's power after dispatch.
        # That bound alone must no longer stop planned battery charging.
        self.grid_charge_hold = False
        for _ in range(3):
            await rig.advance(1000)
        self.assertGreater(rig.runtime.host.state.execution.assessment.charge_dc_w, 0)

    async def test_slow_route_admission_keeps_the_session_and_the_battery_grant(self):
        # 3 October 2026: HA's journal answered a battery route after the host's
        # preparation budget. Abandoning that one call closed the whole socket,
        # so HA revoked the grant and handed the battery back every quarter hour.
        from dataclasses import replace
        from shs_core import battery_runtime
        rig = self.battery_rig()
        socket,client,writer = await self.remote_battery(rig)
        journal = socket.hold('battery_route')
        with patch.object(battery_runtime,'RUNTIME_LIMITS',replace(battery_runtime.RUNTIME_LIMITS,transition_timeout_ms=20)):
            await rig.runtime.open()
            await rig.runtime.refresh()
            await asyncio.wait_for(rig.runtime.host.idle(),2)
        failure = rig.runtime.host.state.groups[0].transition_work
        self.assertIn('timed out',failure.reason)
        self.assertFalse(self.native_calls)
        self.assertIsNotNone(client.socket)
        self.assertTrue(self.service.active)
        self.assertTrue(writer.is_current(writer.grant,rig.runtime.identity()))
        self.assertTrue(self.service.battery.fence.snapshot()['grant_current'])
        # HA answers after the app stopped waiting; the next preparation is admitted
        # on the same session and reaches the native controls.
        # The host copied the artificial 20 ms limit when it opened. Restore its
        # normal budget: an ordinary durable route need not finish within 20 ms.
        rig.runtime.host.state = replace(rig.runtime.host.state,limits=battery_runtime.RUNTIME_LIMITS)
        propose = self.service.battery.propose
        async def delayed_route(*args):
            await asyncio.sleep(.04)
            return await propose(*args)
        with patch.object(self.service.battery,'propose',delayed_route):
            journal.set()
            await rig.advance(failure.retry_at_ms-rig.now)
        self.assertTrue(self.native_calls,str(rig.runtime.snapshot()))
        self.assertIsNotNone(client.socket)
        self.assertEqual(client.pending,{})
        self.assertTrue(self.service.battery.fence.snapshot()['grant_current'])

    async def test_route_admission_may_outlast_a_second_while_its_observation_is_usable(self):
        rig = self.battery_rig()
        socket,client,writer = await self.remote_battery(rig)
        journal = socket.hold('battery_route')
        await rig.runtime.open()
        await rig.runtime.refresh()
        asyncio.get_running_loop().call_later(1.2,journal.set)
        await asyncio.wait_for(rig.runtime.host.idle(),10)
        self.assertTrue(self.native_calls,str(rig.runtime.snapshot()))
        self.assertFalse([row for row in rig.runtime._fault_history if 'timed out' in row['reason']])

    async def test_grant_revoked_by_ha_is_requested_again_without_waiting_for_its_expiry(self):
        # 3 October 2026: HA revoked the grant with the session still active, and
        # the app kept proposing with it until its own renewal almost fourteen
        # minutes later.
        rig = self.battery_rig()
        socket,client,writer = await self.remote_battery(rig)
        await rig.runtime.open()
        await rig.runtime.refresh()
        await asyncio.wait_for(rig.runtime.host.idle(),2)
        def settings():
            return (rig.rows['select.mode']['state'],float(rig.rows['number.charge']['state']),float(rig.rows['number.discharge']['state']))
        commanded = settings()
        self.assertEqual(commanded[0],'Command Charging (PV First)',str(rig.runtime.snapshot()))
        await rig.advance(5000)  # The commanded settings are observed before HA changes them.
        self.service.invalidate_configuration()
        self.service.configuration_pending = False  # The settings revision has been captured.
        await self.service.battery.maintain_obligation()
        self.assertEqual(settings(),commanded)  # A revoked writer is not a release.
        rig.rows['number.charge']['state'] = '1.0'  # A correction is due under the revoked grant.
        granted = writer.grant
        for _ in range(4):
            await rig.advance(5000)
        self.assertNotEqual(writer.grant,granted)
        self.assertTrue(self.service.battery.fence.snapshot()['grant_current'])
        self.assertEqual(settings(),commanded,str(rig.runtime.snapshot()))
        self.assertIsNotNone(client.socket)

    async def test_route_refused_while_ha_captures_metadata_keeps_the_grant_and_the_plan(self):
        # A renamed or new entity makes HA refuse commands until the app has the
        # new context. Nothing is handed back, and the standing grant is used again.
        rig = self.battery_rig()
        socket,client,writer = await self.remote_battery(rig)
        await rig.runtime.open()
        await rig.runtime.refresh()
        await asyncio.wait_for(rig.runtime.host.idle(),2)
        await rig.advance(5000)
        granted,epoch = writer.grant,self.service.battery.fence.snapshot()['epoch']
        self.service.invalidate_context()
        rig.rows['number.charge']['state'] = '1.0'  # A correction is due while HA is unsettled.
        calls = len(self.native_calls)
        await rig.advance(5000)
        await self.service.battery.maintain_obligation()
        self.assertEqual(len(self.native_calls),calls)
        self.assertIs(writer.grant,granted)
        self.assertFalse(rig.runtime._releasing)
        self.assertTrue(rig.runtime.snapshot()['writer_current'])
        self.service.configuration_pending = False
        await rig.advance(5000)
        self.assertEqual(float(rig.rows['number.charge']['state']),1.899,str(rig.runtime.snapshot()))
        self.assertEqual(rig.rows['select.mode']['state'],'Command Charging (PV First)')
        self.assertIs(writer.grant,granted)
        self.assertEqual(self.service.battery.fence.snapshot()['epoch'],epoch)

    async def test_step_refused_during_metadata_capture_is_readmitted_without_uncertainty(self):
        rig = self.battery_rig()
        socket, client, writer = await self.remote_battery(rig)
        step = socket.hold('battery_step')
        await rig.runtime.open()
        await rig.runtime.refresh()
        async with asyncio.timeout(2):
            while not writer.routes:
                await asyncio.sleep(.001)
        grant = writer.grant
        self.service.invalidate_context()
        step.set()
        host = rig.runtime.host
        await asyncio.wait_for(host.idle(), 2)
        group = host.state.groups[0]
        self.assertIn('Reconcile and activate', rig.runtime.snapshot()['runtime_reason'])
        self.assertFalse(self.native_calls)
        self.assertFalse(group.attempts)
        self.assertIsNone(group.plan)
        self.assertNotEqual(rig.runtime.snapshot()['state'], 'fault')

        self.service.configuration_pending = False
        await rig.advance(group.retry_not_before_ms - rig.now)
        self.assertEqual(rig.rows['select.mode']['state'], 'Command Charging (PV First)')
        self.assertIs(writer.grant, grant)
        self.assertIs(client.socket, socket)

    async def test_lost_app_session_keeps_the_battery_settings(self):
        # An app restart, crash or dropped socket is not a release. HA fences the
        # writer and leaves the battery in the mode the controller last set.
        rig = self.battery_rig()
        socket,client,writer = await self.remote_battery(rig)
        await rig.runtime.open()
        await rig.runtime.refresh()
        await asyncio.wait_for(rig.runtime.host.idle(),2)
        await rig.advance(5000)
        commanded = {key:rig.rows[key]['state'] for key in ('select.mode','number.charge','number.discharge')}
        self.assertEqual(commanded['select.mode'],'Command Charging (PV First)')
        calls = len(self.native_calls)
        await client.close()
        self.assertFalse(self.service.active)
        self.assertFalse(self.service.battery.fence.snapshot()['grant_current'])
        for _ in range(3):
            rig.now += 600000
            await self.service.battery.maintain_obligation()
        self.assertEqual(len(self.native_calls),calls)
        self.assertEqual({key:rig.rows[key]['state'] for key in commanded},commanded)
        # Taking the battery out of Controlling is what hands it back, app or no app.
        rig.options['device_modes']['$battery'] = 'monitoring'
        await self.service.battery.maintain_obligation()
        self.assertEqual(rig.rows['select.mode']['state'],'Maximum Self Consumption')

    async def commanded_battery(self):
        """A battery SHS is already controlling, with no execution evidence yet."""
        rig = self.battery_rig()
        socket,client,writer = await self.remote_battery(rig)
        await rig.runtime.open()
        await rig.runtime.refresh()
        await asyncio.wait_for(rig.runtime.host.idle(),2)
        await rig.advance(5000)
        self.assertEqual(rig.rows['select.mode']['state'],'Command Charging (PV First)',str(rig.runtime.snapshot()))
        self.assertEqual(self.battery_faults(rig),[])
        return rig,socket,client

    def battery_faults(self, rig):
        queued = [row[2] for row in rig.runtime._execution_observations]
        return [row for row in [*(row[3] for row in rig.execution_observations),*queued]
                if row is not None and row['status'] == 'faulted']

    def interrupted_send(self, rig, *, written):
        """HA has started the next native write; it lands or fails on release."""
        native = self.service.physical.native_executor
        write,entered,release = native.send,asyncio.Event(),asyncio.Event()
        self.addCleanup(release.set)
        async def send(*args):
            entered.set()
            await release.wait()
            if not written:
                raise ConnectionError('synthetic battery integration stopped first')
            await write(*args)
        native.send = send
        self.addCleanup(setattr,native,'send',write)
        rig.rows['number.charge']['state'] = '1.0'  # A correction is due.
        return write,entered,release

    async def reconnected(self, rig):
        """The app rebuilds its battery runtime from disk for each HA session."""
        from shs_core.battery_runtime import BatteryRuntime
        await rig.runtime.close(release=False)
        rig.now += 150000
        rig.runtime = BatteryRuntime(rig.coordinator,rig.controller,rig.store,lambda:rig.now)
        self.service.battery.fence._now_ms = lambda:rig.now
        session = await self.remote_battery(rig,resume=True)
        await rig.runtime.open()
        return session

    async def lose_connection_during_send(self, *, written):
        rig,socket,client = await self.commanded_battery()
        write,entered,release = self.interrupted_send(rig,written=written)
        rig.now += 5000
        await rig.runtime.refresh()
        await asyncio.wait_for(entered.wait(),2)
        await client.close()
        await asyncio.wait_for(rig.runtime.host.idle(),2)
        release.set()
        await asyncio.gather(*socket.work)
        self.service.physical.native_executor.send = write
        self.native_calls.clear()
        return rig,write

    async def test_connection_lost_during_a_written_battery_command_is_not_a_battery_fault(self):
        # 17 December 2026: HA restarted while a discharge limit was being sent.
        # The app reported battery_command_failed, so the next plan left the
        # battery idle throughout and SHS put it in Standby until a second plan.
        rig,_ = await self.lose_connection_during_send(written=True)
        self.assertEqual(self.battery_faults(rig),[])
        await self.reconnected(rig)
        for _ in range(4):
            await rig.advance(5000)
        self.assertEqual(self.battery_faults(rig),[])
        self.assertEqual(rig.runtime.host.state.groups[0].status,'adopted',str(rig.runtime.snapshot()))
        self.assertEqual(float(rig.rows['number.charge']['state']),1.899)
        self.assertEqual(self.native_calls,[])  # The readings already show it landed.

    async def test_connection_lost_before_a_battery_write_lands_sends_it_again(self):
        rig,_ = await self.lose_connection_during_send(written=False)
        self.assertEqual(self.battery_faults(rig),[])
        self.assertEqual(float(rig.rows['number.charge']['state']),1.0)
        await self.reconnected(rig)
        for _ in range(4):
            await rig.advance(5000)
        self.assertEqual(self.battery_faults(rig),[])
        self.assertEqual(rig.runtime.host.state.groups[0].status,'adopted',str(rig.runtime.snapshot()))
        self.assertEqual(float(rig.rows['number.charge']['state']),1.899)
        # Only the lost limit is sent. The battery is never moved to another mode.
        self.assertEqual([call[2]['entity_id'] for call in self.native_calls],['number.charge'])

    async def test_connection_lost_while_preparing_a_battery_command_is_not_a_battery_fault(self):
        rig,socket,client = await self.commanded_battery()
        socket.hold('battery_route')
        rig.rows['number.charge']['state'] = '1.0'
        rig.now += 5000
        await rig.runtime.refresh()
        async with asyncio.timeout(2):
            while not client.pending:
                await asyncio.sleep(.001)
        await client.close()
        await asyncio.wait_for(rig.runtime.host.idle(),2)
        self.assertEqual(self.battery_faults(rig),[])
        for task in tuple(socket.work):task.cancel()

        await self.reconnected(rig)
        rig.runtime._report('home','An unrelated notice before the retry is due')
        self.assertEqual(self.battery_faults(rig),[])
        for _ in range(4):
            await rig.advance(5000)
        self.assertEqual(self.battery_faults(rig),[])
        self.assertEqual(float(rig.rows['number.charge']['state']),1.899,str(rig.runtime.snapshot()))
        self.assertEqual(rig.rows['select.mode']['state'],'Command Charging (PV First)')

    async def test_write_that_fails_because_ha_is_stopping_is_not_a_battery_fault(self):
        # HA stops its integrations together: the battery's own integration can
        # refuse the write before the app's socket closes.
        rig,socket,client = await self.commanded_battery()
        native = self.service.physical.native_executor
        async def send(*args):
            self.service.closed = True
            self.service.revoke()
            raise ConnectionError('synthetic battery integration is unloading')
        native.send = send
        rig.rows['number.charge']['state'] = '1.0'
        rig.now += 5000
        await rig.runtime.refresh()
        await asyncio.wait_for(rig.runtime.host.idle(),2)
        self.assertEqual(self.battery_faults(rig),[])

    async def refuse_battery_writes(self, rig):
        async def refused(*args):raise ConnectionError('synthetic battery refuses the write')
        self.service.physical.native_executor.send = refused
        rig.rows['number.charge']['state'] = '1.0'
        for _ in range(3):
            await rig.advance(5000)

    async def test_battery_command_that_fails_while_connected_is_still_a_fault(self):
        rig,socket,client = await self.commanded_battery()
        await self.refuse_battery_writes(rig)
        self.assertIn({'status':'faulted','cause':'battery_command_failed'},self.battery_faults(rig))

    async def test_battery_command_that_fails_after_reconnecting_is_still_a_fault(self):
        rig,_ = await self.lose_connection_during_send(written=False)
        await self.reconnected(rig)
        self.assertEqual(self.battery_faults(rig),[])
        await self.refuse_battery_writes(rig)
        self.assertIn({'status':'faulted','cause':'battery_command_failed'},self.battery_faults(rig))

    async def test_verification_ends_battery_control_without_gateway_writes(self):
        rig = self.battery_rig()
        socket,client,writer = await self.remote_battery(rig)
        await rig.runtime.open()
        await rig.runtime.refresh()
        await asyncio.wait_for(rig.runtime.host.idle(),2)
        await rig.advance(5000)
        self.assertEqual(rig.rows['select.mode']['state'],'Command Charging (PV First)')
        keys=('select.mode','number.charge','number.discharge')
        retained={key:rig.rows[key]['state'] for key in keys}
        calls=len(self.native_calls)
        rig.options['device_modes']['$battery'] = 'control_verification'
        self.service.invalidate_configuration()
        self.service.configuration_pending = False  # The settings revision has been captured.
        for _ in range(12):
            await rig.advance(5000)
            if rig.runtime.host is None:
                break
        await self.service.battery.maintain_obligation()
        self.assertEqual({key:rig.rows[key]['state'] for key in keys},retained)
        self.assertFalse(self.service.battery.obligation['pending'])
        for _ in range(3):
            await rig.advance(5000)
        self.assertEqual(len(self.native_calls),calls)  # Verification itself writes nothing.
        self.assertIsNotNone(client.socket)

    async def test_completed_demotion_handback_preserves_later_manual_limits(self):
        rig = self.battery_rig()
        socket,client,writer = await self.remote_battery(rig)
        await rig.runtime.open()
        await rig.runtime.refresh()
        await asyncio.wait_for(rig.runtime.host.idle(),2)
        await rig.advance(5000)
        rig.options['device_modes']['$battery'] = 'monitoring'
        self.service.invalidate_configuration()
        self.service.configuration_pending = False
        for _ in range(12):
            await rig.advance(5000)
            if rig.runtime.host is None:
                break
        self.assertEqual(float(rig.rows['number.discharge']['state']),4.0)
        self.assertFalse(self.service.battery.obligation['pending'])
        rig.rows['number.discharge']['state'] = '0'
        calls = len(self.native_calls)
        for _ in range(3):
            await rig.advance(5000)
        await client.close()
        rig.now += 900000
        await self.service.battery.maintain_obligation()
        self.assertEqual(len(self.native_calls),calls)
        self.assertEqual(rig.rows['number.discharge']['state'],'0')

    async def test_controlling_runtime_uses_remote_admission_and_durable_native_gateway(self):
        from shs_app.physical_ports import RemoteBattery
        rig = self.battery_rig()
        peer = AppConnection(self.service)
        number = 0
        async def call(operation,body):
            nonlocal number
            number += 1
            return (await peer.request(dict(id=number,operation=operation,body=body)))['result']
        await call('connect',dict(identity=self.service.identity,instance='battery-runtime'))
        proof = (await call('reconcile',dict(checkpoint_sha256='a'*64)))['reconciliation']['proof']
        page = await call('receipts',dict(after=0,limit=256))
        await call('ack_delivery',dict(through=page['through']))
        await call('activate',dict(activation_id='battery-test',proof=proof))
        bridge = SimpleNamespace(call=call,connected=True)
        writer = RemoteBattery(bridge,rig.runtime,lambda:rig.now,context=self.service.context)
        writer.enabled = True
        rig.coordinator.battery_writer = writer
        rig.runtime.physical = writer
        self.addAsyncCleanup(rig.runtime.close,release=False)
        await rig.runtime.open()
        await rig.runtime.refresh()
        await rig.runtime.host.idle()
        self.assertTrue(self.native_calls, str(rig.runtime.snapshot()))
        self.assertTrue(self.service.battery.fence.snapshot()['grant_current'])
        self.assertTrue(rig.store.writes)
        with closing(self.gateway_journal.connect(readonly=True)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM commands WHERE status='service_returned'").fetchone()[0],len(self.native_calls))
        peer.disconnected()
        self.assertFalse(self.service.battery.fence.snapshot()['grant_current'])
        await peer.close()

    async def test_wrong_app_pair_cannot_open_or_activate(self):
        engine = self.engine()
        engine.paired_release = dict(self.pair,app_version='wrong')
        with self.assertRaisesRegex(ValueError,'binary differs'):
            await engine.load()
        self.assertFalse(self.service.active)
        self.assertFalse(self.native_calls)


class ExchangeAlignmentTests(unittest.TestCase):
    def test_exchange_starts_at_its_offset_after_each_quarter_however_long_a_run_took(self):
        quarter = datetime(2026, 11, 6, 20, 15, tzinfo=timezone.utc).timestamp()
        # A run that ended mid-quarter waits for the next quarter plus offset.
        self.assertEqual(seconds_until_aligned(quarter + 400, 900, 30), 900 + 30 - 400)
        # A run that ended just before this quarter's offset still waits for it.
        self.assertEqual(seconds_until_aligned(quarter + 10, 900, 30), 20)
        # A slow run that overran its slot never drifts: it waits for the next slot.
        self.assertEqual(seconds_until_aligned(quarter + 30 + 920, 900, 30), 880)
        # Never a busy loop.
        self.assertEqual(seconds_until_aligned(quarter + 30 + 900 - .2, 900, 30), 1.0)
