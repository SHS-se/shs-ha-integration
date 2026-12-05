"""The vacation mode switch (docs/vacation-mode.md)."""
from homeassistant.components.switch import SwitchEntity

from .vacation_entities import VacationEntity, setup_vacation_entities


class VacationSwitch(VacationEntity, SwitchEntity):
    _attr_icon = 'mdi:palm-tree'

    @property
    def is_on(self):
        record = self.record
        return None if record is None else record.value['enabled']

    @property
    def extra_state_attributes(self):
        record = self.record
        if record is None:
            return None
        return {'start': self.moment('start'), 'end': self.moment('end'), 'active': record.active}

    async def async_turn_on(self, **kwargs):
        await self.change('enabled', True)

    async def async_turn_off(self, **kwargs):
        await self.change('enabled', False)


async def async_setup_entry(hass, entry, async_add_entities):
    await setup_vacation_entities(hass, entry, [VacationSwitch(entry, 'enabled')], async_add_entities)
