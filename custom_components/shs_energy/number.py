"""Writable setpoint and time controls for each SHS heating zone."""
from datetime import datetime, timedelta

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode

from .heating_entities import HeatingEntity, setup_heating_entities
from .ev_override_entities import EvOverrideEntity, setup_ev_override_entities
from .override_entities import DeviceOverrideDuration, DeviceOverrideTime, setup_override_entities


class HeatingNumber(HeatingEntity, NumberEntity):
    _attr_mode = NumberMode.BOX

    def __init__(self, entry, owner, row, field):
        super().__init__(entry, owner, row, field)
        self._attr_translation_key = 'heating_target' if field == 'target' else 'heating_minutes'
        self._attr_device_class = NumberDeviceClass.TEMPERATURE if field == 'target' else NumberDeviceClass.DURATION
        self._attr_native_unit_of_measurement = '°C' if field == 'target' else 'min'

    @property
    def available(self):
        return super().available and (self.field != 'target'
            or bool(self.row.get('relay_states'))
            or self.row['min_c'] is not None and self.row['max_c'] is not None)

    @property
    def native_value(self):
        if self.field != 'target':
            return self.minutes
        return self.row.get('target_c')

    @property
    def native_min_value(self):
        if self.field != 'target':
            return 1
        minimum = self.row['min_c']
        return minimum if minimum is not None else super().native_min_value

    @property
    def native_max_value(self):
        if self.field == 'target':
            maximum = self.row['max_c']
            return maximum if maximum is not None else super().native_max_value
        now = self.entry.runtime_data.service.heating.now()
        return (datetime.max.replace(tzinfo=now.tzinfo) - now) // timedelta(minutes=1)

    @property
    def native_step(self):
        return self.row['step'] if self.field == 'target' else 1

    @property
    def extra_state_attributes(self):
        return {key: self.row.get(key) for key in ('planned_target_c', 'applied_c', 'expires_at',
                                                    'override_target_c', 'scheduled_heating', 'scheduled_room_mode', 'scheduled_floor_c', 'equipment_names',
                                                    'relay_states', 'equipment_targets', 'equipment_states')}

    async def async_set_native_value(self, value):
        await self.change(value)


class EvOverrideNumber(EvOverrideEntity, NumberEntity):
    """Charge target (%) or hours to reach it; both track the car while idle."""
    _attr_mode = NumberMode.BOX
    _attr_native_step = 1

    def __init__(self, entry, field):
        super().__init__(entry, field)
        if field == 'target':
            self._attr_device_class = NumberDeviceClass.BATTERY
            self._attr_native_unit_of_measurement = '%'
            self._attr_native_min_value, self._attr_native_max_value = 0, 100
        else:
            self._attr_device_class = NumberDeviceClass.DURATION
            self._attr_native_unit_of_measurement = 'h'
            self._attr_native_min_value, self._attr_native_max_value = 0, 10_000

    @property
    def native_value(self):
        if not self.available:
            return None
        return self.display_target() if self.field == 'target' else self.display_hours()

    async def async_set_native_value(self, value):
        await self.change(value)


def remove_room_override_time(hass, entry):
    """Retire the room Override time numbers (11 December 2026): each device's
    Override duration replaces them (docs/control-continuity.md)."""
    from homeassistant.helpers import entity_registry as er
    from .shs_core.const import DOMAIN
    registry = er.async_get(hass)
    prefix = f'{entry.entry_id}_heating_'
    for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (registered.domain == 'number' and registered.platform == DOMAIN
                and registered.unique_id.startswith(prefix) and registered.unique_id.endswith('_minutes')):
            registry.async_remove(registered.entity_id)


async def async_setup_entry(hass, entry, async_add_entities):
    remove_room_override_time(hass, entry)
    await setup_heating_entities(hass, entry, lambda entry, owner, row: [HeatingNumber(entry, owner, row, 'target')])
    await setup_ev_override_entities(hass, entry, lambda entry: [
        EvOverrideNumber(entry, field) for field in ('target', 'hours')], async_add_entities)
    await setup_override_entities(hass, entry, async_add_entities, DeviceOverrideTime)
    await setup_override_entities(hass, entry, async_add_entities, DeviceOverrideDuration)
