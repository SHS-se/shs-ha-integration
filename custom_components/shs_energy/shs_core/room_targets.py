"""Published room requirements, independent of economic and native settings."""
from dataclasses import dataclass
from math import isfinite
from .heating_overrides import relay_heat


@dataclass(frozen=True)
class RoomTarget:
    room: str
    mode: str
    target_c: float
    floor_c: float


def room_target(plan, slot, room, device):
    """Resolve one reviewed member; a bad room never invalidates another room."""
    members = plan.get('room_members', {}) if isinstance(plan, dict) else {}
    targets = slot.get('room_targets', {}) if isinstance(slot, dict) else {}
    if not isinstance(members, dict) or not isinstance(targets, dict):
        raise ValueError('The published room targets are malformed; request a new plan')
    value = targets.get(room)
    owned = members.get(room)
    if not isinstance(owned, list) or not all(isinstance(key, str) for key in owned) or device not in owned:
        raise ValueError('The plan has no current target for this reviewed room; request a new plan')
    if (not isinstance(value, dict) or set(value) != {'mode', 'target_c'}
            or value['mode'] not in ('off', 'low-temp', 'high-temp')
            or type(value['target_c']) not in (int, float) or not isfinite(value['target_c'])):
        raise ValueError('The current room target is unavailable; request a new plan')
    controls = slot.get('room_control_targets', {})
    target = controls.get(room) if isinstance(controls, dict) else None
    if type(target) not in (int, float) or not isfinite(target) or target < value['target_c']:
        raise ValueError('The current room controller target is unavailable; request a new plan')
    return RoomTarget(room, value['mode'], float(target), float(value['target_c']))


def requested_heat(temperature, target, *, economic=False, floor=None, previous=False, curtailed=False):
    """Economic opportunities seek the finite goal; other members maintain the floor.

    An explicit override supplies only its replacement target (no floor).
    """
    threshold = target if economic or floor is None else floor
    return not curtailed and relay_heat(temperature, threshold, 'on' if previous else 'off') == 'on'


def current_room_temperature(reference, read, unit, group=None):
    """Resolve live readings using the existing group's learned offsets and consensus.

    Learned calibration travels from the app; readings are taken again at the
    physical boundary. Historical values never stand in for live observations.
    """
    from datetime import datetime
    from .heating_overrides import room_temperature
    from .room_thermometer_group import form_readings, DEFAULT_STEP_C, TOLERANCE_FLOOR_C
    sources = (group or {}).get('sources', {})
    if not sources:
        state = read(reference)
        if state is None:
            raise ValueError('The configured room thermometer is unavailable')
        return room_temperature(reference, state.state, state.attributes, unit)
    if group.get('reference') != reference:
        raise ValueError('The thermometer group is awaiting calibration for the selected room sensor')
    following, notes, steps, lagging = [], [], {}, []
    for entity, calibration in {reference: {}, **sources}.items():
        state = read(entity)
        if state is None or state.state in ('unknown', 'unavailable'):
            notes.append((entity, 'absent'))
            continue
        if entity != reference and (calibration.get('offset_c') is None or calibration.get('state') in ('learning', 'watching')):
            notes.append((entity, calibration.get('state', 'learning')))
            continue
        # A source diagnosed stuck remains excluded until its value changes.
        changed = getattr(state, 'last_changed', None)
        if calibration.get('state') == 'stuck' and (changed is None or changed <= datetime.fromisoformat(group['at'])):
            notes.append((entity, 'stuck'))
            continue
        try:
            value = room_temperature(entity, state.state, state.attributes, unit)
        except (TypeError, ValueError):
            notes.append((entity, 'absent'))
            continue
        steps[entity] = calibration.get('step_c')
        # A source found not to be following the room is set aside until its value changes.
        behind = calibration.get('state') == 'lagging' and (changed is None or changed <= datetime.fromisoformat(group['at']))
        (lagging if behind else following).append((entity, value - (calibration.get('offset_c', 0) if entity != reference else 0)))
    # Never the last source: with no other to form the value it is used as before.
    if following:
        notes.extend((entity, 'lagging') for entity, _ in lagging)
    else:
        following = lagging
    agreement = lambda entity: max(TOLERANCE_FLOOR_C, 3 * sources.get(entity, {}).get('spread_c', 0))
    resolved = form_readings(reference, following, steps, steps.get(reference) or DEFAULT_STEP_C, agreement, notes)
    if resolved.value is None:
        raise ValueError('The configured room thermometers cannot currently form a room temperature')
    return resolved.value
