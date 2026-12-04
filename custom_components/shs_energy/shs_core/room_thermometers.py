"""A room's thermometers over time: which one served the room, and since when.

The room's thermometer setting says which sensor reads the room now. It used to
be taken as having read it always, so changing the setting rewrote the room's
whole past from the new sensor. The app keeps this dated list instead. Each
entry is one thermometer and the time from which it served the room; a setting
changed now ends one entry and starts the next, and nothing earlier moves.

An entry is ``{"id", "entity_id", "registry_id", "from"}``:

- ``id`` is the text whose SHA-256 is the key the entry's readings are sent
  under. It is fixed when the entry is made, so renaming the entity in Home
  Assistant changes nothing on the wire. Entries made from an existing setting
  use the entity name, which is what was sent before lists existed; later
  entries use Home Assistant's registry ID when it is known. ``None`` marks a
  stretch in which the room had no thermometer.
- ``entity_id`` is the entity's present name, used to read it.
- ``registry_id`` is Home Assistant's permanent ID for the entity, when known.
- ``from`` is an ISO time, or ``None`` on a first entry: from the beginning.

Everything here is pure; the app persists the lists and decides when to call.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256

BEGINNING = datetime(1, 1, 1, tzinfo=timezone.utc)
# What a stretch with no thermometer is replayed from: a name no entity has.
NO_THERMOMETER = "sensor.shs_no_room_thermometer"


def key_of(identity: str) -> str:
    return sha256(identity.encode()).hexdigest()


def _time(value):
    if value is None:
        return None
    at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _sound(entries) -> bool:
    if not isinstance(entries, list) or not entries:
        return False
    earlier = None
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            return False
        identity, since = entry.get("id"), entry.get("from")
        if identity is not None and (not isinstance(identity, str) or not identity or identity == "none"):
            return False
        if identity is not None and (not isinstance(entry.get("entity_id"), str) or not entry["entity_id"]):
            return False
        try:
            at = _time(since)
        except (TypeError, ValueError):
            return False
        if at is None and index:
            return False
        if at is not None and earlier is not None and at <= earlier:
            return False
        earlier = at if at is not None else earlier
    return True


def normalised(lists) -> dict:
    """Only the lists that are sound; anything else is as if the room had none."""
    return {room: deepcopy(entries) for room, entries in (lists or {}).items()
            if isinstance(room, str) and _sound(entries)}


def _same(entry, entity, registry_ids) -> bool:
    """Whether an entry is the instrument the setting names."""
    if entry.get("id") is None or entity is None:
        return entry.get("id") is None and entity is None
    registry = (registry_ids or {}).get(entity)
    if registry and entry.get("registry_id"):
        return registry == entry["registry_id"]
    return entry.get("entity_id") == entity


def _entry(entries, entity, registry_ids, since):
    if entity is None:
        return {"id": None, "from": since}
    registry = (registry_ids or {}).get(entity)
    # The same instrument back in the room keeps the key its readings had.
    for earlier in entries:
        if _same(earlier, entity, registry_ids):
            return {"id": earlier["id"], "entity_id": entity,
                    "registry_id": registry or earlier.get("registry_id"), "from": since}
    return {"id": registry or entity, "entity_id": entity, "registry_id": registry, "from": since}


def seeded(lists, probes, registry_ids=None) -> dict:
    """Give every room that has a thermometer and no list its present one, from the beginning.

    The entry keeps the entity name as its identity, so the key is the one the
    room's readings have always carried and nothing has to be sent again.
    """
    result = normalised(lists)
    for room, entity in (probes or {}).items():
        if room not in result and isinstance(entity, str) and entity:
            result[room] = [{"id": entity, "entity_id": entity,
                             "registry_id": (registry_ids or {}).get(entity), "from": None}]
    return result


def recorded(lists, probes, *, now, since=None, registry_ids=None) -> dict:
    """The lists after the settings name ``probes`` (room to entity) as the rooms' thermometers.

    A room whose setting names another instrument than its last entry gains an
    entry from ``since[room]`` when given and later than the last entry, else
    from ``now``. A room's first thermometer counts from the beginning unless a
    time is given. A cleared setting ends the last entry.
    """
    result = normalised(lists)
    since = since or {}
    for room in sorted(set(result) | set(probes or {})):
        entity = (probes or {}).get(room) or None
        entries = result.get(room)
        if entries is None:
            if entity is not None:
                first = _time(since.get(room))
                result[room] = [_entry([], entity, registry_ids, first.isoformat() if first else None)]
            continue
        last = entries[-1]
        if _same(last, entity, registry_ids):
            if entity is not None and (last.get("entity_id") != entity
                    or (registry_ids or {}).get(entity) not in (None, last.get("registry_id"))):
                last["entity_id"] = entity
                last["registry_id"] = (registry_ids or {}).get(entity) or last.get("registry_id")
            continue
        at, floor = _time(since.get(room)) or now, _time(last.get("from"))
        if floor is not None and at <= floor:
            at = max(now, floor + timedelta(seconds=1))
        entries.append(_entry(entries, entity, registry_ids, at.astimezone(timezone.utc).isoformat()))
    return result


def renamed(lists, entities_by_registry) -> tuple[dict, dict]:
    """Follow Home Assistant's renames: entries whose registry ID now has another entity name.

    Returns the lists and ``{old name: new name}`` for the settings to rewrite.
    """
    result, changes = normalised(lists), {}
    for entries in result.values():
        for entry in entries:
            registry = entry.get("registry_id")
            name = (entities_by_registry or {}).get(registry) if registry else None
            if name and entry.get("entity_id") and name != entry["entity_id"]:
                changes[entry["entity_id"]] = name
                entry["entity_id"] = name
    return result, changes


def identified(lists, registry_ids) -> dict:
    """Give entries made before registry IDs were known the ID of the entity they name."""
    result = normalised(lists)
    for entries in result.values():
        for entry in entries:
            if entry.get("id") is not None and not entry.get("registry_id"):
                entry["registry_id"] = (registry_ids or {}).get(entry.get("entity_id"))
    return result


def redated(lists, room, index, since) -> dict:
    """Give one entry another start. It must stay between its neighbours; a first entry may be undated."""
    result = normalised(lists)
    entries = result.get(room)
    if entries is None or not 0 <= index < len(entries):
        raise ValueError("That thermometer is no longer in the room's list")
    at = _time(since)
    if at is None and index:
        raise ValueError("Only the room's first thermometer can count from the beginning")
    before = _time(entries[index - 1].get("from")) if index else None
    after = _time(entries[index + 1].get("from")) if index + 1 < len(entries) else None
    if at is not None and ((before is not None and at <= before) or (after is not None and at >= after)):
        raise ValueError("The date must fall between the thermometers before and after it")
    entries[index]["from"] = at.isoformat() if at else None
    return result


def removed(lists, room, index) -> dict:
    """Take one earlier entry out; the entry before it runs on. The present thermometer is a setting, not an entry to remove."""
    result = normalised(lists)
    entries = result.get(room)
    if entries is None or not 0 <= index < len(entries) - 1:
        raise ValueError("Only an earlier thermometer can be removed from the room's list")
    entries.pop(index)
    if index == 0:
        entries[0]["from"] = None
    # Two stretches of the same instrument left side by side are one stretch.
    merged = [entries[0]]
    for entry in entries[1:]:
        if entry.get("id") == merged[-1].get("id"):
            merged[-1] = {**entry, "from": merged[-1].get("from")}
        else:
            merged.append(entry)
    result[room] = merged
    return result


def present_key(lists, room, entity) -> str:
    """The key the room's readings carry now: the last entry's, when it is the setting's entity."""
    entries = normalised(lists).get(room)
    if entries and entries[-1].get("id") is not None and entries[-1].get("entity_id") == entity:
        return key_of(entries[-1]["id"])
    return key_of(entity)


