"""Per-device override controls: when the override ends, and its remaining time.

User requirement, 11 December 2026 (docs/control-continuity.md): a change made
outside SHS starts a timed override of that one device. Both controls are on the
device's own page beside its execution-mode select, and are unavailable unless
that device is overridden. Setting the override time to 0 ends the override;
there is no separate End override button (removed the same day). Each device
also has an Override duration setting, 60 minutes by default: how long an
override lasts, and what the dashboard's - and + step by.
"""
from datetime import datetime, timedelta
from math import ceil

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_interval

from .equipment import equipment_device_info
from .shs_core.const import DOMAIN
from .shs_core.gateway_journal import AdmissionPending, GatewayConflict

# The battery runs through its own runtime and has no device override yet.
UNSUPPORTED = {'battery'}


def overridable_devices(entry):
    catalogue = entry.runtime_data.catalogue
    if catalogue is None:
        return {}
    return {row['permission']['controller_id']: row for row in catalogue['devices']
            if row['planned'] and not row.get('system_member')
            and row['permission']['controller_id'] not in UNSUPPORTED}


def override_device_info(entry, row):
    """The same device page as the device's execution-mode select."""
    area = row.get('room_area_id')
    if area:
        return equipment_device_info(entry, f'room:{area}', row.get('room_name') or area, area=row.get('room_name'))
    return equipment_device_info(entry, row['permission']['controller_id'], row['name'],
                                 area=row.get('equipment_area'))


class DeviceOverrideEntity:
    _attr_should_poll = False
    _attr_has_entity_name = True
    kind = None

    def __init__(self, entry, owner, row):
        self.entry, self.owner = entry, owner
        self._attr_unique_id = f'{entry.entry_id}_device_override_{owner}_{self.kind}'
        self._attr_device_info = override_device_info(entry, row)
        if row.get('room_area_id') or row.get('category') == 'heating':
            self._attr_translation_key = f'heater_{self.kind}'
            self._attr_translation_placeholders = {'device': row['name']}
        else:
            self._attr_translation_key = self.kind

    @property
    def override(self):
        coordinator = self.entry.runtime_data
        if not coordinator.online:
            return None
        return coordinator.service.device_override(self.owner)

    @property
    def available(self):
        return self.override is not None


async def setup_override_entities(hass, entry, async_add_entities, make):
    """Add and remove the controls as devices join or leave execution."""
    coordinator = entry.runtime_data
    kind = make.kind
    prefix = f'{entry.entry_id}_device_override_'
    entities = {}

    @callback
    def refresh(_now=None):
        wanted = overridable_devices(entry)
        for owner in set(entities) - wanted.keys():
            entity = entities.pop(owner)
            hass.async_create_task(entity.async_remove(force_remove=True))
        registry = er.async_get(hass)
        wanted_ids = {f'{prefix}{owner}_{kind}' for owner in wanted}
        for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
            if (registered.platform == DOMAIN and registered.unique_id.startswith(prefix)
                    and registered.unique_id.endswith('_' + kind) and registered.unique_id not in wanted_ids):
                registry.async_remove(registered.entity_id)
        additions = []
        for owner, row in wanted.items():
            if owner not in entities:
                entities[owner] = make(entry, owner, row)
                additions.append(entities[owner])
            elif entities[owner].hass is not None:
                entities[owner].async_write_ha_state()
        if additions:
            async_add_entities(additions)

    entry.async_on_unload(coordinator.async_add_listener(refresh))
    # The end time passes without a new event; availability follows within a minute.
    entry.async_on_unload(async_track_time_interval(hass, refresh, timedelta(minutes=1)))
    refresh()


class DeviceOverrideEnds(DeviceOverrideEntity, SensorEntity):
    """When the device's override ends; Home Assistant shows it counting down."""
    kind = 'override_ends'
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self):
        override = self.override
        return datetime.fromisoformat(override['expires_at']) if override else None

    @property
    def extra_state_attributes(self):
        override = self.override or {}
        return {'started_at': override.get('started_at'), 'changed': override.get('changed') or None}


class DeviceOverrideTime(DeviceOverrideEntity, NumberEntity):
    """Minutes left of the device's override; 0 ends it."""
    kind = 'override_time'
    _attr_device_class = NumberDeviceClass.DURATION
    _attr_native_unit_of_measurement = 'min'
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 0
    _attr_native_max_value = 7 * 24 * 60
    _attr_native_step = 1

    @property
    def native_value(self):
        override = self.override
        if not override:
            return None
        remaining = (datetime.fromisoformat(override['expires_at']) - datetime.now().astimezone()).total_seconds()
        return max(0, ceil(remaining / 60))

    async def async_set_native_value(self, value):
        try:
            await self.entry.runtime_data.service.set_device_override_minutes(self.owner, value)
        except (AdmissionPending, GatewayConflict, ValueError) as error:
            raise HomeAssistantError(str(error)) from error


class DeviceOverrideDuration(DeviceOverrideEntity, NumberEntity):
    """How long an override of this device lasts; available while SHS is connected."""
    kind = 'override_duration'
    _attr_entity_category = EntityCategory.CONFIG
    _attr_device_class = NumberDeviceClass.DURATION
    _attr_native_unit_of_measurement = 'min'
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 1
    _attr_native_max_value = 7 * 24 * 60
    _attr_native_step = 1

    @property
    def available(self):
        return self.entry.runtime_data.online

    @property
    def native_value(self):
        return self.entry.runtime_data.service.device_override_duration(self.owner)

    async def async_set_native_value(self, value):
        try:
            await self.entry.runtime_data.service.set_device_override_duration(self.owner, value)
        except (AdmissionPending, GatewayConflict, ValueError) as error:
            raise HomeAssistantError(str(error)) from error
