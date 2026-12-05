"""When a vacation starts and ends (docs/vacation-mode.md)."""
from homeassistant.components.datetime import DateTimeEntity

from .vacation_entities import VacationEntity, setup_vacation_entities


class VacationMoment(VacationEntity, DateTimeEntity):
    def __init__(self, entry, field):
        super().__init__(entry, field)
        self._attr_icon = 'mdi:calendar-start' if field == 'start' else 'mdi:calendar-end'

    @property
    def native_value(self):
        return self.moment(self.field)

    async def async_set_value(self, value):
        await self.change(self.field, value.isoformat())


async def async_setup_entry(hass, entry, async_add_entities):
    await setup_vacation_entities(hass, entry, [VacationMoment(entry, field) for field in ('start', 'end')],
                                  async_add_entities)
