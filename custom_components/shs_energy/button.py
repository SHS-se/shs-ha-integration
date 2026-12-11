"""End a device's override, or the car's charge override, and reevaluate the plan.

The room-level Return to plan button was removed on 11 December 2026: each
device's End override replaces it (docs/control-continuity.md).
"""
from homeassistant.components.button import ButtonEntity
from homeassistant.helpers import entity_registry as er

from .ev_override_entities import EvOverrideEntity, setup_ev_override_entities
from .override_entities import EndDeviceOverride, setup_override_entities
from .shs_core.const import DOMAIN


class EndChargeOverride(EvOverrideEntity, ButtonEntity):
    async def async_press(self):
        await self.change(None)


def remove_return_to_plan(hass, entry):
    """Retire the room buttons' registry entries so they do not linger unavailable."""
    registry = er.async_get(hass)
    prefix = f'{entry.entry_id}_heating_'
    for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (registered.domain == 'button' and registered.platform == DOMAIN
                and registered.unique_id.startswith(prefix) and registered.unique_id.endswith('_resume')):
            registry.async_remove(registered.entity_id)


async def async_setup_entry(hass, entry, async_add_entities):
    remove_return_to_plan(hass, entry)
    await setup_override_entities(hass, entry, async_add_entities, EndDeviceOverride)
    await setup_ev_override_entities(hass, entry, lambda entry: [EndChargeOverride(entry, 'end')],
                                     async_add_entities)
