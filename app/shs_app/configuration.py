"""The single app-owned settings writer and its acknowledged HA projection."""
import asyncio
import logging
from copy import deepcopy
from datetime import datetime,timezone
from uuid import uuid4

from shs_core.gateway_journal import GatewayConflict, digest
from .records import RecordStore


class Configuration:
    def __init__(self, root, identity, install, *, project, on_applied=None, on_commit=None):
        self.record = RecordStore(root / 'configuration.json')
        self.identity, self.install = identity, install
        self.project = project
        self.on_applied = on_applied
        # Told of every committed settings document before it is applied. It
        # keeps records beside the settings and can never stop a save.
        self.on_commit = on_commit
        self.lock = asyncio.Lock()
        self.data = None

    @property
    def revision(self):
        return self.data['applied_revision']

    def options(self):
        return deepcopy(self.data['applied_options'])

    def credentials(self):
        return deepcopy(self.data['credentials'])

    def status(self):
        return dict(revision=self.revision, desired_revision=self.data['revision'],
                    state='applied' if self.revision == self.data['revision'] else 'pending')

    async def load(self, installed, credentials):
        async with self.lock:
            self.data = await self.record.async_load()
            if self.data is None:
                if installed['revision'] != 0:
                    raise GatewayConflict('App settings are missing after adoption; restore the app configuration record')
                self.data = dict(schema=1, identity=self.identity, revision=1, applied_revision=0,
                    options=deepcopy(installed['options']), applied_options=deepcopy(installed['options']),
                    credentials=await credentials(), adopted_digest=digest(installed['options']), requests={})
                await self.record.async_save(self.data)
            elif self.data.get('schema') != 1 or self.data.get('identity') != self.identity:
                raise GatewayConflict('Unsupported app configuration schema or installation identity')
            # An app update can change the native projection without changing
            # saved settings. Already acknowledged revisions are immutable:
            # persist the new revision before sending its changed projection.
            if (installed['revision'] == self.data['revision'] == self.revision
                    and installed['digest'] != digest(self.project(self.data['options']))):
                updated = dict(self.data, revision=self.revision + 1)
                await self.record.async_save(updated)
                self.data = updated
            await self._apply()
        # Explicitly retire obsolete hot-water fields through the same
        # acknowledged writer, preserving every other setting and permission.
        cleaned = self.options()
        for key in ('pv_forecast_latitude', 'pv_forecast_longitude', 'grid_import_limit_w'):
            cleaned.pop(key, None)
        for mapping in cleaned.get('device_control_mappings', {}).values():
            mapping.pop('max_inhibit_slots', None)
            mapping.pop('running_power_w', None)
            mapping.pop('maximum_power_w', None)
        # One phone list for every kind of notice became one list for each kind.
        chosen = cleaned.pop('notification_entities', None)
        if cleaned.pop('notify_heat_pump_protection', True) and chosen:
            cleaned.setdefault('notify_phones_heat_pump_protection', chosen)
        if cleaned != self.options():
            await self.commit(self.revision, cleaned, 'retire-obsolete-planning-fields-v5')

    async def _apply(self):
        desired = self.data
        projected = self.project(desired["options"])
        result = await self.install(dict(expected_revision=desired['applied_revision'],
            revision=desired['revision'], options=projected, digest=digest(projected)))
        if result != {'revision':desired['revision'], 'digest':digest(projected)}:
            raise GatewayConflict('HA did not acknowledge the desired configuration revision')
        if desired['applied_revision'] != desired['revision']:
            updated = dict(desired, applied_revision=desired['revision'], applied_options=deepcopy(desired['options']))
            await self.record.async_save(updated)
            self.data = updated
            if self.on_applied is not None:
                self.on_applied()

    async def commit(self, expected_revision, options, request_id, *, reviewed=False, verification=None, intent=None):
        if (type(expected_revision) is not int or type(request_id) is not str or not request_id
                or (not callable(options) if intent is not None else type(options) is not dict)):
            raise ValueError('A configuration revision, document and request identity are required')
        async with self.lock:
            request_digest = digest(dict(expected_revision=expected_revision, intent=intent)) if intent is not None else digest(dict(expected_revision=expected_revision, reviewed=reviewed,
                options={k:v for k,v in options.items() if k!='configuration_reviewed_at'}
                if verification is None else {'verification_owner': verification[0]}))
            prior = self.data['requests'].get(request_id)
            if prior:
                if prior['digest'] != request_digest:
                    raise GatewayConflict('Configuration request identity reused with different values')
                pending = self.revision < prior['revision']
                if pending:
                    await self._apply()
                return {'revision':prior['revision'], 'replayed':not pending}
            if self.data['revision'] != self.revision:
                raise GatewayConflict('A configuration change is still waiting for Home Assistant; reconnect before editing')
            if expected_revision != (verification[1] if verification is not None else self.revision):
                raise GatewayConflict('Configuration changed in another window or Home Assistant; refresh before saving')
            if intent is not None:
                options = await options(self.options())
            revision = self.revision + 1
            requests = dict(list(self.data['requests'].items())[-127:])
            requests[request_id] = dict(digest=request_digest, revision=revision)
            if verification is None:
                committed=deepcopy(options)
            else:
                # Only rebase the explicit stop. A settings save that was
                # already ahead of it still owns all other fields.
                owner, _ = verification
                committed=self.options()
                if owner not in committed.get('device_modes', {}):
                    raise GatewayConflict('The device no longer has an execution mode')
                committed['device_modes'][owner]='control_verification'
            if reviewed:committed['configuration_reviewed_at']=datetime.now(timezone.utc).isoformat()
            updated = dict(self.data, revision=revision, options=committed, requests=requests)
            await self.record.async_save(updated)
            self.data = updated
            if self.on_commit is not None:
                try:
                    await self.on_commit(deepcopy(committed), intent)
                except Exception:
                    logging.getLogger(__name__).exception('A record kept beside the settings could not be updated')
            await self._apply()
            return {'revision':revision}

    async def admit(self, expected, admitted):
        if expected != self.options():
            raise GatewayConflict('Configuration changed during planning admission')
        await self.commit(self.revision, admitted, uuid4().hex)