def wire(lists, room, entity):
    """What the room catalogue carries: ``[{"id", "from"}]``, or ``None`` when the list does not end in the setting."""
    entries = normalised(lists).get(room)
    if not entries:
        return None
    last = entries[-1]
    if (last.get("id") is None) != (entity is None) or (entity is not None and last.get("entity_id") != entity):
        return None
    return [{"id": entry.get("id"), "from": entry.get("from")} for entry in entries]


def assignments(lists, targets) -> list[dict]:
    """Every earlier stretch as a dated assignment, in the form the history replay reads.

    ``targets`` maps a room to ``(present entity, present key, meters)``. A
    room whose list does not end in its present entity yields nothing. The
    time before a dated first entry is a stretch with no thermometer.
    """
    rows = []
    for room, (entity, target, meters) in sorted((targets or {}).items()):
        entries = normalised(lists).get(room)
        if not entries or entries[-1].get("entity_id") != entity or key_of(entries[-1]["id"]) != target:
            continue
        spans = [(entry, _time(entry.get("from")) or BEGINNING, _time(later.get("from")))
                 for entry, later in zip(entries, entries[1:])]
        first = _time(entries[0].get("from"))
        if first is not None:
            spans.insert(0, ({"id": None}, BEGINNING, first))
        for entry, start, end in spans:
            if end <= start:
                continue
            vacant = entry.get("id") is None
            rows.append({"room_key": room, "target_source_key": target, "target_device_statistics": dict(meters),
                "observed_source_key": key_of("none" if vacant else entry["id"]),
                "observed_temperature_entity_id": NO_THERMOMETER if vacant else entry["entity_id"],
                "observed_device_statistics": dict(meters), "observed_device_power_statistics": {},
                "heater_energy_limits_w": {}, "valid_from": start.isoformat(), "valid_to": end.isoformat(),
                "thermometer_only": True})
    return rows


