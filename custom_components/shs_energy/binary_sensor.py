"""Whether a vacation is in force now, for the household's own automations (docs/vacation-mode.md)."""
from homeassistant.components.binary_sensor import BinarySensorEntity

from .vacation_entities import VacationEntity, setup_vacation_entities


class VacationActive(VacationEntity, BinarySensorEntity):
    _attr_icon = 'mdi:palm-tree'

    @property
    def is_on(self):
        record = self.record
        return None if record is None else record.active


async def async_setup_entry(hass, entry, async_add_entities):
    await setup_vacation_entities(hass, entry, [VacationActive(entry, 'active')], async_add_entities)
