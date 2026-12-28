"""Shared field descriptions: rendering and writes use the same definitions."""
from __future__ import annotations
from typing import Any
from . import const as shs_const
from .device_controls import CONTROL_TYPES, is_room_thermal_control, planning_path

LABELS = {
    "monitoring": "Monitoring", "planning": "Planning", "control_verification": "Control verification",
    "controlling": "Controlling", "verified": "Verification logged",
    "switch_schedule": "On/off schedule", "setpoint": "Setpoint",
    "permit_inhibit": "Permit/inhibit", "variable_power": "Variable power",
    "current_limit": "Charges at a chosen current", "fixed_full_load": "Fixed full load",
    "variable_full_load": "Variable full load", "duty_cycle": "Thermostat / duty cycle",
    "inverter": "Inverter load", "ready": "Ready", "invalid": "Needs attention",
    "not_configured": "Not set up", "unavailable": "Unavailable", "disabled": "Off",
    "expired": "Expired", "advisory_only": "Advice only", "incomplete": "Waiting for inputs",
    "infeasible": "No workable schedule", "warning": "Needs attention", "error": "Needs attention",
    "fault": "Needs attention", "overridden": "Manual control", "manual": "Override", "unsupported": "Not supported",
    "commanded": "Target confirmed", "idle": "Waiting", "active": "Operating",
    "synchronised": "Up to date", "base_load": "Excluded", "controllable": "Included",
    "heating": "Heating", "cooling": "Cooling", "hot_water": "Hot water",
    "pool_heating": "Pool", "ev_charging": "Vehicle", "household": "Household",
    "property_energy": "Other equipment", "battery": "House battery", "pool": "Pool", "ev": "Vehicle",
    "not_requested": "Not needed", "waiting_for_history": "Collecting history",
    "observations_published": "Readings received", "device_mappings_required": "Device setup needed",
    "outdoor_sources_required": "Outdoor readings needed", "loaded": "Connected",
    "live": "Planning on", "configured": "Configured", "missing": "Missing",
    "baseline": "Own settings restored", "stopped": "Stopped", "limited": "At an operating limit",
    "scheduled": "Following the schedule", "confirmed": "Measured power confirmed", "pending": "Waiting to resume",
}


def _field(
    key: str,
    label: str,
    kind: str,
    *,
    help_text: str = "",
    domains: tuple[str, ...] = (),
    required: bool = False,
    choices: tuple[tuple[str, str], ...] = (),
    unit: str | None = None,
    step: float | None = None,
    minimum: float | None = None,
    maximum: float | None = None,
    scale: float | None = None,
) -> dict[str, Any]:
    """Describe one field for the deliberately generic panel renderer."""
    result: dict[str, Any] = {
        "key": key,
        "label": label,
        "kind": kind,
        "help": help_text,
        "required": required,
    }
    if kind == "quantity" and not help_text:
        result["help"] = f"Choose a sensor, or enter a fixed value in {unit}. Sensor readings are converted using their reported units."
    if domains:
        result["domains"] = list(domains)
    if choices:
        result["choices"] = [
            {"value": value, "label": choice_label}
            for value, choice_label in choices
        ]
    if unit is not None:
        result["unit"] = unit
    if step is not None:
        result["step"] = step
    if minimum is not None:
        result["minimum"] = minimum
    if maximum is not None:
        result["maximum"] = maximum
    if scale is not None:
        result["scale"] = scale
    return result


POWER_FIELD = _field(
    "power",
    "Power",
    "power",
    help_text="Choose a power sensor. SHS uses its recorded peak for house capacity checks. You can also enter electrical watts directly.",
)

def _temperature_field(*, required: bool) -> dict[str, Any]:
    """Describe a mandatory setpoint source or optional room upgrade."""
    return _field(
        "temperature_entity_id",
        "Room temperature",
        "entity",
        domains=("sensor", "climate"),
        required=required,
        help_text=(
            "The measured temperature used to learn how this zone responds. Room heaters share this source; changing it updates every heater in the room."
            if required
            else "Optional. Add this to include an existing on/off control in room comfort planning; its saved schedule remains valid without it."
        ),
    )


