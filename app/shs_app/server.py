"""Ingress dashboard and supervisor for the app-owned household runtime."""
import asyncio
from contextlib import suppress
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3

from aiohttp import ClientSession, ClientTimeout, ClientError, web

from .companion import install
from .storage import Diagnostics
from .database_census import DatabaseCensus
from .profiling import AppProfiler, profiled
from .projection import PlanView
from shs_core.app_projection import schedule
from .logging_config import configure_logging, ConnectionLog
from shs_core.connection_health import ConnectionHealth, RetryBackoff
from shs_core.api import ShsConnectionError, connection_trace
from .records import RecordStore
from .gateway_client import GatewayDisconnected
from shs_wire.protocol import PROTOCOL
from shs_core.gateway_journal import GatewayConflict
from shs_core.operational_attention import execution_attention, merge_attention, pipeline_issue

LOGGER = logging.getLogger(__name__)


class Dashboard:
    def __init__(self, data, bundle, supervisor="http://supervisor", token=""):
        self.profiler = AppProfiler()
        self.data, self.bundle, self.supervisor, self.token = data, bundle, supervisor, token
        self.manifest = json.loads((bundle / "bundle.json").read_text())
        self.version = json.loads((bundle / "app.json").read_text())["version"]
        self.db = Diagnostics(data)
        self.storage_census = DatabaseCensus()
        self.connection = {"state": "connecting", "message": "Connecting to Home Assistant"}
        self.snapshot = None
        self.schedule = PlanView(lambda plan, state: schedule(plan, {'state':state}))
        self.system = {"sampled_at": None, "resources": None, "error": None, "database": None}
        self.companion = {"state": "not_requested", "message": "Companion installation is controlled in the app's Home Assistant configuration."}
        self.app_info = None
        self.session = None
        self.engine = None
        self.control_owner = "Migration pending"
        self.connection_log = ConnectionLog(LOGGER)
        self.connection_store = RecordStore(data/"connection-health.json")
        self.connection_health = ConnectionHealth(self.connection_store, lambda: None)
        self.connection_retry = RetryBackoff()

    async def get(self, path):
        async with self.session.get(self.supervisor + path, headers={"Authorization":"Bearer "+self.token}) as response:
            if response.status != 200:
                error_type = ShsConnectionError if response.status >= 500 else ValueError
                raise error_type(f"Home Assistant returned HTTP {response.status}")
            return await response.json()

    def publish_runtime(self, value):
        with self.profiler.measure('dashboard_build'):
            from math import isfinite
            from shs_core.app_projection import attention_links
            engine = self.engine
            values = value['values']
            operation = values['operational_status']
            if not engine.started:
                operation = {**operation,'actionable':False,'recovering':True,
                    'label':'Accounting is catching up',
                    'reason':'The saved schedule is available. New controller decisions wait for queued observations to be accounted.'}
            entry = {'id':engine.identity['entry_id'], 'title':'Smart Home Solutions', 'state':'loaded',
                'accuracy':values['forecast_accuracy'], 'accuracy_error':values['forecast_accuracy_error'], 'input_accuracy':values['input_accuracy'],
                'operation':operation, 'schedule':self.schedule.get(values['optimisation_plan'],operation['state']),
                'schedule_revision':self.schedule.revision,
                'controllers':value['controllers'] if engine.started else {}, 'attention':attention_links(values['attention_items'],engine.identity['entry_id'],engine.household.client.base_url),
                'measurements':{}}
            if not engine.started and self.snapshot:
                retained = next((item['attention'] for item in self.snapshot['entries'] if item['id']==entry['id']), [])
                entry['attention'] = merge_attention(retained, entry['attention'])
            options = engine.household.resolved_options()
            for name,key,unit in (('house','house_consumption_power_entity','W'),('solar','solar_production_power_entity','W'),
                ('grid','grid_power_entity','W'),('battery','battery_power_measurement_entity','W'),('battery_soc','battery_soc_entity','%')):
                entity = options.get(key)
                row = engine.mirror.report(entity)
                measured = None
                if row:
                    source_unit = row['attributes'].get('unit_of_measurement')
                    try:
                        raw = float(row['state'])
                        if isfinite(raw) and source_unit in ({'W','kW'} if unit=='W' else {'%'}):
                            measured = raw*(1000 if source_unit=='kW' else 1)
                    except (TypeError,ValueError):pass
                entry['measurements'][name] = dict(value=measured,unit=unit,entity_id=entity,
                    observed_at=row['last_reported'] if row else None)
            self.snapshot = dict(protocol=PROTOCOL,integration_version=engine.gateway.connected['contract']['companion_version'],
                sampled_at=datetime.now(timezone.utc).isoformat(),entries=[entry])
            if engine.activation is not None:
                self.control_owner = 'SHS app'
            if engine.started:
                self.connection = {'state':'connected','message':'App runtime active; connected to the Home Assistant gateway'}
                self.connection_log.connected()
                self.connection_health.verified('gateway')
                self.connection_retry.reset()
            else:
                self.connection = {'state':'recovering','message':'Accounting is catching up. Devices keep the last settings SHS sent.'}

    async def runtime(self):
        from hashlib import sha256
        from .companion import hashes
        from .engine import AppEngine
        from .backends import BackendChanged
        from .migration_check import encoded
        pair = dict(protocol=self.manifest['protocol'],integration_version=self.manifest['integration_version'],
            app_version=self.version,core_sha256=sha256(encoded(hashes(self.bundle/'core/shs_core'))).hexdigest())
        target = RecordStore(self.data/'runtime-target.json')
        # The one-off import worker selects the exact private runtime directory.
        # No source integration or observer controller is started here.
        waiting = False
        while True:
            selected = await target.async_load()
            if selected is None:
                if not waiting:
                    LOGGER.info('Waiting for the saved SHS runtime migration')
                    waiting = True
                self.connection = {'state':'connecting','message':'Waiting for the one-off SHS data migration'}
                await asyncio.sleep(5)
                continue
            self.engine = AppEngine(selected['path'],self.session,self.supervisor+'/core/websocket',self.token,
                paired_release=pair,publish=self.publish_runtime,app_url='/app/'+self.app_info['slug'])
            self.profiler = self.engine.profiler
            self.connection = {'state':'recovering','message':'Loading saved settings and checking queued Home Assistant observations.'}
            self.connection_health.progress("connecting")
            self.connection_log.attempt()
            try:
                await self.engine.run()
            except asyncio.CancelledError:
                raise
            except BackendChanged:
                self.connection = {'state':'recovering','message':'Applying the selected plan backend.'}
                continue
            except Exception as error:
                self.connection_log.disconnected(error)
                if isinstance(error, (ClientError, TimeoutError, ShsConnectionError, GatewayDisconnected, ConnectionError)):
                    self.connection_health.failed('gateway', error)
                self.connection = {'state':'disconnected','message':str(error)+'. Reconnecting with a new gateway session.',
                                   'persistent':not isinstance(error,(ClientError,TimeoutError,ShsConnectionError,GatewayDisconnected,ConnectionError))}
            delay = self.connection_retry.next()
            self.connection_health.progress('waiting', (datetime.now(timezone.utc)+timedelta(seconds=delay)).isoformat())
            await asyncio.sleep(delay)

    @profiled('diagnostics_sample')
    async def resources(self):
        sampled_at = datetime.now(timezone.utc).isoformat()
        values, error = None, None
        try:
            response = await self.get("/addons/self/stats")
            values = response["data"]
            self.connection_health.verified("supervisor")
            self.app_info = (await self.get("/addons/self/info"))["data"]
        except (ClientError, TimeoutError, ShsConnectionError) as exception:
            self.connection_health.failed('supervisor', exception)
        except (ValueError, KeyError) as exception:
            error = str(exception)
        try:
            telemetry = {}
            if self.connection["state"] == "connected" and self.snapshot:
                now = datetime.fromisoformat(sampled_at)
                for entry in self.snapshot["entries"]:
                    plan = entry.get("schedule")
                    active = next((slot for slot in plan["household"] if
                        datetime.fromisoformat(slot["start"]) <= now < datetime.fromisoformat(slot["start"]) + timedelta(hours=slot["duration_hours"])), None) if plan else None
                    telemetry[entry["id"]] = {"measured_w": entry.get("measurements", {}).get("house", {}).get("value"),
                        "planned_w": active.get("load_w") if active else None,
                        "plan_id": plan["plan_id"] if active else None}
            await asyncio.to_thread(self.db.record, sampled_at, {"resources": values, "telemetry": telemetry})
            database = await asyncio.to_thread(self.db.snapshot)
            storage = await asyncio.to_thread(self.storage_census.sample,self.data,self.engine.root if self.engine else None,
                self.engine.identity["entry_id"] if self.engine and self.engine.identity else None)
            if self.engine and self.engine.battery:
                storage["operations"] = self.engine.battery.store.resource_counts()
            disk = await asyncio.to_thread(shutil.disk_usage, self.data)
            self.system = {"sampled_at": sampled_at, "resources": values, "error": error,
                           "database": database, "storage": storage, "filesystem_free_bytes": disk.free}
        except (OSError, ValueError, sqlite3.Error) as exception:
            self.system = {**self.system, "error": "Diagnostic storage failed: " + str(exception)}

    async def run(self):
        await self.connection_health.restore()
        while self.app_info is None:
            try:
                self.app_info = (await self.get('/addons/self/info'))['data']
                self.connection_health.verified('supervisor')
            except (ClientError, TimeoutError, ShsConnectionError) as error:
                self.connection_health.failed('supervisor', error)
                await asyncio.sleep(self.connection_retry.next())
        async def sample():
            while True:
                await self.resources()
                await asyncio.sleep(60)
        tasks = [asyncio.create_task(self.runtime()),asyncio.create_task(sample())]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
            await self.connection_health.close()
            await self.connection_store.async_close()

    def payload(self):
        recovery = None
        if self.connection['state'] == 'recovering' and self.engine and not self.engine.started:
            processing = self.engine.battery._processing if self.engine.battery else None
            recovery = {'processed_receipt': (processing['receipt'] - int(not processing['complete'])) if processing else None}
        attention = [item for entry in (self.snapshot or {}).get('entries',[]) for item in entry.get('attention',[])]
        engine = self.engine
        if engine is not None:
            if engine.started:
                # Read current owners even if building/publishing a snapshot
                # failed. Recovery removes only that owner's active failure.
                attention = execution_attention(engine.controller.status, None, engine.cached.get('devices',[]))
                operation = engine.household.operational_status
                if operation['state'] in ('unavailable','expired','not_configured'):
                    attention.append(pipeline_issue('plan', operation['reason']))
            attention = merge_attention(attention,engine.operational_attention())
        if self.system['error']:
            attention = merge_attention(attention,[pipeline_issue('background',self.system['error'],key='app:diagnostics')])
        for lane, episode in self.connection_health.episodes.items():
            if self.connection_health.persistent(lane):
                attention = merge_attention(attention, [pipeline_issue('background', episode['detail'], key='app:connection:'+lane)])
        from shs_core.app_projection import attention_links
        attention = attention_links(attention, engine.identity['entry_id'] if engine and engine.identity else '',
                                    engine.household.client.base_url if engine and engine.household else None)
        return {"app_version": self.version, "required_companion": self.manifest["integration_version"],
                "attention":attention,
                "recovery": recovery,
                "protocol": PROTOCOL, "connection": {**self.connection,
                    'persistent': self.connection.get('persistent', False) or self.connection_health.persistent('gateway'),
                    'retry_at': self.connection_health.state['retry_at']},
                "cloud_connection": engine.household.connection_health.snapshot() if engine and engine.household else None,
                "snapshot": self.snapshot, "system": self.system, "companion": self.companion,
                "app_slug": self.app_info.get("slug") if self.app_info else None,
                "sidebar_enabled": self.app_info.get("ingress_panel") if self.app_info else None,
                "control_owner": self.control_owner}


