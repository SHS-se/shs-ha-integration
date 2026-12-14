"""Follow Home Assistant's renames of the entities the settings name.

A user can rename any entity in Home Assistant. The registry keeps a permanent
ID for it, so the app remembers the ID of every entity its settings name and,
when a name disappears, asks Home Assistant which entity now has that ID. The
settings are then rewritten with the new name wherever the old one appears.

The meter of an Energy Dashboard device is the exception. The name it had when
SHS first saw the device is the device's key in the settings, in what SHS has
recorded about controlling it and on the website, so it is never rewritten.
The device keeps its key, and the ``device_meters`` setting records which
entity its meter is now (device_meters).
"""
import re

_ENTITY = re.compile(r"[a-z_][a-z0-9_]*\.[a-z0-9_]+")

# Settings keyed by device. Their keys are devices, not entities a setting reads.
DEVICE_KEYED = ("device_control_mappings", "device_modes", "planning_admissions",
                "device_category_overrides", "device_setups", "device_meters")


def device_keys(options) -> set:
    """Entities that are a device's key in the settings."""
    keys = set()
    for name in DEVICE_KEYED:
        value = (options or {}).get(name)
        if isinstance(value, dict):
            keys.update(key for key in value if isinstance(key, str) and _ENTITY.fullmatch(key))
    return keys


def remembered(known, registry_ids, configured) -> dict:
    """The permanent ID of each configured entity: from Home Assistant when it says, else as last seen.

    Entities the settings no longer name are forgotten.
    """
    result = {}
    for entity in sorted(configured or ()):
        identity = (registry_ids or {}).get(entity) or (known or {}).get(entity)
        if isinstance(identity, str) and identity:
            result[entity] = identity
    return result


def lost(known, configured, present) -> dict:
    """Configured entities Home Assistant no longer has, with the permanent ID last seen for each."""
    present = set(present or ())
    return {entity: identity for entity, identity in (known or {}).items()
            if entity in (configured or ()) and entity not in present}


def renames(lost_entities, current_names, *, keep=()) -> dict:
    """``{old name: new name}`` for lost entities whose permanent ID now has another name.

    Names in ``keep`` (a device's key) are not renamed.
    """
    result = {}
    for old, identity in (lost_entities or {}).items():
        new = (current_names or {}).get(identity)
        if old not in keep and isinstance(new, str) and _ENTITY.fullmatch(new) and new != old:
            result[old] = new
    return result


def renamed(value, names):
    """``value`` with every string that is exactly an old name replaced by its new name, keys included.

    A key whose new name is already a key of the same mapping is left as it is,
    so neither entry is lost.
    """
    if not names:
        return value
    if isinstance(value, str):
        return names.get(value, value)
    if isinstance(value, list):
        return [renamed(item, names) for item in value]
    if isinstance(value, tuple):
        return tuple(renamed(item, names) for item in value)
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            new = names.get(key, key) if isinstance(key, str) else key
            if new != key and new in value:
                new = key
            result[new] = renamed(item, names)
        return result
    return value