TEMPERATURE_FIELD = _temperature_field(required=True)
OPTIONAL_TEMPERATURE_FIELD = _temperature_field(required=False)


def _number_control_fields() -> tuple[dict[str, Any], ...]:
    """Describe the shared variable-power number-entity contract."""
    return (
        _field(
            "control_entity_id",
            "Power or current control",
            "entity",
            domains=("number", "input_number"),
            required=True,
        ),
        _field(
            "minimum_value",
            "Minimum value",
            "number",
            minimum=0,
            step=0.1,
            required=True,
            help_text="Automatically proposed from Home Assistant when available. A saved value takes precedence.",
        ),
        _field(
            "maximum_value",
            "Maximum value",
            "number",
            minimum=0.1,
            step=0.1,
            required=True,
            help_text="Automatically proposed from Home Assistant when available. A saved value takes precedence.",
        ),
        POWER_FIELD,
    )


ACTUATOR_FIELD = {
    **_field(
        "actuator_entity_ids", "Control entity", "entities",
        domains=("switch", "climate", "input_boolean"), required=True,
        help_text="Choose one entity. To operate multiple devices together, create a single control entity in Home Assistant.",
    ),
    "max_items": 1,
}


CONTROL_FIELDS: dict[str, tuple[dict[str, Any], ...]] = {
    "setpoint": (
        TEMPERATURE_FIELD,
        _field(
            "setpoint_entity_id",
            "Temperature target",
            "entity",
            domains=("number", "input_number", "climate"),
            help_text="Use this when one entity contains the current target temperature.",
        ),
        ACTUATOR_FIELD,
        POWER_FIELD,
        _field(
            "permit_entity_id",
            "Heating permission",
            "entity",
            domains=("switch", "input_boolean"),
            help_text="Optional. A machine that decides its own duty can be permitted or withheld instead of being given a temperature.",
        ),
        _field(
            "mode_entity_id",
            "Demand or operating mode",
            "entity",
            domains=("select", "input_select", "climate", "water_heater"),
            help_text="Optional. For equipment whose demand is chosen from named modes rather than a number.",
        ),
        _field(
            "offset_entity_id",
            "Bounded offset",
            "entity",
            domains=("number", "input_number"),
            help_text="Optional. Nudges the machine's own curve instead of overriding it. Both bounds are required with it.",
        ),
        _field(
            "offset_minimum",
            "Minimum offset",
            "number",
            step=0.1,
            help_text="The most this may lower the machine's own target.",
        ),
        _field(
            "offset_maximum",
            "Maximum offset",
            "number",
            step=0.1,
            help_text="The most this may raise it. Requests are clamped here, never beyond.",
        ),
    ),
    "permit_inhibit": (
        ACTUATOR_FIELD,
        POWER_FIELD,
    ),
    "switch_schedule": (
        ACTUATOR_FIELD,
        POWER_FIELD,
    ),
    "variable_power": _number_control_fields(),
}


EXECUTION_FIELDS = (
    _field("control_override_entity", "Manual override", "entity", domains=("input_boolean", "binary_sensor")),
)
for kind in ("setpoint", "switch_schedule", "permit_inhibit"):
    CONTROL_FIELDS[kind] += EXECUTION_FIELDS


# Entities a planning path reads but never writes.
#
# An observation is not a control: it earns its place on the card because the
# model needs it, not because anything commands it. Keeping them in their own
# table is what stops the next one being added as another identity check.
POOL_POWER_SETTING_FIELD = _field(
    "power_setting_entity_id",
    "Power setting",
    "entity",
    domains=("number", "input_number", "sensor"),
    help_text=(
        "Optional. This device's own power setting, such as a heat pump's target "
        "output or a pump's capacity. SHS only reads this, to learn the device's "
        "draw and the pool's efficiency at each setting. Nothing writes to it, and "
        "the plan does not choose it."
    ),
)

HEAT_METER_FIELD = _field(
    "heat_energy_entity_id",
    "Heat output meter",
    "entity",
    domains=("sensor",),
    help_text=(
        "Optional. A meter of the heat this device delivers, such as a heat pump's "
        "own produced-heat counter, in kWh. SHS only reads this, to learn the "
        "device's efficiency at each power setting."
    ),
)