def create_app(observer, static, *, trusted_peer="172.30.32.2"):
    @web.middleware
    async def ingress(request, handler):
        # Check the socket peer, never X-Forwarded-For or another supplied header.
        if request.remote != trusted_peer:
            raise web.HTTPForbidden(text="Access this app through Home Assistant Ingress")
        response = await handler(request)
        response.headers.update({"X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin",
            "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'self'; object-src 'none'; base-uri 'self'"})
        return response

    app = web.Application(middlewares=[ingress])
    async def state(request):
        with observer.profiler.measure('state_encode'):
            payload = observer.payload()
            known = request.headers.get('X-SHS-Known-Schedule')
            entries = (payload.get('snapshot') or {}).get('entries', [])
            if known and len(entries) == 1 and entries[0].get('schedule_revision') == known:
                # Only the immutable schedule can be reused. Never edit the
                # shared snapshot or suppress fresh measurements and warnings.
                entry = dict(entries[0])
                del entry['schedule']
                entry['schedule_unchanged'] = True
                payload = {**payload, 'snapshot': {**payload['snapshot'], 'entries': [entry]}}
            response = web.json_response(payload, headers={'Cache-Control':'no-store'})
        return response
    async def index(request):
        return web.FileResponse(static / "index.html", headers={"Cache-Control": "no-cache"})
    def engine():
        value = observer.engine
        if value is None or value.closed or not value.started or not value.gateway.connected:
            raise web.HTTPServiceUnavailable(text='SHS is reconnecting. Wait for the app to become ready before editing settings.')
        return value

    async def configuration(request):
        if request.content_type != 'application/json' or request.headers.get('Sec-Fetch-Site') in ('cross-site','same-site'):
            raise web.HTTPForbidden(text='Configuration changes must originate in the SHS app')
        runtime = engine()
        try:
            body = await request.json()
            if type(body) is not dict:
                raise ValueError('Configuration request must be an object')
            action = request.match_info['action']
            result = await runtime.editor.action(action,body)
            if action == 'device_room':
                # The registry write can briefly pause native projection
                # admission. The response already has the saved room.
                runtime.wake_projection.set()
            elif action not in ('pair_backend','select_backend'):
                await runtime.project()
            return web.json_response(result,headers={'Cache-Control':'no-store'})
        except (ValueError,TypeError,KeyError) as error:
            code = 'configuration_conflict' if isinstance(error, GatewayConflict) else 'invalid_configuration'
            return web.json_response(dict(code=code,message=str(error),
                field_errors=getattr(error,'field_errors',{}),configuration=runtime.configuration.status()),
                status=409,headers={'Cache-Control':'no-store'})

    async def heating(request):
        edit = None
        if request.method == 'POST':
            if request.content_type != 'application/json' or request.headers.get('Sec-Fetch-Site') in ('cross-site','same-site'):
                raise web.HTTPForbidden(text='Heating changes must originate in the SHS app')
            edit = await request.json()
            if type(edit) is not dict:
                raise web.HTTPBadRequest(text='Invalid heating control request')
        try:
            result = await engine().gateway.call('heating', {'edit': edit})
        except (GatewayConflict, ValueError) as error:
            return web.json_response({'message': str(error)}, status=409)
        return web.json_response(result, headers={'Cache-Control': 'no-store'})

    async def diagnostics(request):
        from .downloads import controller_download
        content,summary = await controller_download(engine())
        return web.Response(body=content,content_type='application/gzip',headers={
            'Content-Disposition':'attachment; filename="shs-controller-diagnostics.json.gz"',
            'X-SHS-Diagnostics-Summary':json.dumps(summary),'Cache-Control':'no-store'})

    app.router.add_get("/api/state", state)
    app.router.add_get("/api/heating", heating)
    app.router.add_post("/api/heating", heating)
    app.router.add_post('/api/configuration/{action}',configuration)
    app.router.add_get('/api/diagnostics/controller.json.gz',diagnostics)
    async def app_logs(request):
        from .downloads import app_log_download
        content = await asyncio.to_thread(app_log_download, observer.data/'logs')
        return web.Response(body=content, content_type='application/zip', headers={
            'Content-Disposition':'attachment; filename="shs-app-logs.zip"', 'Cache-Control':'no-store'})
    app.router.add_get('/api/diagnostics/app-logs.zip', app_logs)
    app.router.add_get("/", index)
    app.router.add_static("/", static, show_index=False)
    return app


async def main():
    data, bundle = Path("/data"), Path("/opt/shs/companion")
    options = json.loads((data / 'options.json').read_text())
    configure_logging(options.get('log_level','info'), data/'logs')
    observer = Dashboard(data, bundle, token=os.environ['SUPERVISOR_TOKEN'])
    LOGGER.info('Starting SHS app %s; companion=%s log_level=%s',observer.version,observer.manifest['integration_version'],options.get('log_level','info'))
    if options["install_companion"]:
        try:
            observer.companion = await asyncio.to_thread(install, bundle, Path("/homeassistant"), data)
        except (OSError, ValueError) as error:
            observer.companion = {"state": "failed", "message": str(error)}
        LOGGER.info("Companion: %s", observer.companion["message"])
    async with ClientSession(timeout=ClientTimeout(total=180), trace_configs=[connection_trace()]) as session:
        observer.session = session
        runner = web.AppRunner(create_app(observer, Path("/opt/shs/web")),access_log=logging.getLogger('aiohttp.access'))
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", 8099).start()
        task = asyncio.create_task(observer.run())
        try:
            await task
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