def timeline(lists, keys) -> dict:
    """Per room, which key's readings count from when: ``[[from or None, key or None], ...]``.

    ``keys`` maps each room that has a thermometer now to its present key. A
    room without a sound list ending in that key has had it from the beginning.
    """
    result = {}
    for room, target in sorted((keys or {}).items()):
        entries = normalised(lists).get(room)
        if entries and entries[-1].get("id") is not None and key_of(entries[-1]["id"]) == target:
            result[room] = [[entry.get("from"), None if entry.get("id") is None else key_of(entry["id"])] for entry in entries]
        else:
            result[room] = [[None, target]]
    return result


def changed_from(before, after):
    """The earliest reading time at which two timelines make another thermometer count.

    ``None`` when they differ from the beginning or cannot be compared, and
    ``datetime.max`` (UTC) when they do not differ at all.
    """
    never = datetime.max.replace(tzinfo=timezone.utc)
    if not isinstance(before, dict) or not isinstance(after, dict) or set(before) != set(after):
        return None
    earliest = never
    try:
        for room in before:
            def steps(entries):
                return [(_time(since) or BEGINNING, key) for since, key in entries]
            old, new = steps(before[room]), steps(after[room])
            def at(entries, moment):
                current = None
                for since, key in entries:
                    if since <= moment:
                        current = key
                return current
            for moment in sorted({since for since, _ in old + new} | {BEGINNING}):
                if at(old, moment) != at(new, moment):
                    if moment <= BEGINNING:
                        return None
                    earliest = min(earliest, moment)
                    break
    except (TypeError, ValueError):
        return None
    return earliest


# A room's further thermometers: sources beside its own sensor (room_thermometer_group).
# ``{room: [{"entity_id", "registry_id", "from", "until"}]}``. ``from`` is the time
# the source counts from, always set: a sensor added to a room may have been
# somewhere else before. ``until`` is set when it is taken out; what it read
# while it was in the room still counts for that time.

def _further_sound(entries) -> bool:
    if not isinstance(entries, list):
        return False
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("entity_id"), str) or not entry["entity_id"]:
            return False
        try:
            since, until = _time(entry.get("from")), _time(entry.get("until"))
        except (TypeError, ValueError):
            return False
        if since is None or (until is not None and until <= since):
            return False
    return True


def further_normalised(more) -> dict:
    return {room: deepcopy(entries) for room, entries in (more or {}).items()
            if isinstance(room, str) and entries and _further_sound(entries)}


def _further_same(entry, entity, registry_ids) -> bool:
    registry = (registry_ids or {}).get(entity)
    if registry and entry.get("registry_id"):
        return registry == entry["registry_id"]
    return entry.get("entity_id") == entity


