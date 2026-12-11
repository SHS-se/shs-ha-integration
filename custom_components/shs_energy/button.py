"""End the car's charge override and reevaluate the plan.

The room-level Return to plan button and the per-device End override button
were removed on 11 December 2026: a device's override time set to 0 ends its
override (docs/control-continuity.md).
"""
from homeassistant.components.button import ButtonEntity
from homeassistant.helpers import entity_registry as er

from .ev_override_entities import EvOverrideEntity, setup_ev_override_entities
from .shs_core.const import DOMAIN


class EndChargeOverride(EvOverrideEntity, ButtonEntity):
    async def async_press(self):
        await self.change(None)


def remove_retired_buttons(hass, entry):
    """Retire removed buttons' registry entries so they do not linger unavailable."""
    registry = er.async_get(hass)
    retired = ((f'{entry.entry_id}_heating_', '_resume'), (f'{entry.entry_id}_device_override_', '_end_override'))
    for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
        if registered.domain == 'button' and registered.platform == DOMAIN and any(
                registered.unique_id.startswith(prefix) and registered.unique_id.endswith(suffix)
                for prefix, suffix in retired):
            registry.async_remove(registered.entity_id)


async def async_setup_entry(hass, entry, async_add_entities):
    remove_retired_buttons(hass, entry)
    await setup_ev_override_entities(hass, entry, lambda entry: [EndChargeOverride(entry, 'end')],
                                     async_add_entities)