OBSERVATION_FIELDS: dict[str, tuple[dict[str, Any], ...]] = {
    "pool": (POOL_POWER_SETTING_FIELD, HEAT_METER_FIELD),
}

# Observations a variable-power device carries on any path that can deliver
# heat. Its power or current control is already its setting; a pool device names
# one above, because the pool drives it as a relay. A car charger delivers no
# heat, so its card is unchanged and only its current is observed.
METHOD_OBSERVATION_FIELDS: dict[str, tuple[dict[str, Any], ...]] = {
    "variable_power": (HEAT_METER_FIELD,),
}
METHOD_OBSERVATION_EXCLUDED_PATHS = frozenset({"ev"})

# What a path's own executor runs, whatever method the website shows.
#
# `execute_pool` commands one relay, and it always has. A pool heater the
# website calls a setpoint has been driven that way for as long as there has
# been a pool; that substitution used to be forged inside `mapping_report`,
# which rewrote `control_type` and relabelled the report afterwards. Stating it
# once, per path rather than per pairing, means the card, the persisted keys,
# the entity checks and the executor all read the same answer — and a method
# added to the website later cannot quietly arrive without one.
PATH_CONTRACT: dict[str, str] = {
    "pool": "switch_schedule",
}

# The domains each path's executor can actually command. The pool writes one
# relay, so offering it a thermostat would promise something no code performs.
PATH_ACTUATOR_DOMAINS: dict[str, list[str]] = {
    "pool": ["switch", "input_boolean"],
}

# Path-specific fields. Shared execution settings are appended after filtering.
PATH_CONTRACT_KEYS: dict[str, frozenset[str]] = {
    "pool": frozenset({"actuator_entity_ids", "power"}),
}


def local_contract(control_type: str, path: str | None) -> str:
    """The contract the local executor runs for this pairing."""
    return PATH_CONTRACT.get(path or "", control_type)


def planning_path_of(device: dict[str, Any]) -> str | None:
    """The planning service this card is being drawn for.

    Read, never re-derived. Callers set `planning_system` from
    `device_planning_path`, which is the single routing authority, and `system`
    is that same answer already resolved for the system cards.
    """
    for key in ("planning_system", "system"):
        value = device.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def control_fields(
    control_type: str, path: str | None, category: str = "",
) -> tuple[dict[str, Any], ...]:
    """Every field one card shows, from the contract rather than the identity."""
    contract = local_contract(control_type, path)
    if contract not in CONTROL_FIELDS:
        return ()
    fields = CONTROL_FIELDS[contract]
    domains = PATH_ACTUATOR_DOMAINS.get(path or "")
    if domains:
        fields = tuple(
            {**field, "domains": list(domains)}
            if field["key"] == "actuator_entity_ids" else field
            for field in fields
        )
    kept = PATH_CONTRACT_KEYS.get(path or "")
    if kept is not None:
        fields = tuple(field for field in fields if field["key"] in kept)
    elif is_room_thermal_control(contract, category) and contract != "setpoint":
        fields = (OPTIONAL_TEMPERATURE_FIELD, *fields)
    fields = (*fields, *OBSERVATION_FIELDS.get(path or "", ()))
    if path not in METHOD_OBSERVATION_EXCLUDED_PATHS:
        fields = (*fields, *(field for field in METHOD_OBSERVATION_FIELDS.get(control_type, ())
                             if field["key"] not in {existing["key"] for existing in fields}))
    primary = {"actuator_entity_ids": 0, "control_entity_id": 0, "power": 1}
    return tuple(sorted(fields, key=lambda field: primary.get(field["key"], 2)))


def mapping_keys(control_type: str) -> set[str]:
    """Every key this method may persist, on any path it can be routed to.

    Derived from the same catalogue the card renders, so a field cannot exist on
    a card and be rejected on save — the drift that kept the pool's own settings
    out of `MAPPING_KEYS` and forced a second hardcoded allowlist in migration.
    """
    return {"control_type", shs_const.ROOM_AREA_FIELD} | {
        field["key"]
        for path in (None, *OBSERVATION_FIELDS, *PATH_ACTUATOR_DOMAINS, "room")
        for field in control_fields(control_type, path)
    }


