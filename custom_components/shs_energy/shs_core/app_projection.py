"""Read-only app contract. No control, configuration or persistence mutations."""
from copy import deepcopy
from datetime import datetime
from urllib.parse import urlencode

PROTOCOL_VERSION = 2
SLOT_FIELDS = (
    "start", "duration_hours", "binding", "pv_w", "base_w", "load_w",
    "shadow_import_sek_per_kwh", "shadow_export_sek_per_kwh",
    "grid_import_w", "grid_export_w", "battery_charge_w", "battery_discharge_w",
    "battery_soc", "ev_soc", "ev_soc_from_charging", "import_cost_sek", "export_revenue_sek",
    "device_loads_w", "device_commands", "battery_command", "ev_w", "pool_w",
    "boiler_expected_w", "room_heating_w",
)


DRIVEN_MODES = {"control_verification", "controlling"}


def _instant(stamp):
    """A plan timestamp as epoch seconds, or None when it cannot be read."""
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value == value else None


def room_forecasts(plan, source):
    """The rooms the plan drives, as the website's controlledRooms selects them.

    Each room's forecast is its state at the end of a quarter, keyed by that
    quarter's start. A projection that cannot be read leaves the chart without
    rooms; it never withholds the schedule.
    """
    rooms, by_start = [], {}
    try:
        projection = source.get("thermal_projection") or {}
        scope = source.get("operating_scope") or plan.get("operating_scope") or {}
        modes, owners = scope.get("modes") or {}, scope.get("device_owners") or {}
        starts = [_instant(start) for start in projection.get("starts") or []]
        zones = list(projection.get("zones") or [])
    except (AttributeError, TypeError):
        return rooms, by_start
    for zone in zones:
        try:
            keys = [key for key in zone.get("device_keys") or [] if isinstance(key, str)]
            if not isinstance(zone.get("key"), str) or not any(
                    modes.get(owners.get(key, key)) in DRIVEN_MODES for key in keys):
                continue
            planned, comfort = list(zone.get("planned_temperature_c") or []), list(zone.get("comfort_min_c") or [])
        except (AttributeError, TypeError):
            continue  # One unreadable room leaves the other rooms intact.
        rooms.append({"key": zone["key"], "name": zone.get("name") or zone["key"], "device_keys": keys})
        for index, start in enumerate(starts):
            if start is None:
                continue
            at = by_start.setdefault(start, ({}, {}))
            at[0][zone["key"]] = _number(planned[index]) if index < len(planned) else None
            at[1][zone["key"]] = _number(comfort[index]) if index < len(comfort) else None
    return rooms, by_start


def schedule(plan, operation):
    """Keep household forecasts and execution forecasts explicitly separate."""
    if not plan or operation["state"] not in {"ready", "advisory_only"}:
        return None
    rooms = {}
    def series(source):
        found, by_start = room_forecasts(plan, source)
        for room in found:
            rooms.setdefault(room["key"], room)
        result = []
        for slot in source["plans"]["priority"]["slots"]:
            planned, comfort = by_start.get(_instant(slot.get("start")), ({}, {}))
            result.append({**{key: deepcopy(slot.get(key)) for key in SLOT_FIELDS},
                           "temperatures_c": {"pool": slot.get("pool_temperature_c")},
                           # A room with no forecast for an interval is a gap, never inferred.
                           "room_temperatures_c": {room["key"]: planned.get(room["key"]) for room in found},
                           "room_comfort_min_c": {room["key"]: comfort.get(room["key"]) for room in found}})
        return result
    # Adapt published temperatures to named series; the chart need not know
    # which device produced them. Missing forecasts stay missing, never inferred.
    pool = plan.get("pool")
    from_target = any(store.get("key") == "pool" and store.get("derivation") is not None
                      for store in plan.get("resolved_value_stores", []))
    stop = pool.get("stop_temperature_c") if pool else None
    temperatures = [{"key": "pool", "name": "Pool",
                     # The planner's pool stop is the owner's target + 2 °C,
                     # exactly as in the website's plannedPoolTarget projection.
                     "target_c": stop - 2 if from_target and stop is not None else None}]
    if not pool and not any(slot.get("pool_temperature_c") is not None
                            for slot in plan["plans"]["priority"]["slots"]):
        temperatures = []
    household = series(plan)
    execution = series(plan["execution_plan"]) if plan.get("execution_plan") else None
    return {
        **{key: plan.get(key) for key in ("plan_id", "issued_at", "valid_until", "binding_until", "timezone")},
        "temperatures": temperatures,
        "rooms": list(rooms.values()),
        "currency": "SEK",  # The current API contract explicitly uses *_sek fields.
        "household": household,
        "execution": execution,
        "devices": [{key: d.get(key) for key in ("key", "name", "category")}
                    for d in plan.get("device_models", [])],
    }


def attention_links(items, entry_id, base_url):
    """Carry every structured correction target to the app editor."""
    result = deepcopy(items)
    for item in result:
        if item.get('fix',{}).get('kind') == 'website':
            from .const import website_url
            item['fix']['url'] = website_url(base_url,item['fix'].get('path','/portal'))
        for field in item.get("fix", {}).get("fields", []):
            field["url"] = "#settings?" + urlencode({
                "config_entry": entry_id, "field": field["key"],
                "scope": field.get("scope", "configuration"),
                "device": field.get("device_key", ""),
            })
    return result
