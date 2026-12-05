"""Home Assistant controls for vacation mode (docs/vacation-mode.md)."""
from datetime import timedelta

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval

from .sensor import home_device_info
from .shs_core.gateway_journal import GatewayConflict
from .shs_core.vacation import moment


class VacationEntity:
    """The record lives with the gateway, so the controls work while the app is away."""
    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, entry, field):
        self.entry, self.field = entry, field
        self._attr_unique_id = f'{entry.entry_id}_vacation_{field}'
        self._attr_translation_key = f'vacation_{field}'
        self._attr_device_info = home_device_info(entry)

    @property
    def record(self):
        service = self.entry.runtime_data.service
        return None if service is None else service.vacation

    @property
    def available(self):
        return self.record is not None

    def moment(self, field):
        record = self.record
        return None if record is None else moment(record.value[field])

    async def change(self, field, value):
        try:
            await self.entry.runtime_data.service.change_vacation(field, value)
        except (GatewayConflict, ValueError, TypeError) as error:
            raise HomeAssistantError(str(error)) from error


async def setup_vacation_entities(hass, entry, entities, async_add_entities):
    """One lifecycle for the switch, the two moments and the active sensor."""
    @callback
    def refresh(_now=None):
        for entity in entities:
            if entity.hass is not None:
                entity.async_write_ha_state()

    async_add_entities(entities)
    entry.async_on_unload(entry.runtime_data.async_add_listener(refresh))
    # The record wakes the listeners at its start and end; the minute is a second look.
    entry.async_on_unload(async_track_time_interval(hass, refresh, timedelta(minutes=1)))