def _control_fields(device: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    """Return the control contract, adding room inputs to on/off heaters."""
    return control_fields(
        str(device.get("control_type") or ""),
        planning_path_of(device),
        str(device.get("category") or ""),
    )


def device_field_catalog() -> dict[str, Any]:
    """Compile selector rows from the same catalog and route used by device saves."""
    fields = []
    rows = {}
    for category in shs_const.DEVICE_CATEGORIES:
        for method in ("", *CONTROL_TYPES):
            path = planning_path(method, category)
            promoted = {"room": "power", "pool": "power_setting_entity_id"}.get(path)
            if path == "room" and method != "setpoint":
                promoted = None
            indexes = []
            for field in control_fields(method, path, category):
                descriptor = {**field}
                if field["key"] == promoted:
                    descriptor["show_for_load"] = "inverter"
                if descriptor not in fields:
                    fields.append(descriptor)
                indexes.append(fields.index(descriptor))
            rows[f"{category}:{method}"] = {"fields": indexes, "path": path}
    return {"fields": fields, "rows": rows}


def section_fields(section: dict[str, Any]) -> list[dict[str, Any]]:
    """Every field a section persists, its own switch included.

    A section's `toggle` is deliberately not in `fields`: it states whether the
    equipment is here at all, so it belongs beside the title rather than among
    the settings it governs, and keeping it out of `fields` is what stops any
    renderer drawing it as one. It still has to be validated and saved like
    anything else, which is what this is for.
    """
    toggle = section.get("toggle")
    return [*([toggle] if toggle else []), *section["fields"]]


def _configuration_sections(*, battery_control_required=False, house_control_required=False) -> list[dict[str, Any]]:
    """Return the editable non-device configuration grouped for the panel."""
    c = shs_const
    category_labels = (
        ("grid_import", "Grid import"),
        ("grid_export", "Grid export"),
        ("solar_production", "Solar production"),
        ("total_consumption", "Whole-home consumption"),
        ("battery_charge", "Battery charge energy"),
        ("battery_discharge", "Battery discharge energy"),
        ("heating", "Heating energy"),
        ("hot_water", "Hot-water energy"),
        ("cooling", "Cooling energy"),
        ("property_energy", "Property energy"),
        ("pool_heating", "Pool-heating energy"),
        ("ev_charging", "EV-charging energy"),
        ("household", "Household energy"),
    )
    return [
        {"id": "sharing", "tab": "energy", "title": "Device readings", "fields": [
            _field("excluded_device_readings", "Devices whose individual readings are not shared", "entities", domains=("sensor",))]},
        {
            "id": "metering",
            "tab": "energy",
            "title": "Energy Dashboard meters",
            "description": "Every listed sensor is summed into its category. A category with shared Energy Dashboard devices takes its quarter-hour readings from those devices instead, so one load is never counted twice.",
            "fields": [
                _field(
                    f"{c.OPT_PREFIX_ENTITIES}{category}",
                    label,
                    "entities",
                    domains=("sensor",),
                )
                for category, label in category_labels
            ],
        },
        {
            "id": "prices_forecasts",
            "tab": "energy",
            "title": "Solar and electrical measurements",
            "description": "Supplier and price area are configured on the Smart Home Solutions website; prices are fetched and calculated by the service.",
            "fields": [
                _field(c.OPT_PV_FORECAST_ENTITIES, "Solar forecast", "entities", domains=("sensor",)),
                _field("house_consumption_power_entity", "Instantaneous house consumption", "entity", domains=("sensor",), required=battery_control_required or house_control_required,
                       help_text="Gross appliance power before solar, excluding battery charging. Use a W or kW measurement at the household AC boundary."),
                _field("solar_production_power_entity", "Instantaneous solar production", "entity", domains=("sensor",), required=battery_control_required,
                       help_text="Reported plant solar power. The battery adapter accounts for conversion; energy counters and forecasts cannot authorize current supply."),
                _field("grid_power_entity", "Signed grid power", "entity", domains=("sensor",), required=battery_control_required,
                       help_text="Instantaneous W or kW: positive importing, negative exporting. Used for battery control and measured conversion losses."),
                _field(c.OPT_GRID_EXPORT_POWER_ENTITY, "Instantaneous grid-export power", "entity", domains=("sensor",)),
            ],
        },
        {
            "id": "notifications",
            "tab": "notifications",
            "title": "Notifications",
            "fields": [
                # The phones that get each kind of notice: notify_phones_<kind> (docs/notifications.md).
                _field("notify_phones_heat_pump_protection", "Heat pump protection", "entities", domains=("notify",),
                       help_text="Sent when SHS stops starting a heat pump because it was started too often in a short time, which can wear it out. It says which heat pump, and when SHS will try again. It always appears in Home Assistant too."),
                _field("notify_phones_car_plug", "Plug in the car", "entities", domains=("notify",),
                       help_text="Sent about an hour before SHS plans to charge the car, if the car is at home and not plugged in. If that would be during the night, it is sent at 22:30 the evening before. Never sent between 23:00 and 07:00, or in vacation mode."),
                _field("notify_phones_planning_failed", "Planning has stopped", "entities", domains=("notify",),
                       help_text="Sent as soon as the server fails to create a plan, at any hour, or when no new plan has arrived for 26 hours. It says why, and how long the current plan lasts. Sent once, and not again until SHS has had a new plan."),
            ],
        },
        {
            "id": "thermal_sources",
            "tab": "energy",
            "title": "Shared outdoor conditions",
            "description": "Shared outdoor readings help predict heating needs. Room temperature sources are set up with their devices.",
            "fields": [
                _field(c.OPT_OUTDOOR_TEMPERATURE_ENTITY, "Measured outdoor temperature", "entity", domains=("sensor",)),
                _field(c.OPT_WEATHER_FORECAST_ENTITY, "Outdoor weather forecast", "entity", domains=("weather",)),
            ],
        },
        {
            "id": "house_battery",
            "tab": "devices",
            "title": "House battery",
            "description": "Battery readings, operating limits and controls.",
            "toggle": _field(
                c.OPT_BATTERY_ENABLED,
                "This home has a house battery",
                "toggle",
                help_text=(
                    "Switched off, so no battery is planned, charged or "
                    "discharged. Metering is unaffected."
                ),
            ),
            "fields": [
                _field(c.OPT_BATTERY_SOC_ENTITY, "Battery state of charge", "entity", domains=("sensor",)),
                _field(c.OPT_BATTERY_CAPACITY_KWH, "Rated energy capacity", "quantity", unit="kWh", minimum=0.1, step=0.1),
                _field(c.OPT_BATTERY_CHARGE_MAX_W, "Maximum charge power", "quantity", unit="W", minimum=1, step=1),
                _field(c.OPT_BATTERY_DISCHARGE_MAX_W, "Maximum discharge power", "quantity", unit="W", minimum=1, step=1),
                _field(c.OPT_BATTERY_MIN_SOC, "Minimum charge", "quantity", unit="%", minimum=0, maximum=100, step=1, scale=100),
                _field(c.OPT_BATTERY_TARGET_SOC, "Preferred charge at the end of the plan", "number", unit="%", minimum=0, maximum=100, step=1, scale=100),
                _field(c.OPT_BATTERY_TARGET_IS_HARD, "Require the preferred end charge", "toggle"),
                _field(c.OPT_BATTERY_CHARGE_EFFICIENCY, "Charge efficiency", "number", unit="%", minimum=1, maximum=100, step=1, scale=100),
                _field(c.OPT_BATTERY_DISCHARGE_EFFICIENCY, "Discharge efficiency", "number", unit="%", minimum=1, maximum=100, step=1, scale=100),
                _field(c.OPT_BATTERY_EXPORT_RESERVE_SOC, "Charge reserved before exporting", "number", unit="%", minimum=0, maximum=100, step=1, scale=100),
                _field(c.OPT_BATTERY_EXPORT_MIN_PRICE, "Minimum export price", "number", unit="SEK/kWh", minimum=0, step=0.01),
            ],
        },
        {
            "id": "battery_control",
            "tab": "devices",
            "title": "Battery control",
            "description": (
                "Battery command mappings and limits. Choose the device mode "
                "after reviewing its setup and verification evidence."
            ),
            "fields": [
                _field(
                    c.OPT_BATTERY_MODE_ENTITY,
                    "Control mode",
                    "entity",
                    domains=("select", "input_select"),
                    help_text="The entity that selects charging, discharging or holding.",
                ),
                _field(
                    c.OPT_BATTERY_MODE_CHARGE,
                    "Charging mode",
                    "battery_mode",
                    help_text="Choose an option reported by the selected control-mode entity.",
                ),
                _field(c.OPT_BATTERY_MODE_DISCHARGE, "Discharging mode", "battery_mode", help_text="Used for planned battery export. Supplying the house uses the baseline mode."),
                _field(c.OPT_BATTERY_MODE_IDLE, "Hold mode", "battery_mode"),
                _field(c.OPT_BATTERY_MODE_BASELINE, "Baseline mode", "battery_mode", help_text="Restored on disable, expiry, fault and startup. Sigenergy uses Maximum Self Consumption."),
                _field(c.OPT_BATTERY_CHARGE_LIMIT_ENTITY, "Charge power limit", "entity", domains=("number",), help_text="Non-negative charge ceiling. Units come from the selected entity."),
                _field(c.OPT_BATTERY_DISCHARGE_LIMIT_ENTITY, "Discharge power limit", "entity", domains=("number",), help_text="Non-negative discharge ceiling. Units come from the selected entity."),
                _field(c.OPT_BATTERY_CHARGING_ENTITY, "Battery charging sensor", "entity", domains=("binary_sensor",), help_text="Reports on when the battery is charging."),
                _field(c.OPT_BATTERY_DISCHARGING_ENTITY, "Battery discharging sensor", "entity", domains=("binary_sensor",), help_text="Reports on when the battery is discharging."),
                _field(
                    c.OPT_BATTERY_POWER_MEASUREMENT_ENTITY,
                    "Measured battery power",
                    "entity",
                    domains=("sensor",),
                    help_text="Signed battery-terminal power: positive charging, negative discharging. Used for physical confirmation and conversion-loss measurements.",
                ),
            ],
        },
        {
            "id": "scheduled_control",
            "tab": "devices",
            "title": "EV and pool control",
            "description": "Execute the current binding plan. Each device can be tested independently. Disable restores the settings captured before control; reactive adjustments are not included.",
            "fields": [
                _field(c.OPT_EV_CHARGE_SWITCH_ENTITY, "EV charging start/stop switch", "entity", domains=("switch", "input_boolean"), required=True, help_text="Required for execution. Off slots stop charging without writing a current below the charger's minimum."),
                *[_field(f"{device}_control_override_entity", f"{label} manual override", "entity", domains=("input_boolean", "binary_sensor", "switch"), help_text="On returns this device to its captured baseline and suspends planned commands.") for device, label in (("battery", "Battery"), ("ev", "EV"), ("pool", "Pool"))],
            ],
        },
        {
            "id": "electrical_limits",
            "tab": "devices",
            "title": "Electrical and horizon limits",
            "fields": [
                _field(c.OPT_GRID_EXPORT_LIMIT_W, "Grid export limit", "number", unit="W", minimum=1, step=1),
                _field(c.OPT_TERMINAL_SOC_MIN, "Minimum charge at the end of the plan", "number", unit="%", minimum=0, maximum=100, step=1, scale=100),
                _field(c.OPT_TERMINAL_ENERGY_VALUE, "Remaining battery value", "number", unit="SEK/kWh", minimum=0, step=0.01),
            ],
        },
        {
            "id": "pool",
            "tab": "devices",
            "title": "Pool",
            "description": (
                "Water temperature is what the planner schedules against, so an "
                "already-warm pool asks for nothing and a cloudy forecast can make "
                "heating it early worthwhile. Volume converts energy into degrees. "
                "The pool's heat loss and its heat pump's efficiency against air "
                "temperature are learned from measurement and never entered."
            ),
            "toggle": _field(
                c.OPT_POOL_ENABLED,
                "This home has a heated pool",
                "toggle",
                help_text=(
                    "Switched off, so no pool heating is planned. Metering is "
                    "unaffected."
                ),
            ),
            "fields": [
                _field(
                    c.OPT_POOL_WATER_TEMPERATURE_ENTITY,
                    "Pool water temperature",
                    "entity",
                    domains=("sensor",),
                ),
                _field(
                    c.OPT_POOL_VOLUME_M3,
                    "Pool volume",
                    "number",
                    unit="m³",
                    minimum=0.5,
                    step=0.5,
                ),
                _field(
                    c.OPT_POOL_START_TEMPERATURE_ENTITY,
                    "Heater start temperature",
                    "entity",
                    domains=("number", "input_number", "sensor"),
                    help_text=(
                        "The heat pump's own setting for the water temperature it "
                        "starts heating below. SHS only reads this, so the plan "
                        "matches what the heat pump will do. Nothing writes to it."
                    ),
                ),
                _field(
                    c.OPT_POOL_STOP_TEMPERATURE_ENTITY,
                    "Heater stop temperature",
                    "entity",
                    domains=("number", "input_number", "sensor"),
                    help_text=(
                        "The heat pump's own setting for the water temperature it "
                        "stops heating at. SHS only reads this. Nothing writes to it."
                    ),
                ),
            ],
        },
        {
            "id": "ev",
            "tab": "devices",
            "title": "Electric vehicle",
            "description": (
                "Vehicle state supplies the charging need, and the car's own charge "
                "limit caps it. The planner values ongoing range readiness "
                "over its rolling horizon. Charger current bounds "
                "and the optional charging-power sensor come from its Variable Power "
                "device card. The electrical model below converts those amps into "
                "watts, so it has to match the cable actually installed: a "
                "single-phase charger set to three phases is planned at three times "
                "the power it can deliver."
            ),
            "toggle": _field(
                c.OPT_EV_ENABLED,
                "This home charges an electric vehicle",
                "toggle",
                help_text=(
                    "Switched off, so no vehicle charging is planned. Metering "
                    "is unaffected."
                ),
            ),
            "fields": [
                _field(
                    c.OPT_EV_CONNECTED_ENTITY,
                    "Vehicle connected state",
                    "entity",
                ),
                _field(
                    c.OPT_EV_SOC_ENTITY,
                    "Vehicle battery charge",
                    "entity",
                    domains=("sensor",),
                ),
                _field(
                    c.OPT_EV_LOCATION_ENTITY,
                    "Vehicle location",
                    "entity",
                    domains=("device_tracker",),
                    help_text=(
                        "Optional. Arriving home restarts the 60-hour charge-readiness "
                        "clock; time away pauses it. When set, location controls this "
                        "clock instead of cable connection."
                    ),
                ),
                _field(
                    c.OPT_EV_TARGET_SOC_ENTITY,
                    "Vehicle charge limit",
                    "entity",
                    help_text=(
                        "The car's own charge limit, which it will refuse to "
                        "charge past. The planner treats it as a hard ceiling "
                        "on the vehicle store, so it never buys more range "
                        "than this allows. Range goals are configured on the website."
                    ),
                ),
                _field(
                    c.OPT_EV_CHARGE_EFFICIENCY,
                    "Charging efficiency",
                    "number",
                    step=0.01,
                    minimum=0.5,
                    maximum=1,
                    help_text=(
                        "Share of the energy drawn from the wall that reaches the "
                        "battery. Lowering it makes the planner buy more to deliver "
                        "the same range."
                    ),
                ),
                _field(
                    c.OPT_EV_KWH_PER_KM,
                    "Consumption",
                    "number",
                    unit="kWh/km",
                    step=0.005,
                    minimum=0.05,
                    maximum=1,
                    help_text=(
                        "What the car uses per kilometre. This converts state of "
                        "charge into range, which is the unit the planner values the "
                        "car in — so it is also what makes a winter kilometre worth "
                        "more than a summer one."
                    ),
                ),
                _field(
                    c.OPT_EV_ENERGY_REMAINING_ENTITY,
                    "Usable energy remaining",
                    "entity",
                    domains=("sensor",),
                    help_text=(
                        "Used with current SOC to derive usable battery capacity "
                        "automatically."
                    ),
                ),
            ],
        },
    ]


