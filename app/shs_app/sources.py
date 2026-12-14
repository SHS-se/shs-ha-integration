"""Ordered observations and read-only recorder ports for the app household."""
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from shs_core.household_ports import HomeFacts


def timestamp(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


@dataclass(frozen=True)
class Observation:
    state: str
    attributes: dict
    last_updated: datetime
    last_reported: datetime
    last_changed: datetime


class ObservationMirror:
    def __init__(self):
        self.context = None
        self.rows = {}
        self.listeners = {}
        self.revision = 0
        self.changes = {}
        self.durable_rows = self.rows
        self.row_receipts = {}
        # ``{device key: entity}`` for each device whose meter no longer has the
        # key as its name (shs_core.device_meters). The app names a meter by its
        # device's key; the rows and the context keep Home Assistant's names.
        self.meters = dict
        self._view = None

    def view(self):
        """The context in which a device's key also names the entity its meter is today."""
        context, meters = self.context, self.meters()
        if not context or not meters:
            return context
        cached = self._view
        if cached is not None and cached[0] is context and cached[1] == meters:
            return cached[2]
        present = set(context.get('entity_ids') or ())
        extra = {key: entity for key, entity in meters.items() if key not in present and entity in present}
        view = context
        if extra:
            view = dict(context, entity_ids=[*context['entity_ids'], *sorted(extra)])
            for field in ('entity_names', 'entity_areas', 'entity_registry_ids', 'platforms'):
                source = context.get(field)
                if isinstance(source, dict):
                    view[field] = {**source, **{key: source[entity] for key, entity in extra.items() if entity in source}}
        self._view = (context, dict(meters), view)
        return view

    def install_context(self, context):
        self.context = deepcopy(context)

    def home(self):
        h = self.context['home']
        return HomeFacts(h['latitude'], h['longitude'], h['language'], ZoneInfo(h['timezone']))

    def options(self):
        return deepcopy(self.context['options'])

    def report(self, entity):
        return self.rows.get(self.meters().get(entity, entity))

    def read(self, entity):
        row = self.rows.get(self.meters().get(entity, entity))
        if row is None or row['state'] is None:
            return None
        return Observation(row['state'], row['attributes'], timestamp(row['last_updated']),
                           timestamp(row['last_reported']), timestamp(row['last_changed']))

    def subscribe(self, entity, notify):
        entity = self.meters().get(entity, entity)
        self.listeners.setdefault(entity, set()).add(notify)
        return lambda:self.listeners.get(entity, set()).discard(notify)

    def apply(self, receipt, *, notify=True):
        # Receipt ordinals establish arrival order; timestamps remain provenance.
        self.revision = receipt['ordinal']
        self.changes[self.revision] = deepcopy(receipt)
        if receipt['kind'] == 'observation':
            row = deepcopy(receipt['payload'])
            entity = row['entity_id']
            self.row_receipts[entity] = self.revision
            if row['state'] is None:
                self.rows.pop(entity, None)
                self.durable_rows.pop(entity, None)
            else:
                self.rows[entity] = row
                self.durable_rows[entity] = row
            if notify:
                for callback in tuple(self.listeners.get(entity, ())):
                    callback(entity, self.read(entity), row['kind'])
        elif receipt['kind'] == 'configuration':
            self.context = deepcopy(receipt['payload'])

    def install_snapshot(self, snapshot):
        self.context = deepcopy(snapshot['configuration'])
        self.rows = {key:deepcopy(value['value']) for key,value in snapshot['observations'].items()
                     if value['value']['state'] is not None}
        self.revision = snapshot['through']
        self.changes.clear()
        self.durable_rows = self.rows
        self.row_receipts = {entity:snapshot['through'] for entity in snapshot['observations']}

    def apply_live(self, rows, *, through):
        # Replaceable values have no authority to advance the execution prefix.
        if self.rows is self.durable_rows:
            self.rows = dict(self.rows)
        for entity, row in rows.items():
            if self.row_receipts.get(entity, 0) > through:
                continue
            if row['state'] is None:
                self.rows.pop(entity, None)
            else:
                self.rows[entity] = deepcopy(row)

    def checkpoint(self, through, previous):
        """Freeze only changed sources at the execution prefix, never ahead of it."""
        if previous is None:
            if through != self.revision:
                raise ValueError('Initial source checkpoint must match the current mirror')
            return dict(receipt=through, context=deepcopy(self.context), rows=deepcopy(self.durable_rows))
        rows = dict(previous['rows'])
        context = previous['context']
        for ordinal, receipt in self.changes.items():
            if not previous['receipt'] < ordinal <= through:
                continue
            if receipt['kind'] == 'configuration':
                context = deepcopy(receipt['payload'])
            elif receipt['kind'] == 'observation':
                row = receipt['payload']
                if row['state'] is None:
                    rows.pop(row['entity_id'], None)
                else:
                    rows[row['entity_id']] = row
        if through == self.revision:
            # Also supports a freshly restored mirror without pending deltas.
            for entity in rows.keys()-self.durable_rows.keys():
                rows.pop(entity)
            for entity, row in self.durable_rows.items():
                if row != rows.get(entity):
                    rows[entity] = deepcopy(row)
            if self.context != context:
                context = deepcopy(self.context)
        return dict(receipt=through, context=context, rows=rows)

    def committed(self, through):
        self.changes = {ordinal: row for ordinal, row in self.changes.items() if ordinal > through}


class RemoteHistory:
    def __init__(self, gateway, meters=dict):
        self.gateway = gateway
        self.profiler = gateway.profiler
        # ``{device key: entity}``, as on the mirror: the recorder is asked for the
        # entity a meter is today and answers under the name it was asked for.
        self.meters = meters

    def _named(self, entities):
        """Home Assistant's names for ``entities``, and the names each one was asked for under."""
        meters, asked = self.meters(), {}
        for entity in entities:
            asked.setdefault(meters.get(entity, entity), []).append(entity)
        return asked

    @staticmethod
    def _answered(rows, asked):
        if not isinstance(rows, dict):
            return rows
        result = {}
        for entity, value in rows.items():
            for name in asked.get(entity, (entity,)):
                result[name] = value
        return result

    async def source(self, operation, body):
        name = {'statistics':'ha_statistics','states':'ha_states','forecast':'ha_forecast'}.get(operation,'ha_metadata')
        with self.profiler.measure(name):
            return await self.gateway.call('source', {'operation':operation, 'body':body})

    async def vehicle_readiness(self):
        return await self.source('vehicle_readiness', {})

    async def statistics(self, start, end, entities, period, units, kinds):
        asked = self._named(entities)
        return self._answered(await self.source('statistics', dict(start=start.isoformat(), end=end.isoformat(),
            entities=sorted(asked), period=period, units=units, kinds=sorted(kinds))), asked)

    async def probe_sources(self, entities):
        return await self.source('probe_sources', {'entities':sorted(entities)})

    async def states(self, start, end, entities, *, with_attributes):
        asked = self._named(entities)
        rows = self._answered(await self.source('states', dict(start=start.isoformat(), end=end.isoformat(),
            entities=entities if all(names == [entity] for entity, names in asked.items()) else sorted(asked),
            with_attributes=with_attributes)), asked)
        return {entity:[(timestamp(at), value, attributes) for at,value,attributes in values] for entity,values in rows.items()}

    async def hourly_forecast(self, entity):
        return await self.source('forecast', {'entity':entity})
