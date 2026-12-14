"""A device's permanent identity, apart from the name of its energy meter.

User requirement, 15 December 2026: the website must not need a meter's
entity ID nor care when it changes, and how SHS tracks a device across a
rename stays hidden from users (docs/entity-renames.md).

A device has one permanent key. Everything SHS keeps about the device, here
and on the website, is filed under it, and it is also the name SHS itself
uses for the device's meter. Home Assistant's permanent registry ID of the
meter says which entity that is today; the ``device_meters`` setting holds
the entity for every device whose meter no longer has the key as its name.
Only the places that read Home Assistant translate the key to that entity.

A device known before this was written keeps the key it had, the name its
meter had then. A device first seen afterwards gets a key made from the
registry ID, so no later entity can take its name.
"""
import re

OPTION = "device_meters"
_UNSAFE = re.compile(r"[^a-z0-9_]")


def permanent_key(registry_id) -> str:
    """The key of a device first seen now: entity shaped, and never an entity Home Assistant has."""
    return "sensor.shs_meter_" + _UNSAFE.sub("_", str(registry_id).lower())


def aliases(options) -> dict:
    """``{device key: the entity its meter is today}`` for devices whose meter is not named by the key."""
    value = (options or {}).get(OPTION)
    return {key: entity for key, entity in value.items()
            if isinstance(key, str) and isinstance(entity, str) and entity and entity != key
            } if isinstance(value, dict) else {}


def with_aliases(options, meters) -> dict:
    """``options`` holding exactly ``meters``; the setting is absent while no meter differs from its key."""
    result = {key: value for key, value in (options or {}).items() if key != OPTION}
    meters = {key: entity for key, entity in sorted((meters or {}).items()) if entity and entity != key}
    if meters:
        result[OPTION] = meters
    return result


def lost(keys, meters, record, last_seen, present) -> dict:
    """``{device key: registry ID}`` of each device whose meter Home Assistant no longer shows.

    A device with no known registry ID cannot be followed and is left out.
    """
    present = set(present or ())
    result = {}
    for key in sorted(keys or ()):
        meter = (meters or {}).get(key, key)
        if meter in present:
            continue
        identity = (record or {}).get(key) or (last_seen or {}).get(meter) or (last_seen or {}).get(key)
        if isinstance(identity, str) and identity:
            result[key] = identity
    return result


def followed(meters, lost_devices, current) -> tuple[dict, set]:
    """The meters after following every renamed one, and the keys of devices whose meter was deleted.

    ``current`` is ``{registry ID: entity}`` as Home Assistant answers now. An ID
    it does not answer for belongs to no entity any more.
    """
    result, deleted = dict(meters or {}), set()
    for key, identity in (lost_devices or {}).items():
        entity = (current or {}).get(identity)
        if not isinstance(entity, str) or not entity:
            deleted.add(key)
        elif entity == key:
            result.pop(key, None)
        else:
            result[key] = entity
    return result, deleted


def assigned(dashboard_ids, *, meters, record, adopted, registry_ids, current, listed=None, last_seen=None,
             present=(), settings_keys=()) -> tuple[list, dict, dict, dict]:
    """Which device each Energy Dashboard meter is.

    Returns ``[(dashboard ID, device key, entity or None)]`` in dashboard order,
    then the meters setting, the registry-ID record and the dashboard IDs each
    device has been listed under, as they are afterwards. The entity is None
    when Home Assistant no longer has the meter. Two dashboard rows for one
    device, its old and its new name, are one device: the first is kept.

    ``registry_ids`` are the IDs Home Assistant gives the dashboard's meters now,
    ``current`` the entity each already known ID has now, ``adopted`` whether the
    devices known before this record existed have been taken over. The dashboard
    does not follow a rename, so a row can name an entity that is gone: ``listed``
    remembers which device every row was.
    """
    meters, record, listed = dict(meters or {}), dict(record or {}), dict(listed or {})
    present = set(present or ()) | set(registry_ids or ())
    rows, seen = [], set()
    for dashboard_id in dashboard_ids:
        by_meter = {entity: key for key, entity in meters.items()}
        # A device the settings name whose meter was renamed before its ID was recorded here.
        by_identity = {(last_seen or {}).get(key): key for key in sorted(settings_keys or ())
                       if key not in present and (last_seen or {}).get(key)}
        by_identity.update({identity: key for key, identity in record.items() if identity})
        identity = (registry_ids or {}).get(dashboard_id)
        familiar = dashboard_id in record or dashboard_id in settings_keys or not adopted
        if dashboard_id in present:
            entity = dashboard_id
            known = record.get(dashboard_id) or (last_seen or {}).get(dashboard_id)
            if identity and identity in by_identity:
                key = by_identity[identity]
            elif dashboard_id in by_meter and not (identity and record.get(by_meter[dashboard_id])):
                key = by_meter[dashboard_id]
            elif familiar and dashboard_id not in meters and not (identity and known and identity != known):
                key = dashboard_id
            elif identity:
                key = permanent_key(identity)
            elif dashboard_id in meters:
                continue  # Nothing tells this entity from the device whose key is its name.
            else:
                key = dashboard_id
        else:
            # The dashboard still lists a name the meter had.
            key = listed.get(dashboard_id) or by_meter.get(dashboard_id) or dashboard_id
            known = record.get(key) or (last_seen or {}).get(dashboard_id)
            entity = (current or {}).get(known) if known else None
            if entity is None and meters.get(key) in present:
                entity = meters[key]
            identity = None
        if key in seen:
            continue
        seen.add(key)
        record[key] = identity or record.get(key) or known or None
        listed[dashboard_id] = key
        if entity == key:
            meters.pop(key, None)
        elif entity:
            meters[key] = entity
        rows.append((dashboard_id, key, entity))
    return rows, meters, record, listed