def further_added(more, room, entity, *, now, since=None, registry_ids=None) -> dict:
    """Add a source to a room, counting from ``since`` when given and not later than now, else from now."""
    result = further_normalised(more)
    entries = result.setdefault(room, [])
    if any(entry.get("until") is None and _further_same(entry, entity, registry_ids) for entry in entries):
        raise ValueError("That thermometer is already one of this room's")
    at = _time(since)
    at = now if at is None or at > now else at
    # A source cannot count twice for the same time.
    for entry in entries:
        ended = _time(entry.get("until"))
        if _further_same(entry, entity, registry_ids) and ended is not None and ended > at:
            at = ended
    entries.append({"entity_id": entity, "registry_id": (registry_ids or {}).get(entity),
                    "from": at.astimezone(timezone.utc).isoformat(), "until": None})
    return result


def _further_present(entries, index):
    present = [position for position, entry in enumerate(entries) if entry.get("until") is None]
    if not 0 <= index < len(present):
        raise ValueError("That thermometer is no longer one of this room's")
    return present[index]


def further_removed(more, room, index, *, now) -> dict:
    """Take the room's ``index``-th present source out from now. One that never counted leaves no trace."""
    result = further_normalised(more)
    entries = result.get(room) or []
    position = _further_present(entries, index)
    if _time(entries[position]["from"]) >= now:
        entries.pop(position)
    else:
        entries[position]["until"] = now.astimezone(timezone.utc).isoformat()
    if not entries:
        result.pop(room, None)
    return result


def further_redated(more, room, index, since, *, now) -> dict:
    """Give the room's ``index``-th present source another start, not later than now."""
    result = further_normalised(more)
    entries = result.get(room) or []
    position = _further_present(entries, index)
    at = _time(since)
    if at is None or at > now:
        raise ValueError("Give the time the thermometer was put in this room")
    entry = entries[position]
    for other in entries:
        ended = _time(other.get("until"))
        if other is not entry and ended is not None and ended > at and (
                other.get("entity_id") == entry["entity_id"]
                or (other.get("registry_id") and other.get("registry_id") == entry.get("registry_id"))):
            raise ValueError("The thermometer was already one of this room's until after that time")
    entry["from"] = at.isoformat()
    return result


def further_renamed(more, entities_by_registry, registry_ids=None) -> dict:
    """Follow Home Assistant's renames, and give entries made before registry IDs were known theirs."""
    result = further_normalised(more)
    for entries in result.values():
        for entry in entries:
            if not entry.get("registry_id"):
                entry["registry_id"] = (registry_ids or {}).get(entry["entity_id"])
            name = (entities_by_registry or {}).get(entry.get("registry_id")) if entry.get("registry_id") else None
            if name:
                entry["entity_id"] = name
    return result


def further_present(more, room) -> list[dict]:
    return [entry for entry in further_normalised(more).get(room, []) if entry.get("until") is None]


def further_timeline(more) -> dict:
    """Per room, which further sources count from when to when: ``[[from, until, identity], ...]``."""
    return {room: sorted(([entry["from"], entry.get("until"), entry.get("registry_id") or entry["entity_id"]]
                          for entry in entries), key=lambda row: (row[0], row[2]))
            for room, entries in sorted(further_normalised(more).items())}


def further_changed_from(before, after):
    """The earliest reading time at which two timelines make another set of sources count.

    ``None`` when they cannot be compared and ``datetime.max`` (UTC) when they
    do not differ. A source taken out now changes nothing before now; one
    added, removed outright or given another start changes its room from the
    earlier of the times involved.
    """
    never = datetime.max.replace(tzinfo=timezone.utc)
    if not isinstance(before, dict) or not isinstance(after, dict):
        return None
    earliest = never
    try:
        for room in set(before) | set(after):
            old = {(since, identity): until for since, until, identity in before.get(room, [])}
            new = {(since, identity): until for since, until, identity in after.get(room, [])}
            for key in set(old) | set(new):
                if key in old and key in new:
                    if old[key] != new[key]:
                        ends = [_time(value) for value in (old[key], new[key]) if value is not None]
                        earliest = min(earliest, *ends)
                else:
                    earliest = min(earliest, _time(key[0]))
    except (TypeError, ValueError):
        return None
    return earliest
