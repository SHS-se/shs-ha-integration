"""Durable captured settings owned by the device gateway."""
from copy import deepcopy


def decode_ownership(value):
    """Decode the existing controller Store without acquiring hardware ownership.

    This decoder is also used by dormant migration checks. It does not consult
    live entities. Retired run clocks are discarded on decode.
    """
    if type(value) is not dict:
        raise ValueError('Invalid device ownership record')
    allowed = {'records', 'overrides', 'retired_pool_temperature_settings', 'runs'}
    if set(value) - allowed or any(type(item) is not dict for item in value.values()):
        raise ValueError('Unsupported device ownership record')
    records = deepcopy(value.get('records', {}))
    for device, record in records.items():
        if (type(device) is not str or not device or type(record) is not dict
                or type(record.get('options')) is not dict or type(record.get('originals')) is not dict
                or any(type(entity) is not str or not entity for entity in record['originals'])):
            raise ValueError('Invalid captured device settings')
        mapping = record['options'].get('device_control_mappings', {}).get(device.removeprefix('device:'), {})
        if device.startswith('device:') and mapping.get('control_type') == 'setpoint' and 'original_hvac_modes' not in record:
            # Previous versions captured numeric climate targets only in Heat.
            # Upgrade the historical baseline independently of today's live mode.
            modes = {entity: 'heat' for entity in record['originals'] if entity.startswith('climate.')}
            if modes:
                record['original_hvac_modes'] = modes
    overrides = value.get('overrides', {})
    if any(type(key) is not str or type(reason) is not str for key, reason in overrides.items()):
        raise ValueError('Invalid device override record')
    # Overrides held only external-change latches. SHS now switches such a
    # change back (user requirement, 18 October 2026), so a journalled latch
    # is discarded and the device resumes Controlling.
    return records, {}, deepcopy(value.get('retired_pool_temperature_settings', {}))


class DeviceOwnership:
    """Single mutable owner of restoration records.

    Methods are called under the gateway's command lock. Save captures a private
    value before awaiting storage; later in-memory mutations cannot change what
    that save means.
    """
    def __init__(self, store):
        self.store = store
        self.records = {}
        self.overrides = {}
        self.retired_pool_temperature_settings = {}

    async def load(self):
        value = await self.store.async_load()
        decoded = decode_ownership(value if value is not None else {})
        self.records, self.overrides, self.retired_pool_temperature_settings = decoded
        if value and self.records != value.get('records', {}):
            await self.save()

    def snapshot(self):
        return deepcopy({'records': self.records, 'overrides': self.overrides,
                         'retired_pool_temperature_settings': self.retired_pool_temperature_settings})

    async def save(self):
        await self.store.async_save(self.snapshot())

    async def abandon(self, devices):
        if not devices:
            return
        remaining = {device: record for device, record in self.records.items() if device not in devices}
        if len(remaining) != len(self.records):
            await self.store.async_save({**self.snapshot(), 'records': deepcopy(remaining)})
            self.records = remaining

    async def follow_renames(self, names):
        """Follow Home Assistant's renames in the captured settings. Returns whether anything changed.

        Only names change: no device is released or commanded. A device's key,
        its meter, is its identity here and is not renamed.
        """
        from .entity_renames import device_keys, renamed
        snapshot = self.snapshot()
        records = {}
        for device, record in snapshot['records'].items():
            keys = device_keys(record.get('options')) | {device.removeprefix('device:')}
            records[device] = renamed(record, {old: new for old, new in names.items() if old not in keys})
        retired = renamed(snapshot['retired_pool_temperature_settings'], names)
        if records == snapshot['records'] and retired == snapshot['retired_pool_temperature_settings']:
            return False
        await self.store.async_save({**snapshot, 'records': deepcopy(records), 'retired_pool_temperature_settings': deepcopy(retired)})
        self.records, self.retired_pool_temperature_settings = records, retired
        return True

    async def capture(self, device, options, originals, *, original_hvac_modes=None):
        if device in self.records:
            return self.records[device]
        record = {'options': deepcopy(options), 'originals': deepcopy(originals)}
        if original_hvac_modes:
            record['original_hvac_modes'] = dict(original_hvac_modes)
        snapshot = self.snapshot()
        snapshot['records'][device] = deepcopy(record)
        await self.store.async_save(snapshot)
        self.records[device] = record
        return record
