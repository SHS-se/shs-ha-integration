"""Household cloud exchange, planning, history aggregation and tariff calculation."""

from __future__ import annotations

from .planning_warnings import merge_warnings, planning_warning

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import logging
from math import isfinite
from time import monotonic
from typing import Any
from uuid import uuid4

from .replan_listener import listen_for_replans
from . import execution_replan as execution_evidence
from .native_configuration import native_options
from .connection_health import ConnectionHealth, RetryBackoff
from .operational_attention import pipeline_issue
from .battery_live import BatteryLiveInputs
from .battery_conversion import CONVERSION_EVIDENCE_MS, Conversion
from .car_plug import observe_plug
from .car_readiness import location_readiness
from .durable_record import DurableRecord
from .operating_modes import device_mode, operating_mode_identity

from .household_ports import HouseholdPorts, RecordStore, HouseholdReadError, HouseholdRefreshError
from .configuration_schema import resolve_configuration

from .api import (
    ShsApiClient,
    ShsConnectionError,
    ShsApiError,
    ShsAuthError,
    ShsSubscriptionInactiveError,
)
from .configuration_values import resolve_battery_quantities
from .api_contract import ApiContractError, validate_server_contract
from .const import (
    BACKFILL_MAX_DAYS,
    CATEGORIES,
    CONFIGURABLE_CATEGORIES,
    DEFAULT_FORECAST_RESOLUTION_MINUTES,
    DOMAIN,
    ISSUE_MISSING_CUSTOMER_INPUT,
    ISSUE_DEVICE_CONTROL_MAPPING,
    ISSUE_DEGRADED_DEVICE,
    ISSUE_UNPLANNED_SERVICE,
    ISSUE_WARMING_DEVICE,
    ISSUE_BATTERY_CONTROL,
    ISSUE_POOL_CONTROL,
    ISSUE_OPTIMISATION_CONFIGURATION,
    ISSUE_OPTIMISATION_PLAN_REFUSED,
    ISSUE_SUBSCRIPTION_INACTIVE,
    MAX_ACTUAL_SLOTS_PER_PUSH,
    MAX_THERMAL_SLOTS_PER_PUSH,
    THERMAL_BACKFILL_HOURS,
    THERMAL_ROOM_HISTORY_HOURS,
    OPT_OUTDOOR_TEMPERATURE_ENTITY,
    OPT_WEATHER_FORECAST_ENTITY,
    OPT_FORECAST_RESOLUTION_MINUTES,
    OPT_CONFIGURATION_REVIEWED_AT,
    OPT_DEVICE_CONTROL_MAPPINGS,
    OPT_PREFIX_ENTITIES,
    OPT_PV_FORECAST_ENTITIES,
    OPT_BATTERY_ENABLED,
    OPT_BATTERY_SOC_ENTITY,
    OPT_EV_CONNECTED_ENTITY,
    OPT_EV_ENABLED,
    OPT_EV_SOC_ENTITY,
    OPT_EV_TARGET_SOC_ENTITY,
    OPT_POOL_ENABLED,
    OPT_GRID_EXPORT_POWER_ENTITY,
    OPT_BATTERY_CAPACITY_KWH,
    OPT_BATTERY_CHARGE_MAX_W,
    OPT_BATTERY_DISCHARGE_MAX_W,
    OPT_BATTERY_MIN_SOC,
    OPT_BATTERY_TARGET_SOC,
    OPT_BATTERY_TARGET_IS_HARD,
    OPT_BATTERY_CHARGE_EFFICIENCY,
    OPT_BATTERY_DISCHARGE_EFFICIENCY,
    OPT_BATTERY_EXPORT_MIN_PRICE,
    OPT_BATTERY_EXPORT_RESERVE_SOC,
    OPT_GRID_IMPORT_LIMIT_W,
    OPT_GRID_EXPORT_LIMIT_W,
    OPT_TERMINAL_SOC_MIN,
    OPT_POOL_VOLUME_M3,
    OPT_POOL_WATER_TEMPERATURE_ENTITY,
    OPT_TERMINAL_ENERGY_VALUE,
    OPT_PLANNING_MODE,
    PLANNING_MODE_DISABLED,
    PLANNING_MODE_LIVE,
    OPTIMISATION_ACTUAL_BACKFILL_HOURS,
    OPTIMISATION_HISTORY_RESEND_HOURS,
    OPTIMISATION_ACTUAL_RESWEEP_HOURS,
    OPTIMISATION_HORIZON_HOURS,
    OPTIMISATION_PROFILE_DAYS,
    OPTIMISATION_STARTUP_ISSUE_GRACE_SECONDS,
    PRICE_BACKFILL_CHUNK_DAYS,
    PRICE_BACKFILL_MAX_DAYS,
    SUPPLIER_BACKFILL_MAX_DAYS,
)
from .device_controls import (
    apply_requested_configuration,
    battery_control_errors, battery_measurement_errors, BatteryMeasurementConfigurationError,
    pool_control_errors, device_planning_path,
    is_room_thermal_control,
    mapping_report,
    planning_path,
    requested_controllable_devices,
)
from .hot_water import RUNNING_PEAK_MIN_W, is_hot_water, hot_water_setup_errors
from .device_observations import (
    current_power_setting, device_observation_entities, history_resend_window, observation_signature,
    quarter_settings,
    with_device_observations,
)
from .optimisation import (
    ACTUAL_FIELD_BY_CATEGORY,
    with_device_quarters,
    OptimisationInputError,
    REMEDY_DEFECT,
    REMEDY_SETTING,
    REMEDY_WAITING,
    aggregate_category_changes,
    aggregate_device_changes,
    build_base_load_model,
    base_load_source,
    without_battery_losses,
    calibration_summary,
    category_meters,
    normalized_fraction,
    optimisation_plan_due,
    parse_number,
    PlanContractCache,
    quarter_start,
    solar_forecast,
    usable_device_quarter_kwh,
    SNAPSHOT_SCHEMA_VERSION,
    utc_slots,
    validate_plan_contract,
)
from .measurements import device_measurement_issues
from .room_electrical import heating_quarters, weather_heating_bindings
from .device_setup import DEVICE_SETUPS, with_device_setup
from .input_accuracy import MEASUREMENT_WINDOW, input_accuracy, prune_quarters, quarter_completeness, report_due
from .planning import (
    build_device_models,
    build_services,
    disabled_store_paths,
    pool_heater_settings,
    pool_heating_running,
    pool_heating_actuators,
    pool_heating_runtime,
    pool_heating_history,
    pool_electrical_history,
    unplanned_services,
)
from .counter_changes import CounterIntervals
from .counter_reading import CounterReader
from .counter_evidence import CounterSource, envelope, refresh_counter_evidence, validate_counter_evidence
from .heating_lineage import prepare_heating_counter_evidence, qualified_heating_reader, heating_counter_sources
from .readings import daily_category_readings
from .heating_history import (capture_heating_history, HeatingRoomBinding, HeatingHistoryCapture,
                              HeatingHistorySources, heating_history_sources, heating_history_window, heating_recent_window, accepted_heating_cursor, queue_probe_repair, next_probe_repair, probe_repair_windows)
from .room_humidity import humidity_sensors, capture_room_humidity, accepted_humidity_cursor
from . import history_repair
from .heating_lineage import validate_heating_lineage, heating_source_segments, heating_lineage_revision, matching_heating_assignments, with_room_thermometers
from .room_thermometers import (present_key, wire as room_thermometer_wire, timeline as room_thermometer_timeline,
    changed_from as room_thermometers_changed_from, normalised as room_thermometer_lists,
    further_normalised, further_timeline, further_changed_from)
from .room_thermometer_group import (Member as RoomGroupMember, RULES_REVISION as ROOM_GROUP_RULES_REVISION,
    finest_step, lag_limit, report_step, stuck_after)
from .thermal import (
    HOUSE_HISTORY_KEY,
    ROOM_TEMPERATURE_FLATLINE_HOURS,
    SLOT,
    actuator_value,
    cooling_value,
    build_thermal_slots,
    energy_duty,
    flat_room_temperature,
    configured_room_air_probes,
    house_temperature_quarters,
    merge_thermal_slots,
    interpolate_hourly_forecast,
    numeric_value,
    quarter_means,
    thermal_zone_inputs,
    time_weighted_quarters,
)
from .tariff import (
    HourlyGridReading,
    TariffError,
    calculate_month,
    current_demand_charge,
    current_grid_prices,
    grid_operator,
    grid_price_forecast,
    display_components,
    earliest_tariff_date,
    missing_input_labels,
    tariff_component_definitions,
    tariff_timezone,
    validate_tariff_catalog,
)
from .supplier import (
    SupplierPriceError,
    all_in_price_slots,
    hourly_supplier_price_means,
    supplier_price_forecast,
    validate_supplier_prices,
)
from .electricity_cost import (
    BridgedGridEnergy, HourlyGridReadings, bridged_supplier_costs, grid_cost_history, electricity_cost_history)

_LOGGER = logging.getLogger(__name__)

# One banner per kind of gap, because the three ask opposite things of the
# reader. Offering "Go to Energy inputs" for a shortfall of recorder history
# sends someone through every field on that page looking for the one at fault,
# and there is none — so only the first carries a button at all.
PLANNING_BANNER_BY_REMEDY: dict[str, tuple[str, str, dict[str, Any]]] = {
    REMEDY_SETTING: (
        "Planning inputs need attention",
        "Resolve the specific input error below. Only fields identified by the "
        "input check are highlighted. If no setting is identified, download "
        "diagnostics for investigation.",
        {"kind": "diagnostics"},
    ),
    REMEDY_WAITING: (
        "Planning is waiting for data, not for you",
        "Nothing below is a setting, so there is nothing to change here. "
        "Planning resumes on its own once the sources named below have "
        "reported for long enough — usually a few days after a restart or an "
        "outage. If one is still listed a week from now, treat it as a bug "
        "and report it with a screenshot of this message.",
        {"kind": "none"},
    ),
    REMEDY_DEFECT: (
        "Planning stopped on something you cannot fix",
        "This is not a setting on this panel and not something waiting on "
        "data: it is most likely a bug in the integration. Please report it "
        "with a screenshot of this message and the Home Assistant log.",
        {"kind": "none"},
    ),
}


def _stuck_thermometer_detail(finest_step_c) -> str:
    """Why a room thermometer that stopped changing is left out, with its step when that is known."""
    hours = f"{round(stuck_after(finest_step_c) / timedelta(hours=1), 1):g}"
    known = type(finest_step_c) in (int, float) and finest_step_c > 0
    kind = f"a thermometer that reports in steps of {finest_step_c:g} °C" if known else "a thermometer"
    return (f"It has shown one value for more than {hours} hours, longer than {kind} normally goes without a change, "
            "so its readings are left out until it reports a new temperature.")


def _lagging_thermometer_detail(place, source) -> str:
    """Why a room thermometer that shows one value while the room moves on is left out."""
    steps = [value for value in (source.get("step_c"), source.get("finest_step_c")) if type(value) in (int, float) and value > 0]
    kind = f"a thermometer that reports in steps of {max(steps):g} °C" if steps else "this thermometer"
    moved = source.get("room_moved_c")
    far = f"at least {moved:g} °C" if type(moved) in (int, float) else "further"
    return (f"By its other thermometers {place} has moved {far} since this one last changed, more than the "
            f"{lag_limit(source.get('step_c'), source.get('finest_step_c')):g} °C {kind} may miss, "
            "so its readings are left out while that lasts.")


class SupplierPricesUnavailable(Exception):
    """A snapshot needs prices that the price refresh has not yet received."""


def incomplete_setup_warnings(devices: list[dict[str, Any]], requested: dict[str, Any]) -> list[dict[str, Any]]:
    """A warning for each device Planned on the website whose setup is incomplete.

    Such a device is already in base load (`apply_requested_configuration`), so
    it is left out of control and the rest of the home is planned as usual. It
    never stops the plan: one device that cannot be planned is a warning.
    """
    return [planning_warning(
        "device_setup_incomplete", str(d["key"]),
        f"{d.get('name') or d['key']}: Planned on the website, but its setup is incomplete"
        + (f" ({d['mapping_error']})" if d.get("mapping_error") else "") + ".",
        "It is planned as household consumption and not controlled until its setup is complete. "
        "The rest of the home is planned as usual.",
    ) for d in devices if requested.get(d["key"], {}).get("planning_role") == "controllable"
        and d.get("mapping_status") != "ready"]


class Household:
    """Own planning state and exchanges through explicit source and host ports."""

    def __init__(
        self, ports: HouseholdPorts, client: ShsApiClient, *,
        store: DurableRecord, battery_inputs_store: RecordStore, connection_store: RecordStore, control_authority: bool,
    ) -> None:
        self.control_authority = control_authority
        self.ports = ports
        self.data = None
        self.forecast_accuracy = None
        self.forecast_accuracy_error = None
        self.room_models = None
        # Completeness of measured quarters read since start-up, last 24 hours.
        self.measured_quarters: dict[str, bool] = {}
        self._control_listeners = set()
        self._battery_listeners = set()
        self.client = client
        self.last_push_date: str | None = None
        self.last_push_error: str | None = None
        self.skipped_readings: list[str] = []
        self.incomplete_readings: list[str] = []
        self.supplier_cost_days = 0
        self.tariff_catalog: dict[str, Any] | None = None
        self.supplier_prices: dict[str, Any] | None = None
        self.tariff_status = "not_configured"
        self.missing_questions: list[str] = []
        self.last_tariff_error: str | None = None
        self.last_price_error: str | None = None
        self.last_calculation_error: str | None = None
        self.latest_calculation: dict[str, Any] | None = None
        self.electricity_cost_history: list[dict[str, Any]] = []
        self._billing_grid_history: list[dict[str, Any]] = []
        self._billing_supplier_estimates: dict[str, dict[str, Any]] = {}
        self.optimisation_plan: dict[str, Any] | None = None
        self._run_summaries: dict[str, tuple] = {}
        self._plan_contract = PlanContractCache(lambda: self.optimisation_plan)
        self._plan_configuration_changed = False
        # Vacation mode as the gateway last reported it, and what the newest snapshot
        # sent to this backend was made under (docs/vacation-mode.md).
        self.vacation: dict[str, Any] | None = None
        self.vacation_submitted = 'off'
        # The quarters at home that Home Assistant has since forgotten. A host
        # gives every backend the house's one keeper; without one they are kept
        # only until a restart.
        from .home_days import HomeDays
        self._home_days = getattr(ports, 'home_days', None) or HomeDays()
        # What this backend confirmed for each hour a history repair checked
        # (history_repair.py), and what is still outstanding.
        self._history_ledger = history_repair.HistoryLedger(getattr(ports, 'history_ledger', None))
        self.history_repair: dict[str, Any] = {}
        self._history_repair_published = 0.0
        # The most each energy counter's equipment can draw, W, and the newest
        # catch-up whose stall may reach back past the quarters just read.
        self._counter_bounds_w: dict[str, float] = {}
        self._open_catch_up: datetime | None = None
        self.replan_recommendations: list[dict[str, str]] = []
        self.last_optimisation_push: str | None = None
        self.last_optimisation_attempt: str | None = None
        self._answered_replan_request_id: str | None = None
        self.last_optimisation_error: str | None = None
        self.last_actual_slots_accepted = 0
        self.actuals_accepted_until: str | None = None
        self.last_thermal_slots_accepted = 0
        self._room_observation_basis = None
        self.pending_room_history: dict[str, str] | None = None
        self.optimisation_missing_inputs: list[str] = []
        self.optimisation_degraded_devices: list[dict[str, str]] = []
        self.optimisation_warnings: list[dict[str, Any]] = []
        self.exchange_warnings: list[dict[str, Any]] = []
        self.optimisation_missing_remedy: str = REMEDY_SETTING
        self.optimisation_missing_fix: dict[str, Any] | None = None
        self.optimisation_unplanned_services: list[str] = []
        self._attention: dict[str, dict[str, Any]] = {}
        self._flat_room_temperatures: dict[str, float] = {}
        # Per room with further thermometers: what its latest captured interval
        # was formed from (heating_history._group_status).
        # These three are changed in place, never replaced: the app captures
        # history through a shallow copy of this object, and what that copy
        # learns has to be this object's too.
        self.room_thermometer_group_status: dict[str, dict] = {}
        # Each group source's measured step and when it was measured, and the
        # marker that a measurement is under way.
        self._room_thermometer_step_record: dict[str, dict] = {}
        self._room_thermometer_step_reads: dict[str, datetime] = {}
        # The hours a room's group last learned from, per window.
        self._room_group_memory: dict = {}
        self.connection_health = ConnectionHealth(connection_store, ports.publish)
        client.connection_progress = self.connection_health.progress
        self.device_control_mapping_gaps: list[str] = []
        self._loaded_options = dict(ports.options())
        self._optimisation_issue_grace_until = self.ports.utcnow() + timedelta(
            seconds=OPTIMISATION_STARTUP_ISSUE_GRACE_SECONDS
        )
        self.tariff_components: dict[str, dict[str, str]] = {}
        self._push_lock = asyncio.Lock()
        self._replan_lock = asyncio.Lock()
        self._planning_job_wake = asyncio.Event()
        self._runtime_lock = asyncio.Lock()
        self._refresh_lock = asyncio.Lock()
        self._battery_native_context = None
        self._battery_inputs_lock = asyncio.Lock()
        self._battery_inputs_store = battery_inputs_store
        self.battery_live_inputs = BatteryLiveInputs(
            ports.battery_report, lambda: int(self.ports.utcnow().timestamp() * 1000),
            self._battery_inputs_store.async_save,
        )
        self._recovering = False
        self.last_runtime_report: str | None = None
        self._reported_input_accuracy: dict[str, Any] | None = None
        self._input_accuracy_attempted_at: datetime | None = None
        self.last_runtime_error: str | None = None
        self.last_connection_success: str | None = None
        self.last_connection_error: str | None = None
        # Read every few seconds but saved only on exchanges: parse it once.
        self._store = store

    @property
    def configuration_busy(self):
        return self._recovering or self._push_lock.locked()

    async def async_replan(self):
        request_id = await self.client.request_replan()
        result = await self.async_answer_replan(request_id)
        if self.last_optimisation_error:
            raise ShsApiError(self.last_optimisation_error)
        return result

    def resolved_options(self):
        return resolve_configuration(dict(self.ports.options()))

    def local_now(self):
        return self.ports.utcnow().astimezone(self.ports.home().timezone)

    def local_midnight(self):
        return self.local_now().replace(hour=0, minute=0, second=0, microsecond=0)

    async def async_request_refresh(self):
        async with self._refresh_lock:
            self.data = await self._async_update_data()
            self.async_update_listeners()

    def async_add_control_listener(self, listener):
        """Subscribe to shared control inputs, separately from live status."""
        self._control_listeners.add(listener)
        return lambda: self._control_listeners.discard(listener)

    def async_update_listeners(self):
        self.ports.publish()
        for listener in tuple(self._control_listeners):
            listener()

    def async_add_battery_listener(self, listener):
        """Subscribe to the battery owner's own status, published every refresh."""
        self._battery_listeners.add(listener)
        return lambda: self._battery_listeners.discard(listener)

    def async_update_battery_listeners(self):
        for listener in tuple(self._battery_listeners):
            listener()

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            status = await self.client.status()
            validate_server_contract(status)
        except (ShsApiError, ApiContractError) as err:
            self.last_connection_error = str(err)
            self._pipeline_error('cloud_status', err)
            if self.data is None:
                raise HouseholdRefreshError(str(err)) from err
            _LOGGER.warning("Cloud status refresh failed; retaining cached data: %s", err)
            return self.data

        self.last_connection_success = self.ports.utcnow().isoformat()
        self.last_connection_error = None
        self._pipeline_error('cloud_status', None)
        self._read_forecast_accuracy(status)

        active = bool(status.get("subscription_active"))
        self._sync_subscription_issue(active)
        if not active:
            self.tariff_catalog = None
            self.supplier_prices = None
            self.tariff_components = {}
            self.tariff_status = "subscription_inactive"
            self.last_tariff_error = None
            self.last_price_error = None
            self.missing_questions = []
            self._sync_missing_input_issue()
            return status

        try:
            catalog = await self.client.tariff()
            validate_tariff_catalog(catalog)
        except ShsSubscriptionInactiveError:
            # A refused request reports connection/account trouble, not loss
            # of the last accepted tariff series.
            self.tariff_status = "subscription_inactive"
            self.last_tariff_error = "subscription_inactive"
            self._sync_subscription_issue(False)
        except (ShsApiError, TariffError) as err:
            if self.tariff_catalog is None:
                self.tariff_status = "error"
            self.last_tariff_error = str(err)
            self._pipeline_error('tariff', err)
            _LOGGER.warning("Tariff catalogue refresh failed: %s", err)
        else:
            self.tariff_catalog = catalog
            self.tariff_components = tariff_component_definitions(catalog)
            self.last_tariff_error = None
            self._pipeline_error('tariff', None)
            if catalog.get("configuration") is None:
                self.tariff_status = "missing_customer_input"
                self.missing_questions = missing_input_labels(
                    catalog, self.ports.home().language
                )
            elif not self._configured_entities().get("grid_import"):
                self.tariff_status = "missing_grid_import"
                self.missing_questions = []
            else:
                self.tariff_status = "configured"
                self.missing_questions = []
            self._sync_missing_input_issue()
        try:
            prices = await self.client.prices()
            validate_supplier_prices(prices)
        except ShsSubscriptionInactiveError:
            self.last_price_error = "subscription_inactive"
            self._sync_subscription_issue(False)
        except (ShsApiError, SupplierPriceError) as err:
            self.last_price_error = str(err)
            self._pipeline_error('prices', err)
            _LOGGER.warning("Supplier price refresh failed: %s", err)
        else:
            first_price_catalog = self.supplier_prices is None
            self.supplier_prices = prices
            self.last_price_error = None
            self._pipeline_error('prices', None)
            if first_price_catalog:
                self._planning_job_wake.set()
            price_questions = missing_input_labels(
                prices, self.ports.home().language
            )
            self.missing_questions = list(dict.fromkeys([
                *self.missing_questions,
                *price_questions,
            ]))
        self._sync_missing_input_issue()
        return status

    # ------------------------------------------------------------------
    # Anything needing a person, recorded once and shown everywhere
    # ------------------------------------------------------------------

    @property
    def attention_items(self) -> list[dict[str, Any]]:
        """Everything currently asking for a decision, worst first.

        The panel used to derive its readiness cards from a handful of fields
        chosen by hand, so it could show four green "Ready" badges while Home
        Assistant was displaying a repair warning about the same installation.
        Both now come from `_set_attention`, which raises the repair and
        records the item in one call — they cannot disagree, because there is
        no second place to update.

        Each item also carries where the fix lives. A warning that names a
        problem without naming the field is only marginally better than
        silence, which is what "set the EV charging meter to variable-power
        control on the website" turned out to be.
        """
        for lane, episode in self.connection_health.episodes.items():
            if self.connection_health.persistent(lane):
                self._attention['pipeline:'+lane] = pipeline_issue(lane, episode['detail'])
        order = {"error": 0, "warning": 1}
        blocked = {item['covered_by']:item['stage'] for item in self._attention.values() if item.get('covered_by')}
        items = [{**item,'severity':'error','stage':blocked[item['key']]} if item['key'] in blocked else item
                 for item in self._attention.values() if item.get('covered_by') not in self._attention]
        for entity, value in self._flat_room_temperatures.items():
            state = self.ports.read_state(entity)
            if state is None or numeric_value(state.state) != value:
                continue
            name = state.attributes.get("friendly_name") or entity
            unit = state.attributes.get("unit_of_measurement") or ""
            items.append({"key": f"room_temperature_flatline:{entity}", "stage": "sensor_diagnostics",
                          "severity": "warning", "title": f"{name}: temperature may be stuck",
                          "detail": f"Home Assistant recorded {value:g} {unit} for {ROOM_TEMPERATURE_FLATLINE_HOURS} hours without a change.",
                          "next_step": "Check the sensor battery and connection, then look for a new temperature in Home Assistant.",
                          "fix": {"kind": "entity", "entity_id": entity}})
        items.extend(self._room_group_attention())
        return sorted(items, key=lambda item: (order.get(item["severity"], 2), item["title"]))

    def _room_group_attention(self):
        """What a room's group of thermometers found: a source that stopped, or no reading at all."""
        items = []
        names = self.ports.area_names()

        def named(entity):
            state = self.ports.read_state(entity)
            return (state.attributes.get("friendly_name") if state is not None else None) or entity

        for room, status in sorted(self.room_thermometer_group_status.items()):
            place = names.get(room, room)
            for entity, source in sorted(status.get("sources", {}).items()):
                if source.get("state") == "stuck":
                    items.append({"key": f"room_thermometer_stuck:{entity}", "stage": "sensor_diagnostics",
                        "severity": "warning", "title": f"{named(entity)}: temperature has stopped changing",
                        "detail": _stuck_thermometer_detail(source.get("finest_step_c")),
                        "next_step": "Check the sensor battery and connection. It is used again as soon as it reports a new temperature.",
                        "fix": {"kind": "entity", "entity_id": entity}})
                elif source.get("state") == "lagging":
                    items.append({"key": f"room_thermometer_lagging:{entity}", "stage": "sensor_diagnostics",
                        "severity": "warning", "title": f"{named(entity)}: temperature is not following the room",
                        "detail": _lagging_thermometer_detail(place, source),
                        "next_step": "Check the sensor battery and connection. It is used again as soon as it reports a new temperature, "
                                     "or the room is back near the temperature it shows.",
                        "fix": {"kind": "entity", "entity_id": entity}})
            if status.get("reason") == "disagree":
                items.append({"key": f"room_thermometers_disagree:{room}", "stage": "sensor_diagnostics",
                    "severity": "warning", "title": f"{place}: its thermometers disagree",
                    "detail": "Two thermometers in this room are further apart than they usually are, and nothing says which is right. No temperature is recorded for the room until they agree again.",
                    "next_step": "Check whether one of them has been moved, covered or put near a heat source.",
                    "fix": {"kind": "none"}})
            elif status.get("reason") == "no_source":
                items.append({"key": f"room_thermometers_missing:{room}", "stage": "sensor_diagnostics",
                    "severity": "warning", "title": f"{place}: no thermometer is giving a usable reading",
                    "detail": "No temperature is recorded for the room until one of its thermometers reports again.",
                    "next_step": "Check the batteries and connections of the room's thermometers.",
                    "fix": {"kind": "none"}})
        return items

    def _pipeline_error(self, stage, error, *, fix=None, covered_by=None):
        """Each serialized stage clears only the failure its own success proves."""
        key = 'pipeline:'+stage
        if isinstance(error, ShsConnectionError):
            self.connection_health.failed(stage, error)
            return
        if error is None:
            self.connection_health.verified(stage)
        previous = self._attention.get(key)
        if error is None:
            self._attention.pop(key, None)
        else:
            item = pipeline_issue(stage, error, fix=fix)
            if covered_by:
                item['covered_by'] = covered_by
            self._attention[key] = item
        if previous != self._attention.get(key):
            self.ports.publish()

    def _set_attention(
        self,
        key: str,
        *,
        severity: str,
        title: str,
        detail: str,
        fix: dict[str, Any],
        items: list[str] | None = None,
        placeholders: dict[str, str] | None = None,
    ) -> None:
        """Record one thing needing a person, and raise its repair."""
        self._attention[key] = {
            "key": key,
            "severity": severity,
            "title": title,
            "detail": detail,
            "items": list(items or []),
            "fix": fix,
        }
        self.ports.repair(key, severity, placeholders or {})

    def _clear_attention(self, key: str) -> None:
        """Drop one item and its repair together."""
        self._attention.pop(key, None)
        self.ports.repair(key, None, {})

    def _sync_missing_input_issue(self) -> None:
        """Raise or clear the repair issue naming the unanswered questions."""
        if not self.missing_questions:
            self._clear_attention(ISSUE_MISSING_CUSTOMER_INPUT)
            return
        self._set_attention(
            ISSUE_MISSING_CUSTOMER_INPUT,
            severity="warning",
            title="The website is waiting for answers",
            detail=(
                "Billing and tariff questions have to be answered on the "
                "Smart Home Solutions website before they take effect here."
            ),
            items=list(self.missing_questions),
            fix={"kind": "website", "path": "/portal/settings/energy-tariffs"},
            placeholders={
                "questions": "\n".join(f"- {q}" for q in self.missing_questions)
            },
        )

    async def async_price_refresh(self, _now: datetime | None = None) -> None:
        """Advance price sensors using the series already cached locally."""
        self.async_update_listeners()

    async def async_restore_plan(self) -> None:
        """Restore durable state before entities/controllers expose readiness.

        The shared operational_status validator still gates every command;
        expired or invalid saved plans remain visible for diagnosis only.
        """
        await self.connection_health.restore()
        stored = await self._store.async_load() or {}
        self.optimisation_plan = stored.get("optimisation_plan")
        self.replan_recommendations = stored.get("replan_recommendations", [])
        self._plan_configuration_changed = stored.get("plan_configuration_changed", False)
        self.vacation_submitted = stored.get("vacation_submitted", 'off')
        self.last_optimisation_push = stored.get("last_optimisation_push")
        self.last_optimisation_attempt = stored.get("last_optimisation_attempt")
        pending = stored.get("optimisation_pending_submission") or stored.get("optimisation_pending_job", {})
        self._answered_replan_request_id = pending.get("replan_request_id") or stored.get("answered_replan_request_id")
        for key, stage in (("optimisation_pending_plan_ack", "acknowledgement"),
                           ("optimisation_pending_submission", "delivery"), ("optimisation_pending_job", "delivery"),
                           ("optimisation_recapture", "replan_request"), ("optimisation_requested_replan", "replan_request")):
            terminal = stored.get(key, {}).get("terminal_error")
            if terminal:
                self._pipeline_error(stage, ShsApiError(terminal))
        retry_error = stored.get("optimisation_pending_job", {}).get("last_error")
        if retry_error:
            self._pipeline_error('planning_retry', retry_error.get("detail") or retry_error["code"])

    async def async_known_device_keys(self) -> set:
        """The keys of the devices the website last acknowledged, read without a network request."""
        try:
            configuration = (await self._store.async_read()).get("optimisation_device_configuration")
        except Exception:  # A store that cannot be read names no device; discovery then goes by the settings.
            return set()
        return set(configuration) if isinstance(configuration, dict) else set()

    async def async_battery_planned_devices(self):
        """Preserve website membership even when local control setup is invalid."""
        stored = await self._store.async_read()
        configuration = stored.get("optimisation_device_configuration")
        if not isinstance(configuration, dict):
            raise ValueError("device membership has not been acknowledged")
        devices = []
        for key, choice in configuration.items():
            if not isinstance(choice, dict):
                raise ValueError("invalid cached device choice")
            if choice.get("planning_role") == "controllable":
                devices.append({**choice, "key": key})
        return devices

    async def async_battery_inputs_refresh(self, _now=None):
        """Capture raw diagnostics and advance the household battery owner.

        This runs every five seconds. It republishes battery status only; plan,
        price and other controller inputs are unchanged, so nothing else wakes.
        """
        if not self.control_authority:
            return
        async with self._battery_inputs_lock:
            try:
                devices = await self.async_battery_planned_devices()
            except Exception as error:
                self.battery_live_inputs.unavailable(type(error).__name__)
            else:
                options = self.resolved_options()
                await self.battery_live_inputs.sample(options, devices)
            if getattr(self,"battery_runtime",None) is not None:
                await self.battery_runtime.refresh()
            self.async_update_battery_listeners()

    async def async_battery_loss_statistics(self, options):
        """Complete five-minute mean/min/max in W for directional loss fitting."""
        bindings={role:options.get(key) for role,key in (
            ("battery","battery_power_measurement_entity"),("house","house_consumption_power_entity"),
            ("pv","solar_production_power_entity"),("grid","grid_power_entity"))}
        if battery_measurement_errors(options):
            raise BatteryMeasurementConfigurationError(options)
        end=self.ports.utcnow()
        values=await self.ports.history.statistics(end-timedelta(milliseconds=CONVERSION_EVIDENCE_MS),end,set(bindings.values()),"5minute",{"power":"W"},{"mean","min","max"})
        result={}
        for role,entity in bindings.items():
            rows=[]
            for row in values.get(entity,[]):
                at=row.get("start")
                if isinstance(at,datetime):
                    at=round(at.timestamp()*1000)
                elif isinstance(at,(float,int)):
                    at=round(at*1000)
                else:
                    continue
                rows.append({"start":at,**{key:row.get(key) for key in ("mean","min","max")}})
            result[role]=rows
        return result

    async def async_report_runtime(self) -> dict[str, Any]:
        """Serialize fresh reports so an older local read cannot win a race."""
        if not self.control_authority:
            return {"state": "advisory_only"}
        async with self._runtime_lock:
            operation = self.operational_status
            runtime = getattr(self, 'battery_runtime', None)
            accuracy = self.input_accuracy
            try:
                status = await self.client.report_runtime({
                    "observed_at": operation["now"],
                    "plan_id": operation["plan_id"],
                    "state": operation["state"],
                    "reason": operation["reason"][:1000],
                    "binding_until": operation["binding_until"],
                    "valid_until": operation["valid_until"],
                    "recovering": self.ports.recovering(),
                    "retry_at": operation["retry_at"],
                    "last_error": (self.last_optimisation_error or "")[:1000] or None,
                    "battery_plan": runtime.plan_feedback() if runtime is not None else None,
                }, input_accuracy=accuracy)
                validate_server_contract(status)
                self._reported_input_accuracy = accuracy
                self._read_forecast_accuracy(status)
                self.replan_recommendations = status.get("replan_recommendations", [])
                self.last_runtime_report = self.ports.utcnow().isoformat()
                self.last_runtime_error = None
                self._pipeline_error('runtime_report', None)
                return status
            except (ShsApiError, ShsAuthError, ApiContractError) as err:
                self.last_runtime_error = str(err)
                self._pipeline_error('runtime_report', err)
                _LOGGER.debug("Runtime report failed: %s", err)
                return {}
            finally:
                self.async_update_listeners()

    async def async_report_input_accuracy(self) -> None:
        """Report input accuracy as soon as it changes, at most every five minutes.

        A failed report waits as long as a sent one, so an unreachable website
        is not asked again every minute.
        """
        now = self.ports.utcnow()
        sent = [datetime.fromisoformat(self.last_runtime_report)] if self.last_runtime_report else []
        latest = max(sent + ([self._input_accuracy_attempted_at] if self._input_accuracy_attempted_at else []),
                     default=None)
        if report_due(self.input_accuracy, self._reported_input_accuracy, latest, now):
            self._input_accuracy_attempted_at = now
            await self.async_report_runtime()

    @property
    def input_accuracy(self) -> dict[str, Any]:
        """Price estimate accuracy plus live solar forecast, sensor and measurement health."""
        runtime = getattr(self, 'battery_runtime', None)
        targets = runtime.charge_target_outcomes(MEASUREMENT_WINDOW // timedelta(milliseconds=1)) if runtime is not None else None
        return input_accuracy(options=dict(self.ports.options()), read=self.ports.read_state,
                              accuracy_report=self.forecast_accuracy, measured_quarters=self.measured_quarters,
                              now=self.ports.utcnow(), charge_targets=targets, room_models=self.room_models)

    def _read_forecast_accuracy(self, status):
        report = status.get('forecast_accuracy')
        if report and report != self.forecast_accuracy:
            _LOGGER.info('Forecast accuracy calculation: %s', json.dumps(report, separators=(',', ':')))
        self.forecast_accuracy = report
        self.forecast_accuracy_error = status.get('forecast_accuracy_error')
        # Absent from an older website, and null when it could not read them.
        rooms = status.get('room_models')
        self.room_models = rooms if isinstance(rooms, list) else None

    async def async_replan_poll(self, _now: datetime | None = None) -> None:
        """Exchange once per local 15-minute interval, independent of execution."""
        if self._push_lock.locked() or self._recovering:
            return
        self._recovering = True
        try:
            await self.async_request_refresh()
            status = await self.async_report_runtime()
            requested = status.get("pending_replan_request_id")
            answered = await self.async_answer_replan(requested) if requested else False
            if not answered:
                await self.async_optimisation_push(force_plan=False, replan_request_id=None)
        finally:
            self._recovering = False
            await self.async_report_runtime()

    async def async_replan_listener(self) -> None:
        """Keep an authenticated wakeup request open independently of quarter exchange."""
        async def wait(after):
            try:
                requested = await self.client.wait_for_replan(after)
            except Exception as error:
                self._pipeline_error('notifications', error)
                raise
            self._pipeline_error('notifications', None)
            return requested
        await listen_for_replans(
            wait,
            self.async_answer_replan,
            lambda error: _LOGGER.warning("Replan notification connection: %s", error),
            progress=self.connection_health.progress,
        )

    async def async_answer_replan(self, requested: str) -> bool:
        # Both the quarter poll and notification listener may see the same ID.
        # Waiting here (and on the push lock) retains requests during an ingest.
        async with self._replan_lock:
            if requested == self._answered_replan_request_id:
                return False
            started = monotonic()
            mode = self.resolved_options()[OPT_PLANNING_MODE]
            if mode != PLANNING_MODE_LIVE:
                await self._report_replan_failure(requested, "planning is turned off for this home in Home Assistant")
            else:
                try:
                    await self.async_optimisation_push(force_plan=True, replan_request_id=requested)
                    if self.last_optimisation_error is not None:
                        record = await self._store.async_read()
                        pending = record.get("optimisation_requested_replan") or record.get("optimisation_pending_submission") or record.get("optimisation_pending_job", {})
                        if requested != self._answered_replan_request_id and pending.get("replan_request_id") != requested:
                            await self._report_replan_failure(requested, self.last_optimisation_error)
                except Exception as error:
                    self._pipeline_error('replan_request', error)
                    if requested != self._answered_replan_request_id:
                        await self._report_replan_failure(requested, str(error))
                    raise
                self._pipeline_error('replan_request', None)
            self._answered_replan_request_id = requested
            _LOGGER.debug("Requested replan %s capture answered in %.0f ms", requested, (monotonic() - started) * 1000)
            return mode == PLANNING_MODE_LIVE

    async def _report_replan_failure(self, request_id: str, detail: str) -> None:
        """Tell the website why, tolerating a server that cannot be reached."""
        try:
            await self.client.report_replan_failure(request_id, detail)
        except (ShsApiError, ShsAuthError) as err:
            self._pipeline_error('failure_report', err)
            _LOGGER.debug("Replan failure report skipped: %s", err)
        else:
            self._pipeline_error('failure_report', None)

    def _sync_subscription_issue(self, active: bool) -> None:
        """Raise or clear the subscription repair issue."""
        if active:
            self._clear_attention(ISSUE_SUBSCRIPTION_INACTIVE)
            return
        self._set_attention(
            ISSUE_SUBSCRIPTION_INACTIVE,
            severity="warning",
            title="The energy subscription is not active",
            detail=(
                "Planning stops when the subscription lapses. Monitoring "
                "continues and nothing local is changed."
            ),
            fix={"kind": "website", "path": "/portal/billing"},
        )

    def _sync_plan_refused_issue(self, reason: str | None) -> None:
        """Surface a refused plan where a customer can actually see it.

        A plan the integration will not execute is not a debug detail. Until
        now it produced a log warning and an attribute on a diagnostic sensor,
        so an installation could spend days publishing plans in the portal
        while Home Assistant quietly executed none of them.
        """
        if reason is None:
            self._clear_attention(ISSUE_OPTIMISATION_PLAN_REFUSED)
            return
        self._set_attention(
            ISSUE_OPTIMISATION_PLAN_REFUSED,
            severity="error",
            title="The latest plan was refused",
            detail=(
                "The new plan will not be executed. The previous accepted plan, if available, "
                "keeps its existing validity. Download diagnostics and report the refusal below; "
                "changing device settings will not repair an invalid plan."
            ),
            items=[reason],
            fix={"kind": "diagnostics"},
            placeholders={"reason": reason},
        )

    def _sync_optimisation_issue(self) -> None:
        """Expose short capability-level gaps only for requested live planning."""
        mode = self.resolved_options()[OPT_PLANNING_MODE]
        transient_startup_gap = (
            self.ports.utcnow() < self._optimisation_issue_grace_until
            and self.optimisation_input_gap_is_transient()
        )
        if (
            mode == PLANNING_MODE_DISABLED
            or not self.optimisation_missing_inputs
            or transient_startup_gap
        ):
            self._clear_attention(ISSUE_OPTIMISATION_CONFIGURATION)
            return
        title, detail, fix = PLANNING_BANNER_BY_REMEDY.get(
            self.optimisation_missing_remedy,
            PLANNING_BANNER_BY_REMEDY[REMEDY_DEFECT],
        )
        if self.optimisation_missing_fix:
            fix = self.optimisation_missing_fix
            if fix.get("kind") == "website":
                detail = "Correct the website settings named below. There is no local Energy or Devices field to change."
            elif fix.get("kind") == "fields":
                detail = "Open the highlighted fields below and correct the reported values."
            elif fix.get('kind') in ('entity','entities'):
                detail = 'Inspect the named source entities. Their current readings could not be used for planning.'
            elif fix.get("kind") == "none":
                detail = "No local field needs changing. The integration retries the download automatically; see the reason below."
        self._set_attention(
            ISSUE_OPTIMISATION_CONFIGURATION,
            severity="warning",
            title=title,
            detail=detail,
            items=list(self.optimisation_missing_inputs),
            fix=dict(fix),
            placeholders={
                "inputs": "\n".join(
                    f"- {value}" for value in self.optimisation_missing_inputs
                )
            },
        )

    def _sync_degraded_device_issue(self) -> None:
        """Name a device left out of the plan, and say which kind of gap it is.

        A warning rather than a missing input, for the same reason the
        unplanned service is one: the plan is still right about every other
        load, and one silent meter taking the whole home unplanned is a worse
        failure than a plan that does not schedule that one device. Its energy
        stays inside base load, so nothing is double counted while it is out.

        Two issues rather than one, because the remedies are opposites. A quiet
        meter wants someone to go and look; a meter that has only just started
        reporting wants nobody to do anything, and telling that reader their
        sensor had "stopped reporting" sent them looking for a fault in
        equipment that was working correctly.
        """
        for key, status, title, detail in (
            (
                ISSUE_DEGRADED_DEVICE,
                "quiet",
                "Devices need running-power information",
                (
                    "These devices remain in base load. In each device's Controls card, "
                    "check the configured Power source. Allow a normal "
                    "heating cycle to be recorded. The items below identify the affected devices."
                ),
            ),
            (
                ISSUE_WARMING_DEVICE,
                "warming",
                "A device is still building up the history needed to plan it",
                (
                    "Nothing is wrong and there is nothing to fix. The meter "
                    "is reporting; the planner simply has not watched it for "
                    "long enough yet. Its energy is counted as base load "
                    "until then, and it starts being scheduled on its own as "
                    "soon as it has enough history."
                ),
            ),
        ):
            self._sync_degraded_group(key, status, title, detail)

    def _sync_degraded_group(
        self, key: str, status: str, title: str, detail: str
    ) -> None:
        """Raise or clear one of those two warnings from the shared list."""
        items = [
            f"{device['name']} {device['reason']}"
            for device in self.optimisation_degraded_devices
            if device.get("status", "quiet") == status
        ]
        if not items:
            self._clear_attention(key)
            return
        self._set_attention(
            key,
            severity="info" if status == "warming" else "warning",
            title=title,
            detail=detail,
            items=items,
            fix={"kind": "none"} if status == "warming" else {
                "kind": "fields", "fields": [
                    {"key": "power", "scope": "mapping", "device_key": device["statistic_id"],
                     "message": device["reason"] + ". Check the configured Power source. "
                     "If a sensor is already selected, allow a normal heating cycle to be recorded so SHS can learn the running power."}
                    for device in self.optimisation_degraded_devices if device.get("status", "quiet") == status
                ]},
            placeholders={"devices": "\n".join(f"- {line}" for line in items)},
        )

    def _sync_battery_control_issue(self, options: dict[str, Any], *, included: bool) -> None:
        from .device_controls import battery_setup_attention
        value = battery_setup_attention(options, included=included)
        if value is None:
            self._clear_attention(ISSUE_BATTERY_CONTROL)
        else:
            self._set_attention(ISSUE_BATTERY_CONTROL, **value)

    def _sync_pool_control_issue(self, options: dict[str, Any], *, included: bool) -> None:
        """Expose the shared water sensor required for pool execution."""
        field_errors = {}
        errors = pool_control_errors(options, field_errors=field_errors)
        if not included or not options.get("pool_enabled") or not errors:
            self._clear_attention(ISSUE_POOL_CONTROL)
            return
        self._set_attention(
            ISSUE_POOL_CONTROL,
            severity="warning",
            title="Pool heater setup needs attention",
            detail=(
                "Select the pool water temperature sensor before SHS can operate the heater."
            ),
            items=list(errors),
            fix={"kind": "fields", "fields": [{"key": key, "message": "; ".join(messages)} for key, messages in field_errors.items()]},
            placeholders={"gaps": "\n".join(f"- {value}" for value in errors)},
        )

    def _sync_unplanned_service_issue(self) -> None:
        """Surface a service the website left in base load, without blocking.

        Deliberately a warning rather than a missing input: refusing to plan
        the whole home because the car is unrouted would trade a silent partial
        plan for no plan at all, and the rest of the objective is still correct
        without it.
        """
        if not self.optimisation_unplanned_services:
            self._clear_attention(ISSUE_UNPLANNED_SERVICE)
            return
        self._set_attention(
            ISSUE_UNPLANNED_SERVICE,
            severity="warning",
            title="A service is configured but not being planned",
            detail=(
                "The equipment is set up here, but no meter on the website is "
                "set to control it, so the planner never sees it."
            ),
            items=list(self.optimisation_unplanned_services),
            fix={"kind": "website", "path": "/portal/energy-modeling"},
            placeholders={
                "services": "\n".join(
                    f"- {value}" for value in self.optimisation_unplanned_services
                )
            },
        )

    def _sync_device_control_issue(
        self,
        configuration: dict[str, dict[str, Any]],
        mappings: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """Raise one actionable issue for website-requested local mappings."""
        active_mappings = (
            mappings
            if mappings is not None
            else self.resolved_options().get(OPT_DEVICE_CONTROL_MAPPINGS, {})
        )
        if not isinstance(active_mappings, dict):
            active_mappings = {}
        known_entity_ids = self.ports.entity_ids()
        entity_names = self.ports.entity_names()
        area_names = self.ports.area_names()
        entity_area_ids = self.ports.entity_areas()
        self.device_control_mapping_gaps = []
        field_targets = []
        for device in requested_controllable_devices(configuration):
            report = mapping_report(
                device.get("control_type"), active_mappings.get(device["key"]),
                known_entity_ids,
                entity_names,
                area_names,
                entity_area_ids,
                room_control=is_room_thermal_control(
                    device.get("control_type"), device.get("category")
                ),
                pool_water_entity=self.resolved_options().get("pool_water_temperature_entity"),
                pool_control=device_planning_path(device) == "pool",
            )
            if is_hot_water(device):
                fields = {}
                errors = hot_water_setup_errors(active_mappings.get(device["key"], {}), field_errors=fields)
                if errors:
                    report["mapping_status"] = "invalid"
                    report["field_errors"] = {**report.get("field_errors", {}), **fields}
            if report["mapping_status"] != "ready":
                field_targets.extend({"key": key, "scope": "configuration" if key in ("pool_water_temperature_entity",) else "mapping", "device_key": device["key"],
                                      "message": "; ".join(messages)}
                                     for key, messages in report.get("field_errors", {}).items())
                self.device_control_mapping_gaps.append(
                    str(device.get("name") or device["key"])
                )
        if not self.device_control_mapping_gaps:
            self._clear_attention(ISSUE_DEVICE_CONTROL_MAPPING)
            return
        self._set_attention(
            ISSUE_DEVICE_CONTROL_MAPPING,
            severity="warning",
            title="A controllable device needs its local entities",
            detail=(
                "The website asked for these devices to be controllable. Each "
                "one has a card on the Devices tab; until it is complete the "
                "device stays in base load and nothing local is changed."
            ),
            items=list(self.device_control_mapping_gaps),
            fix={"kind": "fields", "fields": field_targets},
            placeholders={
                "devices": "\n".join(
                    f"- {name}" for name in self.device_control_mapping_gaps
                )
            },
        )

    def options_update_requires_reload(self, options: dict[str, Any] | None = None) -> bool:
        """Check proposed options, or consume an applied update when omitted."""
        current = dict(self.ports.options() if options is None else options)
        keys = set(self._loaded_options) | set(current)
        changed = {
            key for key in keys if self._loaded_options.get(key) != current.get(key)
        }
        if options is None:
            self._loaded_options = current
        live_keys = {
            OPT_CONFIGURATION_REVIEWED_AT,
            OPT_DEVICE_CONTROL_MAPPINGS,
            DEVICE_SETUPS,
            "rooms",
            "device_modes",
        }
        return bool(changed - live_keys)

    def optimisation_input_gap_is_transient(self) -> bool:
        """Return whether entity providers may still be starting up."""
        transient_markers = (" does not exist", " is unavailable", " is unknown")
        return bool(self.optimisation_missing_inputs) and all(
            any(marker in value for marker in transient_markers)
            for value in self.optimisation_missing_inputs
        )

    @property
    def latest_display_components(self) -> list[dict[str, Any]]:
        """Invoice-style (VAT-inclusive) view of the latest calculation.

        Only the presentation changes: what gets pushed to the portal stays
        ex-VAT with its own VAT component.
        """
        calculation = self.latest_calculation
        if not calculation:
            return []
        configuration = (self.tariff_catalog or {}).get("configuration") or {}
        return display_components(
            calculation, bool(configuration.get("export_vat_registered"))
        )

    @property
    def grid_prices(self) -> dict[str, Any] | None:
        """Per-kWh grid prices for right now, or None when unavailable."""
        catalog = self.tariff_catalog
        if not catalog:
            return None
        try:
            return current_grid_prices(catalog, self.ports.utcnow())
        except TariffError as err:
            _LOGGER.debug("Grid price unavailable: %s", err)
            return None

    @property
    def grid_price_forecast(self) -> list[dict[str, Any]]:
        """Exact grid prices from this slot to the end of tomorrow."""
        catalog = self.tariff_catalog
        if not catalog:
            return []
        resolution = self.ports.options().get(
            OPT_FORECAST_RESOLUTION_MINUTES, DEFAULT_FORECAST_RESOLUTION_MINUTES
        )
        now = self.local_now()
        start = now.replace(minute=0, second=0, microsecond=0) + timedelta(
            minutes=resolution * (now.minute // resolution)
        )
        end = self.local_midnight() + timedelta(days=2)
        try:
            return grid_price_forecast(catalog, start, end, resolution)
        except TariffError as err:
            _LOGGER.debug("Grid price forecast unavailable: %s", err)
            return []

    @property
    def total_price_forecast(self) -> list[dict[str, Any]]:
        """Published all-in quarter prices from this slot through tomorrow."""
        return self._price_quarters(
            self.supplier_prices,
            quarter_start(self.ports.utcnow()),
            self.local_midnight() + timedelta(days=2),
        )

    @property
    def demand_charge(self) -> dict[str, Any] | None:
        """The effektavgift rule in force right now, if the revision has one."""
        catalog = self.tariff_catalog
        if not catalog:
            return None
        try:
            return current_demand_charge(catalog, self.ports.utcnow())
        except TariffError as err:
            _LOGGER.debug("Demand charge unavailable: %s", err)
            return None

    @property
    def grid_operator(self) -> dict[str, Any] | None:
        """The network operator whose tariff this home is on."""
        catalog = self.tariff_catalog
        if not catalog:
            return None
        try:
            return grid_operator(catalog)
        except TariffError as err:
            _LOGGER.debug("Grid operator unavailable: %s", err)
            return None

    def _configured_entities(self) -> dict[str, list[str]]:
        """Return category → entity ids from the options flow."""
        excluded = set(self.ports.options().get("excluded_device_readings", []))
        aggregate = {"total_consumption", "grid_import", "grid_export", "solar_production",
                     "battery_charge", "battery_discharge"}
        return {category: [entity for entity in self.ports.options().get(f"{OPT_PREFIX_ENTITIES}{category}", [])
                           if category in aggregate or entity not in excluded]
                for category in CONFIGURABLE_CATEGORIES}

    def _mapped_power_w(self, mapping: dict[str, Any]) -> float | None:
        """Resolve the card's reviewed watts or current W/kW sensor value."""
        value = mapping.get("power")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            watts = float(value)
            return watts if isfinite(watts) and watts > 0 else None
        if not isinstance(value, str) or "." not in value:
            return None
        state = self.ports.read_state(value)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        try:
            watts = float(state.state)
        except (TypeError, ValueError):
            return None
        if state.attributes.get("unit_of_measurement") == "kW":
            watts *= 1_000
        return watts if isfinite(watts) and watts > 0 else None

    def _current_base_load_w(self, models, mappings):
        """Measured residual for a home with no recorder profile yet."""
        from .room_electrical import ATTRIBUTED_CYCLE_METHOD

        entity = self.resolved_options().get("house_consumption_power_entity")
        state = self.ports.read_state(entity) if isinstance(entity, str) else None
        if state is None or state.attributes.get("unit_of_measurement") not in ("W", "kW"):
            return None
        try:
            watts = float(state.state) * (1000 if state.attributes["unit_of_measurement"] == "kW" else 1)
        except (TypeError, ValueError):
            return None
        if not isfinite(watts) or watts < 0:
            return None
        # Deduct only demand represented in the device forecast. A newly
        # observed running cycle with no history must remain in the residual;
        # its capacity is not an all-day consumption forecast.
        for model in models:
            if (model.get("inference", {}).get("on_power") or {}).get("method") == ATTRIBUTED_CYCLE_METHOD:
                continue  # A shared live meter cannot prove this device's current draw.
            mapping = mappings.get(model["key"], {})
            if isinstance(mapping.get("power"), str):
                forecast = model.get("forecast_w_by_slot", [])
                represented = forecast[0] if forecast else 0
                if type(represented) in (int, float) and isfinite(represented):
                    watts -= min(self._mapped_power_w(mapping) or 0, max(0, represented))
        return max(0.0, watts)

    async def _prepared_device_inventory(
        self,
        stored: dict[str, Any],
        mappings: dict[str, dict[str, Any]] | None = None,
        *, included_only: bool = True,
    ) -> list[dict[str, Any]]:
        """Hydrate Energy Dashboard devices with server requests and local status."""
        devices = await self.ports.inventory()
        options = self.ports.options()
        resolved = resolve_configuration(options)
        setups = options.get(DEVICE_SETUPS, {})
        stored_metadata = stored.get("optimisation_device_metadata", {})
        for device in devices:
            if device["key"] in setups:
                device["app_setup"] = setups[device["key"]]
            metadata = stored_metadata.get(device["key"], {})
            for field in ("active_power_w", "profile_sample_count", "inference"):
                if field in metadata:
                    device[field] = metadata[field]
        prepared = apply_requested_configuration(
            devices,
            stored.get("optimisation_device_configuration", {}),
            mappings
            if mappings is not None
            else resolved.get(OPT_DEVICE_CONTROL_MAPPINGS, {}),
            self.ports.entity_ids(),
            self.ports.entity_names(),
            self.ports.area_names(),
            self.ports.entity_areas(),
            pool_water_entity=resolved.get("pool_water_temperature_entity"),
        )
        active_mappings = mappings if mappings is not None else resolved.get(
            OPT_DEVICE_CONTROL_MAPPINGS, {}
        )
        if not isinstance(active_mappings, dict):
            active_mappings = {}
        for device in prepared:
            if device["key"] in options.get("excluded_device_readings", []):
                continue
            mapping = active_mappings.get(device["key"], {})
            watts = self._mapped_power_w(mapping)
            if watts is not None and not is_hot_water(device) and device_planning_path(device) != "room":
                device["active_power_w"] = round(watts, 1)
        from .configuration_schema import shared_devices
        return shared_devices(prepared, self.ports.options()) if included_only else prepared

    async def _record_device_exchange(
        self,
        stored: dict[str, Any],
        devices: list[dict[str, Any]],
        result: dict[str, Any],
        mappings: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Persist one authoritative website configuration response."""
        if "heating_history_sources" in result:
            try:
                stored["heating_history_sources"] = validate_heating_lineage(result["heating_history_sources"])
            except (ValueError, TypeError) as error:
                _LOGGER.warning("Historical heating source configuration unavailable: %s", error)
        configurations = result.get("device_configuration")
        if not isinstance(configurations, list) or len(configurations) != len(devices):
            raise ShsApiError("website returned an incomplete device configuration")
        # The website need not say which meter a device has: the app knows it by the device's key.
        meters = {device["key"]: device.get("statistic_id") or device["key"] for device in devices}
        configuration = {
            value["key"]: {
                "key": value["key"],
                "statistic_id": meters.get(value["key"], value["key"]),
                "name": value["name"],
                "category": value["category"],
                "load_type": value["load_type"],
                "planning_role": value["planning_role"],
                "planning_choice_at": value["planning_choice_at"],
                "control_type": value["control_type"],
            }
            for value in configurations
        }
        if set(configuration) != {device["key"] for device in devices}:
            raise ShsApiError("website device configuration does not match inventory")
        stored["optimisation_device_metadata"] = {
            device["key"]: {
                "active_power_w": device["active_power_w"],
                "profile_sample_count": device["profile_sample_count"],
                "inference": device["inference"],
            }
            for device in devices
        }
        home = result.get("home_configuration")
        if not isinstance(home, dict) or not isinstance(home.get("battery", {}).get("included"), bool):
            raise ShsApiError("Website planning choices are unavailable; update the website first")
        from .operating_modes import reconcile_admissions
        expected = dict(self.ports.options())
        effective = {key: with_device_setup(device, expected) for key, device in configuration.items()}
        admitted = reconcile_admissions(expected, list(effective.values()), home)
        if self.control_authority and admitted != expected:
            await self.ports.admit(expected, admitted)
            self._plan_configuration_changed = stored["plan_configuration_changed"] = True
        stored["home_planning_configuration"] = home
        stored["planning_configuration_refreshed_at"] = self.ports.utcnow().isoformat()
        stored["optimisation_device_configuration"] = configuration
        self._sync_device_control_issue(effective, mappings)
        included_keys = {key for key, value in effective.items() if value.get("planning_role") == "controllable"}
        self.optimisation_degraded_devices = [device for device in self.optimisation_degraded_devices if device.get("key", device.get("statistic_id")) in included_keys]
        self._sync_degraded_device_issue()
        options = self.resolved_options()
        paths = {planning_path(value.get("control_type"), value.get("category")) for key, value in effective.items() if key in included_keys}
        self.optimisation_unplanned_services = unplanned_services(options, paths, effective)
        self._sync_unplanned_service_issue()
        self._sync_battery_control_issue(options, included=home["battery"]["included"])
        self._sync_pool_control_issue(options, included="pool" in paths)
        return configuration

    async def async_refresh_device_configuration(self) -> list[dict[str, Any]]:
        """Refresh website choices after Configure opens or on explicit refresh.

        Opening a configuration screen must not wait on the planning pipeline:
        that reads ten days of five-minute statistics for every device before
        a website round-trip, which made the panel take about ten seconds to
        appear. A changed request still deserves a fresh plan, so one is
        scheduled in the background instead of awaited, and an unchanged
        request needs no replan at all.
        """
        async with self._push_lock:
            stored = await self._store.async_load() or {}
            previous = dict(stored.get("optimisation_device_configuration", {}))
            previous_home = stored.get("home_planning_configuration")
            devices = await self._prepared_device_inventory(stored)
            result = await self.client.push_optimisation(
                [], None, devices, device_inventory_complete=True, equipment=self.equipment_presence()
            )
            configuration = await self._record_device_exchange(stored, devices, result)
            configuration_changed = configuration != previous or previous_home != stored.get("home_planning_configuration")
            if configuration_changed:
                self._plan_configuration_changed = stored["plan_configuration_changed"] = True
                # The first exchange discovers the new website request. Report
                # its status immediately in a second device-only exchange so a
                # previously saved matching mapping becomes Ready in one click.
                devices = await self._prepared_device_inventory(stored)
                result = await self.client.push_optimisation(
                    [], None, devices, device_inventory_complete=True, equipment=self.equipment_presence()
                )
                configuration = await self._record_device_exchange(
                    stored, devices, result
                )
            await self._store.async_save(stored)
            self.async_update_listeners()
            requested = requested_controllable_devices(configuration)
        await self.async_report_runtime()
        self._pipeline_error("website_choices", None)
        if configuration_changed and self.resolved_options()[OPT_PLANNING_MODE] == PLANNING_MODE_LIVE:
            self.ports.spawn(
                self.async_optimisation_push(force_plan=True),
                f"{DOMAIN}_replan_after_role_change",
            )
        return requested

    async def async_report_device_mapping(
        self,
        device_key: str,
        mappings: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        """Publish one newly reviewed mapping and return server acknowledgement."""
        async with self._push_lock:
            stored = await self._store.async_load() or {}
            devices = await self._prepared_device_inventory(stored, mappings)
            result = await self.client.push_optimisation(
                [], None, devices, device_inventory_complete=True, equipment=self.equipment_presence()
            )
            configuration = await self._record_device_exchange(
                stored, devices, result, mappings
            )
            await self._store.async_save(stored)
            self.async_update_listeners()
            reported = next(
                (device for device in devices if device["key"] == device_key),
                None,
            )
            if reported is None or device_key not in configuration:
                raise ShsApiError("website did not acknowledge the saved device mapping")
            return {
                "mapping_status": reported["mapping_status"],
                "mapping_error": reported["mapping_error"],
                "mapping_summary": reported["mapping_summary"],
            }

    async def async_cached_device_configuration(self) -> list[dict[str, Any]]:
        """Return the last website request without making a network request."""
        stored = await self._store.async_read()
        configuration = stored.get("optimisation_device_configuration", {})
        if not isinstance(configuration, dict):
            return []
        options = self.ports.options()
        return requested_controllable_devices({
            key: with_device_setup(device, options) for key, device in configuration.items()
        })

    async def async_cached_home_configuration(self) -> dict[str, Any]:
        """Read household ownership without rebuilding device editors and inventory."""
        stored = await self._store.async_read()
        return stored.get("home_planning_configuration", {})

    async def async_cached_planning_configuration(self) -> dict[str, Any]:
        stored = await self._store.async_read()
        devices = await self._prepared_device_inventory(stored, included_only=False)
        requested = stored.get("optimisation_device_configuration", {})
        excluded = set(self.ports.options().get("excluded_device_readings", []))
        for device in devices:
            if device["key"] not in excluded and device["key"] in requested:
                # Website intent is independent of whether local controls are ready.
                for key in ("planning_role", "control_type", "planning_choice_at"):
                    device[key] = requested[device["key"]].get(key)
            if setup := device.get("app_setup"):
                device.update(control_type=setup["control_type"], load_type=setup["load_type"])
                device["method_sync_pending"] = requested.get(device["key"], {}).get("control_type") != setup["control_type"]
        return {"devices": devices, "home": stored.get("home_planning_configuration", {}),
                "refreshed_at": stored.get("planning_configuration_refreshed_at")}

    def equipment_presence(self) -> dict[str, bool]:
        options = self.resolved_options()
        return {"battery": bool("$battery" not in options.get("excluded_device_readings", []) and options.get("battery_enabled") and (options.get("battery_soc_entity") or self.ports.options().get("battery_enabled") is True))}

    @property
    def operational_status(self) -> dict[str, Any]:
        from .presentation import operational_status
        options = self.resolved_options()
        result = operational_status(self.optimisation_plan, options[OPT_PLANNING_MODE],
            self.optimisation_missing_inputs, self.ports.utcnow(), options=options,
            validate=self._plan_contract)
        if self._plan_configuration_changed and result["actionable"]:
            result.update(reason="Using the retained schedule; configuration changed, so a manual replan is recommended")
        result["recovering"] = self.ports.recovering()
        result["retry_at"] = None
        return result

    async def async_cached_exchange_status(self) -> dict[str, Any]:
        """Return durable exchange watermarks for the configuration panel."""
        stored = await self._store.async_read()
        return {
            "thermal_slots_accepted_until": stored.get(
                "thermal_slots_accepted_until"
            ),
            "last_optimisation_push": stored.get("last_optimisation_push"),
            "last_optimisation_attempt": stored.get("last_optimisation_attempt"),
            "actuals_accepted_until": stored.get("optimisation_actuals_accepted_until"),
            "execution_replanning": {
                **stored.get("execution_replanning", {}),
                "in_flight": bool((stored.get("optimisation_pending_submission") or
                    stored.get("optimisation_pending_job") or {}).get("execution_replan")),
            },
            "planning_job": (
                {"job_id": stored["optimisation_pending_job"]["job_id"], "state": "pending"}
                if stored.get("optimisation_pending_job") else None
            ),
            "planning_submission": (
                {"snapshot_id": stored["optimisation_pending_submission"]["snapshot_id"], "state": "pending"}
                if stored.get("optimisation_pending_submission") else None
            ),
        }

    async def _statistics_changes(self, entity_ids, start, end, period) -> CounterIntervals:
        """Current observations use the same cleaner as dated native capture."""
        reader = CounterReader(self.ports.history, self._counter_bounds_w)
        result = await reader.changes(entity_ids, start, end, period)
        if reader.open_catch_up and (self._open_catch_up is None or reader.open_catch_up > self._open_catch_up):
            self._open_catch_up = reader.open_catch_up
        return result

    async def _refresh_counter_bounds(self, entities_by_category, devices, stored=None) -> None:
        """Learn what each energy counter's equipment can draw, from evidence the home holds.

        A solar or house meter is bounded by the greatest power its own power
        sensor has ever recorded, the grid meters by the greatest import and
        export the grid power sensor has recorded, a device by that of its
        mapped power sensor, and the battery by its rated charge and discharge
        power. Nothing is configured for this. A counter with no such evidence
        has no bound and is read as before; an unreadable history changes
        nothing either.
        """
        options = self.resolved_options()
        # (counter, power sensor, which extreme of the sensor bounds the counter)
        sensors: set[tuple[str, str, str]] = set()
        for category, option, extreme in (
                ("solar_production", "solar_production_power_entity", "max"),
                ("total_consumption", "house_consumption_power_entity", "max"),
                # Signed: import is positive, export negative.
                ("grid_import", "grid_power_entity", "max"),
                ("grid_export", "grid_power_entity", "min")):
            sensor = options.get(option)
            if isinstance(sensor, str) and "." in sensor:
                sensors.update((counter, sensor, extreme) for counter in entities_by_category.get(category) or ())
        mappings = options.get(OPT_DEVICE_CONTROL_MAPPINGS, {})
        for device in devices:
            mapping = mappings.get(str(device.get("key"))) if isinstance(mappings, dict) else None
            sensor = mapping.get("power") if isinstance(mapping, dict) else None
            if isinstance(sensor, str) and "." in sensor and device.get("statistic_id"):
                sensors.add((str(device["statistic_id"]), sensor, "max"))
        bounds: dict[str, float] = {}
        for category, option in (("battery_charge", OPT_BATTERY_CHARGE_MAX_W),
                                 ("battery_discharge", OPT_BATTERY_DISCHARGE_MAX_W)):
            rating = options.get(option)
            if type(rating) in (int, float) and isfinite(rating) and rating > 0:
                bounds.update((counter, float(rating)) for counter in entities_by_category.get(category) or ())
        now = self.ports.utcnow()
        if stored is None:
            stored = await self._store.async_load() or {}
        ledger = stored["counter_peak_evidence"] = validate_counter_evidence(stored.get("counter_peak_evidence"))
        # Current heating sources use their physical epoch too, including when
        # an energy entity name was reused for replacement hardware.
        from .configuration_schema import shared_devices
        heating_counters = {str(device['statistic_id']) for device in devices
            if device.get('category') == 'heating' and device.get('statistic_id')}
        try:
            thermometers = self._room_thermometers()
            current = heating_history_sources(shared_devices(devices, options), mappings,
                options.get("rooms", {}), self.ports.read_state,
                outdoor_entity=options.get(OPT_OUTDOOR_TEMPERATURE_ENTITY),
                pool_water_entity=options.get(OPT_POOL_WATER_TEMPERATURE_ENTITY), thermometers=thermometers)
            lineage = stored.get("heating_history_sources")
            if lineage is not None:
                lineage = validate_heating_lineage(lineage)
            lineage = with_room_thermometers(lineage, current, thermometers)
            segments = heating_source_segments(current, lineage, now, now + timedelta(microseconds=1))
            exact = {source.energy: source for source in heating_counter_sources(segments[0].sources).values()} if segments else {}
        except (ValueError, TypeError, KeyError) as error:
            # Bad optional room metadata defers only heating qualification.
            # Native capture diagnoses it separately; unrelated grid/solar/
            # house evidence still survives restart and refreshes normally.
            _LOGGER.warning("Historical counter source catalog unavailable: %s", error)
            exact = None
            bounds.update({counter:value for counter,value in self._counter_bounds_w.items()
                if counter in heating_counters})
        descriptors = [(exact or {}).get(counter, CounterSource(counter, sensor, extreme))
            for counter, sensor, extreme in sensors if exact is not None or counter not in heating_counters]
        await refresh_counter_evidence(self.ports.history, ledger, descriptors, now)
        # Retained ledger buckets survive empty/failed reads and app restarts.
        # Explicit pairing changes cannot inherit an unrelated meter's peak.
        for source in descriptors:
            bound = envelope(ledger, source)
            if bound is not None:
                bounds[source.energy] = max(bounds.get(source.energy, 0.0), bound)
        await self._store.async_save(stored)
        self._counter_bounds_w = bounds

    async def _statistics_means(
        self, entity_ids: list[str], start: datetime, end: datetime
    ) -> dict[str, list[tuple[datetime, float]]]:
        """Read recorder five-minute ``mean`` statistics for temperatures.

        The energy path asks for ``change`` in kWh, which no temperature
        entity produces. Measurement sensors are summarised as ``mean``
        instead, and those statistics live as long as ``purge_keep_days``.
        """
        if not entity_ids:
            return {}
        end_utc = end.astimezone(timezone.utc)
        stats = await self.ports.history.statistics(
            start.astimezone(timezone.utc),
            end_utc,
            set(entity_ids),
            "5minute",
            None,
            {"mean"},
        )

        result: dict[str, list[tuple[datetime, float]]] = {}
        for entity_id, rows in stats.items():
            values: list[tuple[datetime, float]] = []
            for row in rows:
                start_value = row.get("start")
                mean = row.get("mean")
                if start_value is None or mean is None:
                    continue
                if isinstance(start_value, datetime):
                    start_utc = start_value.astimezone(timezone.utc)
                else:
                    start_utc = datetime.fromtimestamp(float(start_value), timezone.utc)
                if start_utc >= end_utc:
                    continue
                values.append((start_utc, float(mean)))
            result[entity_id] = values
        return result

    async def _state_history(
        self,
        entity_ids: list[str],
        start: datetime,
        end: datetime,
        *,
        with_attributes: bool,
    ) -> dict[str, list[tuple[datetime, Any, dict[str, Any] | None]]]:
        """Read raw state changes for entities the statistics engine ignores.

        ``input_number`` helpers carry no ``state_class``, so no statistics
        exist for a comfort band, and an actuator's on/off history is not a
        number at all. Both have to come from state changes. Attributes are
        fetched only when a climate entity's ``hvac_action`` is needed, since
        they dominate the row size over a multi-day window.
        """
        if not entity_ids:
            return {}
        return await self.ports.history.states(
            start.astimezone(timezone.utc), end.astimezone(timezone.utc),
            sorted(set(entity_ids)), with_attributes=with_attributes,
        )

    def _room_thermometers(self) -> dict:
        """Each room's dated thermometers. Unreadable lists are as if there were none: every room is read as it was before lists."""
        try:
            return self.ports.room_thermometers() or {}
        except Exception as error:  # History and the catalogue must go on without them.
            _LOGGER.warning("Room thermometer lists unavailable: %s", error)
            return {}

    def _room_groups(self) -> dict:
        """Each room's further thermometers. Unreadable: every room is read from its own sensor alone."""
        try:
            return further_normalised(self.ports.room_thermometer_groups() or {})
        except Exception as error:  # History must go on without them.
            _LOGGER.warning("Room thermometer groups unavailable: %s", error)
            return {}

    def _room_thermometer_steps(self, entities, end) -> dict:
        """Each group source's step as last measured. Never waits for a measurement.

        The step shows only in raw reports, which the Recorder keeps for days,
        not in its statistics, and reading a week of them is slow. So it is
        measured in the background, at most once a day per source, and a
        capture uses what is known: a source whose step is not known yet
        stands by instead of measuring.
        """
        kept = self._room_thermometer_step_record
        for entity in [entity for entity in kept if entity not in entities]:
            del kept[entity]
        due = sorted(entity for entity in entities
                     if entity not in kept or not timedelta(0) <= end - kept[entity]["at"] < timedelta(days=1))
        started = self._room_thermometer_step_reads.get("started")
        # One measurement at a time; one that never reported back is given up on after ten minutes.
        if due and (started is None or not timedelta(0) <= end - started < timedelta(minutes=10)):
            self._room_thermometer_step_reads["started"] = end
            self.ports.spawn(self._measure_room_thermometer_steps(due, end), "shs_room_thermometer_steps")
        return {entity: row["step_c"] for entity, row in kept.items() if type(row.get("step_c")) in (int, float)}

    async def _measure_room_thermometer_steps(self, entities, end) -> None:
        kept = self._room_thermometer_step_record
        try:
            try:
                async with asyncio.timeout(60):
                    history = await self.ports.history.states(end - timedelta(days=7), end, entities, with_attributes=False)
            except (HouseholdReadError, TimeoutError) as error:
                _LOGGER.debug("Room thermometer reports unavailable: %s", error)
                history = None
            for entity in entities:
                known, finest = (kept.get(entity) or {}).get("step_c"), (kept.get(entity) or {}).get("finest_step_c")
                if history is None:
                    # Asked again in a quarter of an hour, not at every capture.
                    kept[entity] = {"at": end - timedelta(days=1) + timedelta(minutes=15), "step_c": known, "finest_step_c": finest}
                    continue
                reports = [numeric_value(state) for _, state, _ in sorted(history.get(entity, ()), key=lambda row: row[0])]
                step, smallest = report_step(reports), finest_step(reports)
                kept[entity] = {"at": end, "step_c": step if step is not None else known,
                                "finest_step_c": smallest if smallest is not None else finest}
        finally:
            self._room_thermometer_step_reads.pop("started", None)

    @property
    def room_observations_supported(self) -> bool:
        return bool(self.data and self.data.get("room_observations") is True and self.data.get("subscription_active"))

    async def async_room_observations(self) -> None:
        """Share room catalogue and completed probe means independently of planning."""
        if not self.room_observations_supported:
            return
        options = self.resolved_options()
        rooms = {key: {"name": name, "source_key": None} for key, name in self.ports.area_names().items()}
        thermometers = self._room_thermometers()
        sources = {}
        for key, bindings in options.get("rooms", {}).items():
            entity = bindings.get("temperature_entity_id")
            if key not in rooms or not entity:
                continue
            rooms[key]["source_key"] = present_key(thermometers, key, entity)
            source = self.ports.read_state(entity)
            if source is not None and source.attributes.get("unit_of_measurement") == "°C":
                sources[key] = entity
        # The dated list travels with the room it describes. A room whose list
        # does not end in its present setting sends none and is read as before.
        for key, room in rooms.items():
            entity = (options.get("rooms", {}).get(key) or {}).get("temperature_entity_id") or None
            listed = room_thermometer_wire(thermometers, key, entity)
            if listed is not None and (entity is None) == (room["source_key"] is None):
                room["thermometers"] = listed
        end = quarter_start(self.ports.utcnow())
        basis = (end, rooms, sources)
        if self._room_observation_basis == basis:
            return
        start = end - timedelta(hours=3)
        try:
            statistics = await self._statistics_means(sorted(set(sources.values())), start, end)
            slots = [
                {"room_key": room, "start": quarter.isoformat(), "temperature_c": temperature}
                for room, entity in sources.items()
                for quarter, temperature in quarter_means(statistics.get(entity, ())).items()
                if start <= quarter < end
            ]
            reply = await self.client.upload_room_observations(rooms, slots)
            if not isinstance(reply.get("connections"), list):
                raise ValueError("The website did not confirm room data storage")
            try:
                # Only a website that reads the rooms' dated thermometers says how many it left out.
                self.ports.room_thermometer_support("thermometer_lists_ignored" in reply)
            except Exception as error:
                _LOGGER.warning("Room thermometer support could not be noted: %s", error)
            if reply.get("readings_ignored"):
                raise ValueError("The website ignored some invalid room temperature readings")
        except (HouseholdReadError, ShsApiError, ValueError) as error:
            self._pipeline_error("room_observations", error)
            return
        self._room_observation_basis = basis
        self._pipeline_error("room_observations", None)

    async def capture_heating_history(
        self, *, bindings: list[HeatingRoomBinding], device_statistics: dict[str, str],
        room_air_probes: dict[str, str], outdoor_entity: str | None,
        start: datetime, end: datetime,
        read_energy, probe_topology=None, peak_statistics=None, probe_keys=None,
        room_groups=None, group_steps=None, reference_since=None, group_memory=None, group_finest=None,
    ) -> HeatingHistoryCapture:
        """Native learning evidence, using the normal counter settlement owner."""
        return await capture_heating_history(
            history=self.ports.history, read_energy=read_energy,
            bindings=bindings, device_statistics=device_statistics,
            room_air_probes=room_air_probes, outdoor_entity=outdoor_entity,
            start=start, end=end, probe_topology=probe_topology, peak_statistics=peak_statistics,
            probe_keys=probe_keys, room_groups=room_groups, group_steps=group_steps, reference_since=reference_since,
            group_memory=group_memory, group_finest=group_finest,
        )

    async def _heating_history_upload(self, options, devices, end, cursor, *, include_history=True, lineage=None, stored=None,
                                      check_hours=None):
        """Capture native heating evidence without modifying legacy actuals.

        ``check_hours`` is the longest stretch of a repair read at once when the
        ledger knows every hour of it: only the hours that differ are uploaded.
        """
        from .configuration_schema import shared_devices
        thermometers = self._room_thermometers()
        further = self._room_groups()
        # Which further thermometers count for each room when. Kept with the
        # cursor like the rooms' own thermometers, for the same reason.
        grouped = further_timeline(further)
        sources = heating_history_sources(
            shared_devices(devices, options), options.get(OPT_DEVICE_CONTROL_MAPPINGS, {}),
            options.get("rooms", {}), self.ports.read_state,
            outdoor_entity=options.get(OPT_OUTDOOR_TEMPERATURE_ENTITY),
            pool_water_entity=options.get(OPT_POOL_WATER_TEMPERATURE_ENTITY), thermometers=thermometers,
            room_groups=grouped)
        if not sources.bindings:
            return None, None, None
        grouped = sources.room_groups
        members = {room: [RoomGroupMember(entry["entity_id"], datetime.fromisoformat(entry["from"]),
                                          datetime.fromisoformat(entry["until"]) if entry.get("until") else None)
                          for entry in further[room]] for room in grouped}
        lineage = validate_heating_lineage(lineage) if lineage is not None else None
        sources = replace(sources, lineage_revision=heating_lineage_revision(sources, lineage))
        # Which thermometer served each room when. Kept with the cursor, so a
        # later change can say from which time history differs.
        dated = room_thermometer_timeline(thermometers, {room: sources.probe_key(room) for room in sources.room_air_probes})
        history_known = lineage is not None
        lineage = with_room_thermometers(lineage, sources, thermometers)
        if stored is None:
            stored = await self._store.async_load() or {}
        if stored.get("heating_power_peaks_supported") is not True:
            # A server that cannot store peaks would accept the intervals and
            # drop them, spending the one re-send of history that fills them.
            sources = replace(sources, peak_device_keys=())
        ledger = stored["counter_peak_evidence"] = validate_counter_evidence(stored.get("counter_peak_evidence"))
        sources = await prepare_heating_counter_evidence(self.ports.history, sources, lineage, ledger, end)
        group_steps = self._room_thermometer_steps({member.entity_id for listed in members.values()
            for member in listed} | {sources.room_air_probes[room] for room in members}, end) if members else {}
        # Read after the steps: a source no longer in a group has been dropped from the record.
        group_finest = {entity: row["finest_step_c"] for entity, row in self._room_thermometer_step_record.items()
                        if type(row.get("finest_step_c")) in (int, float)} if members else {}
        # Durable evidence must precede derived observations, including a
        # partial successful refresh followed by an unavailable source.
        await self._store.async_save(stored)
        previous = cursor.get("rooms", {}) if isinstance(cursor, dict) else {}
        pending = {"rooms": {}, "deferred_rooms": []}
        windows = {}
        # From when the rooms' thermometers differ from those the cursor was
        # written for: unset while no room says, None when from the beginning.
        thermometers_differ = ...
        never = datetime.max.replace(tzinfo=timezone.utc)
        # The rooms that send their own history again from a change of their
        # own thermometers.
        resent_rooms = set()

        def rules_changed(room_cursor, rooms):
            """From when a group's rules other than those a cursor was written under change these rooms.

            A room with further thermometers is formed by the group's rules from
            the time its first further thermometer counts. ``never`` when the
            rules are the same or none of the rooms has a group.
            """
            if room_cursor.get("group_rules") == ROOM_GROUP_RULES_REVISION:
                return never
            starts = [datetime.fromisoformat(since).astimezone(timezone.utc)
                      for room in rooms for since, _, _ in grouped.get(room, [])]
            return min(starts, default=never)

        def own_change(room_cursor, room):
            """From when one room's own thermometers differ from those a cursor was written for.

            ``never`` when they do not, None when from the beginning or unknown.
            """
            before, earlier = room_cursor.get("thermometers"), room_cursor.get("further", {})
            if not isinstance(before, dict) or not isinstance(earlier, dict) or room not in before or room not in dated:
                return None
            own = room_thermometers_changed_from({room: before[room]}, {room: dated[room]})
            # A cursor written before rooms had further thermometers had none.
            regrouped = further_changed_from({room: earlier.get(room, [])}, {room: grouped.get(room, [])})
            return None if own is None or regrouped is None else min(own, regrouped, rules_changed(room_cursor, [room]))

        prepared = []
        for binding in sources.bindings:
            room_sources = sources.for_room(binding)
            room_cursor = previous.get(binding.room_key)
            # Only the rooms' thermometers changed since this cursor. A room
            # whose own thermometers changed sends its history again from the
            # change, and nothing before it. Every other room goes on from
            # where it was: what a room sent of the house around it is not
            # sent again because a thermometer elsewhere changed. Anything
            # else that differs sends the retained history again, as before.
            if (isinstance(room_cursor, dict) and room_cursor.get("signature") != room_sources.signature
                    and room_cursor.get("steady") == room_sources.steady_signature and "thermometers" in room_cursor):
                differs = room_thermometers_changed_from(room_cursor["thermometers"], dated)
                regrouped = further_changed_from(room_cursor.get("further", {}), grouped)
                differs = None if differs is None or regrouped is None else min(differs, regrouped, rules_changed(room_cursor, grouped))
                thermometers_differ = (differs if thermometers_differ is ... else
                    None if differs is None or thermometers_differ is None else min(thermometers_differ, differs))
                own = own_change(room_cursor, binding.room_key)
                if own is not None:
                    resumed = dict(room_cursor, signature=room_sources.signature)
                    try:
                        accepted = datetime.fromisoformat(str(room_cursor.get("accepted_until"))).astimezone(timezone.utc)
                        resumed["accepted_until"] = min(accepted, own).isoformat()
                    except (ValueError, TypeError, OverflowError):
                        resumed = None
                    if resumed is not None:
                        room_cursor = resumed
                        if own != never:
                            resent_rooms.add(binding.room_key)
            prepared.append((binding, room_sources, room_cursor))

        def behind(room_sources, room_cursor):
            """Whether a room has earlier readings to send before it reaches the present."""
            if not isinstance(room_cursor, dict) or room_cursor.get("signature") != room_sources.signature:
                return False
            try:
                accepted = datetime.fromisoformat(str(room_cursor.get("accepted_until"))).astimezone(timezone.utc)
            except (ValueError, TypeError):
                return False
            return accepted < end - timedelta(hours=3)

        # A room catching up shares each upload with the others that are, not
        # with every room of the home: one room alone moves in longer steps.
        catching_up = sum(1 for _, room_sources, room_cursor in prepared if behind(room_sources, room_cursor))
        for binding, room_sources, room_cursor in prepared:
            recent_start, recent_end = (heating_recent_window(room_sources, room_cursor, end, room_count=catching_up, most=12)
                if behind(room_sources, room_cursor) else heating_recent_window(
                room_sources, room_cursor, end, room_count=len(sources.bindings)))
            windows.setdefault((recent_start, recent_end), []).append(binding)
            next_cursor = {"source_key": binding.source_key, "signature": room_sources.signature,
                           "steady": room_sources.steady_signature, "thermometers": dated, "further": grouped,
                           "group_rules": ROOM_GROUP_RULES_REVISION,
                           "accepted_until": recent_end.isoformat(),
                           "before": room_cursor["before"] if isinstance(room_cursor, dict)
                           and room_cursor.get("signature") == room_sources.signature
                           and isinstance(room_cursor.get("before"), str) else recent_start.isoformat()}
            window = heating_history_window(room_sources, room_cursor, end,
                room_count=len(sources.bindings)) if include_history and history_known else None
            if window:
                windows.setdefault(window, []).append(binding)
                next_cursor["before"] = window[0].isoformat()
            pending["rooms"][binding.room_key] = next_cursor
        if thermometers_differ is ...:
            thermometers_differ = None
        rows, probe_rows = {}, {}
        old_evidence = cursor.get("probe_evidence", {}) if isinstance(cursor, dict) else {}
        evidence = dict(old_evidence)
        probe_repair_windows(evidence)
        topology = {}
        topology_available = False
        try:
            # Resolve the complete configured source roster, not just this
            # chunk's epochs, so the fingerprint stays stable while paging.
            # A room's further thermometers are part of the roster: one that
            # joins a room changes what the room's readings are from then on.
            topology = await self.ports.history.probe_sources(set(sources.room_air_probes.values()) |
                {row["observed_temperature_entity_id"] for row in matching_heating_assignments(sources, lineage)} |
                {member.entity_id for listed in members.values() for member in listed})
            signature = sha256(json.dumps(topology, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            topology_available = True
            parts = {entity: sha256(json.dumps(facts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                     for entity, facts in topology.items()}
            # From when each room's own thermometers differ from those the
            # home's thermometer readings were last sent for (None: from the
            # beginning). Kept with those readings and not with a room's own
            # cursor, so a room whose sending is held up cannot ask again.
            recorded = evidence.get("timelines")
            changed_rooms = {}
            if isinstance(recorded, dict):
                seen = recorded.get("thermometers"), recorded.get("further")
                for room in {*dated, *grouped, *(part for listed in seen if isinstance(listed, dict) for part in listed)}:
                    at = own_change(recorded, room)
                    if at != never:
                        changed_rooms[room] = at
            evidence["timelines"] = {"thermometers": dated, "further": grouped, "group_rules": ROOM_GROUP_RULES_REVISION}
            # A room that sends its own history again from the change sends the
            # home's thermometer readings for that time with it. A room with a
            # thermometer and no heater sends no history of its own, so a
            # change there has those readings read again for the home.
            uncovered = {room: at for room, at in changed_rooms.items() if room not in resent_rooms}
            same_roster = signature == evidence.get("topology_signature")
            if previous and (not same_roster or uncovered):
                whole = end.replace(minute=0, second=0, microsecond=0)
                repair_from = whole - timedelta(days=400)
                known = evidence.get("topology_parts")
                if same_roster:
                    if all(at is not None for at in uncovered.values()):
                        repair_from = max(repair_from, min(whole, min(uncovered.values()).replace(minute=0, second=0, microsecond=0)))
                # A thermometer that joined or left a room at a known time, with
                # every other sensor as it was, changes no evidence before then.
                elif (thermometers_differ is not None and isinstance(known, dict)
                        and all(parts[entity] == known[entity] for entity in parts.keys() & known.keys())):
                    repair_from = max(repair_from, min(whole, thermometers_differ.replace(minute=0, second=0, microsecond=0)))
                covered = bool(changed_rooms) and not uncovered
                if repair_from < whole and not covered:
                    history_repair.queue(evidence, history_repair.REPAIR, repair_from.isoformat(), whole.isoformat(), end)
            evidence["topology_signature"] = signature
            evidence["topology_parts"] = parts
        except HouseholdReadError as error:
            _LOGGER.warning("Heating probe topology unavailable: %s", error)
        repair_window = baseline_window = None
        if include_history and topology_available:
            hours = max(1, min(24, 256 // (4 * len(sources.bindings))))
            repair_ledger = self._history_ledger
            await repair_ledger.load()
            whole = end.replace(minute=0, second=0, microsecond=0)
            # The baseline is read by the history drain alone, never by the
            # routine exchange, which has planning to finish in its time.
            if (check_hours and not len(repair_ledger) and "ledger_baseline" not in evidence
                    and not history_repair.windows(evidence, history_repair.REPAIR)
                    and history_repair.rooms_settled(cursor, end)):
                # Once: read the retained history through to learn what this
                # backend holds, uploading nothing (history_repair.py).
                history_repair.queue(evidence, history_repair.BASELINE, (whole - timedelta(days=400)).isoformat(),
                                     (whole - timedelta(days=history_repair.RECENT_DAYS)).isoformat(), end)
                evidence["ledger_baseline"] = end.isoformat()
            longest = max(hours, check_hours or hours)
            repair = next_probe_repair(evidence, end, hours)
            if repair:
                longer = next_probe_repair(evidence, end, longest) if longest > hours else None
                if longer and repair_ledger.covers(*longer):
                    repair = longer
                repair_window = [repair[0].isoformat(), repair[1].isoformat()]
            elif check_hours:
                repair = history_repair.next_window(evidence, history_repair.BASELINE, end, longest)
                if repair:
                    baseline_window = [repair[0].isoformat(), repair[1].isoformat()]
            if repair:
                windows.setdefault(repair, []).extend(sources.bindings)
        pending["probe_evidence"] = evidence
        failed_windows = []
        pending["probe_capture"] = {"windows":[[start.isoformat(),finish.isoformat()] for start,finish in windows],
            "read_failed_windows":failed_windows, "repair_window":repair_window,
            **({"baseline_window": baseline_window} if baseline_window else {})}
        segments = [(segment, {binding.room_key for binding in bindings}, [start.isoformat(),finish.isoformat()])
            for (start, finish), bindings in windows.items()
            for segment in heating_source_segments(sources, lineage, start, finish)]
        dated_lists = room_thermometer_lists(thermometers)
        assigned = matching_heating_assignments(sources, lineage) if members else []

        def serving_since(room, entity, at):
            """When the sensor that reads the room in this stretch began to: nothing it read before says anything about this room."""
            for row in assigned:
                if (row["room_key"] == room and row["observed_temperature_entity_id"] == entity
                        and datetime.fromisoformat(row["valid_from"]) <= at < datetime.fromisoformat(row["valid_to"])):
                    since = datetime.fromisoformat(row["valid_from"])
                    return since if since.year > 1900 else None
            entries = [entry for entry in dated_lists.get(room, []) if entry.get("entity_id") == entity and entry.get("from")]
            return datetime.fromisoformat(entries[-1]["from"]) if entries else None

        statuses = {}
        # Rooms sharing a cursor share Recorder reads. A rejected source can
        # retry its own range while accepted rooms continue the backfill.
        for segment, selected_rooms, window in segments:
            resolved = segment.sources
            reader, pending_devices = qualified_heating_reader(self.ports.history, resolved, ledger)
            deferred = {binding.room_key for binding in resolved.bindings
                if binding.room_key in selected_rooms and pending_devices.intersection(binding.device_keys)}
            pending["deferred_rooms"] = sorted(set(pending["deferred_rooms"]) | deferred)
            bindings = [binding for binding in resolved.bindings
                if binding.room_key in selected_rooms and binding.room_key not in deferred]
            captured = await self.capture_heating_history(
                bindings=bindings, device_statistics={key: resolved.device_statistics[key]
                    for binding in bindings for key in binding.device_keys if key in resolved.device_statistics},
                room_air_probes=resolved.room_air_probes, outdoor_entity=resolved.outdoor_entity,
                probe_keys=resolved.probe_keys, room_groups=members, group_steps=group_steps, group_finest=group_finest,
                group_memory=self._room_group_memory,
                reference_since={room: serving_since(room, resolved.room_air_probes[room], segment.start)
                                 for room in members if room in resolved.room_air_probes},
                start=segment.start, end=segment.end, probe_topology=topology, read_energy=reader.changes,
                peak_statistics={key: entity for key, entity in resolved.peak_statistics.items()
                                 if any(key in binding.device_keys for binding in bindings)})
            for row in captured.observations:
                rows[(row["room_key"],row["source_key"],row["start"],row["duration_s"])] = row
            if (not topology_available or captured.diagnostics.get("probe_evidence_read_failures")
                    or captured.diagnostics.get("peak_read_failures")):
                if window not in failed_windows:
                    failed_windows.append(window)
            for row in captured.probe_observations:
                probe_rows[(row["start"], row["duration_s"])] = row
            for room, status in (getattr(captured, "room_groups", None) or {}).items():
                if room not in statuses or status["at"] > statuses[room]["at"]:
                    statuses[room] = status
        # What the newest interval of each room was formed from, for its settings and warnings.
        latest = {room: status if room not in self.room_thermometer_group_status
                  or status["at"] >= self.room_thermometer_group_status[room]["at"] else self.room_thermometer_group_status[room]
                  for room, status in statuses.items()}
        latest = {**{room: status for room, status in self.room_thermometer_group_status.items() if room in members}, **latest}
        if latest != self.room_thermometer_group_status:
            self.room_thermometer_group_status.clear()
            self.room_thermometer_group_status.update(latest)
            self.ports.publish()
        rows, probe_rows = list(rows.values()), list(probe_rows.values())
        check = repair_window or baseline_window
        if check:
            # Only the hours that differ from what this backend confirmed are uploaded.
            others = [window for window in pending["probe_capture"]["windows"] if window != check]
            hours = history_repair.checked_hours(check, others, end)
            prints = history_repair.hour_fingerprints(rows, probe_rows, hours)
            same = {at for at, value in prints.items()
                    if baseline_window or self._history_ledger.known(at) == value}
            rows, probe_rows = history_repair.without_hours(rows, same), history_repair.without_hours(probe_rows, same)
            pending["repair_check"] = {"window": check, "baseline": bool(baseline_window), "checked": len(hours),
                                       "unchanged": len(same), "sent": len(hours) - len(same)}
            pending["repair_ledger"] = prints
        return rows, probe_rows, pending

    async def settle_history_check(self, cursor, result, probes, pending, end):
        """After an upload: count the check and remember what the backend now holds for its hours."""
        check = (pending or {}).get("repair_check")
        if not check or not isinstance(cursor, dict) or not history_repair.acknowledged(result, probes, pending):
            return cursor
        cursor = dict(cursor, probe_evidence=history_repair.progress(cursor.get("probe_evidence") or {}, check, self.ports.utcnow()))
        await self._history_ledger.commit(pending.get("repair_ledger") or {}, end)
        self.note_history_repair(cursor["probe_evidence"], check)
        return cursor

    def note_history_repair(self, evidence, check=None):
        """Keep the sensor and the log up to date with what is still outstanding."""
        view = history_repair.status(evidence, len(self._history_ledger) if self._history_ledger.hours is not None else None)
        if check:
            _LOGGER.info("History repair: %s days outstanding%s; checked %s hours from %s, %s unchanged, %s sent",
                         view["outstanding_days"],
                         f", baseline {view['baseline_outstanding_days']} days" if view["baseline_outstanding_days"] else "",
                         check["checked"], check["window"][0], check["unchanged"], check["sent"])
        if view == self.history_repair:
            return
        self.history_repair = view
        now = self.ports.utcnow().timestamp()
        # At most every half minute while it moves; at once when nothing is left.
        if now - self._history_repair_published >= 30 or not (view["outstanding_days"] or view["baseline_outstanding_days"]):
            self._history_repair_published = now
            self.ports.publish()

    async def _outdoor_temperature_quarters(
        self, options: dict[str, Any], start: datetime, end: datetime
    ) -> dict[datetime, float]:
        """Measured outdoor temperature on the quarter grid, when configured."""
        entity_id = options.get(OPT_OUTDOOR_TEMPERATURE_ENTITY)
        if not entity_id:
            return {}
        statistics = await self._statistics_means([entity_id], start, end)
        return quarter_means(statistics.get(entity_id, []))

    async def _house_temperature_quarters(
        self, options: dict[str, Any], start: datetime, end: datetime, *, devices=()
    ) -> dict[datetime, float]:
        """The same configured room-air boundary used by native learning."""
        probes = configured_room_air_probes(options.get("rooms", {}),
            (options.get(OPT_OUTDOOR_TEMPERATURE_ENTITY), options.get(OPT_POOL_WATER_TEMPERATURE_ENTITY)))
        if not probes:
            return {}
        stored = await self._store.async_read() or {}
        lineage = stored.get("heating_history_sources")
        from .configuration_schema import shared_devices
        thermometers = self._room_thermometers()
        sources = (heating_history_sources(shared_devices(devices, options),
            options.get(OPT_DEVICE_CONTROL_MAPPINGS, {}), options.get("rooms", {}), self.ports.read_state,
            outdoor_entity=options.get(OPT_OUTDOOR_TEMPERATURE_ENTITY),
            pool_water_entity=options.get(OPT_POOL_WATER_TEMPERATURE_ENTITY), thermometers=thermometers) if devices else
            HeatingHistorySources([], {}, probes, options.get(OPT_OUTDOOR_TEMPERATURE_ENTITY),
                probe_keys={room: key for room, entity in probes.items()
                    if (key := present_key(thermometers, room, entity)) != sha256(entity.encode()).hexdigest()}))
        lineage = with_room_thermometers(lineage, sources, thermometers)
        result = {}
        for segment in heating_source_segments(sources, lineage, start, end):
            areas = {entity: room for room, entity in sorted(segment.sources.room_air_probes.items())}
            statistics = await self._statistics_means(sorted(areas), segment.start, segment.end)
            result.update(house_temperature_quarters(
                {entity: quarter_means(rows) for entity, rows in statistics.items()}, areas))
        return result

    async def _outdoor_forecast(
        self, options: dict[str, Any], horizon: list[datetime]
    ) -> tuple[dict[datetime, float], str | None]:
        """Resample the weather provider's hourly forecast onto planning slots.

        Modern Home Assistant serves forecasts from ``weather.get_forecasts``
        rather than a ``forecast`` attribute, so this asks the service and
        never reads a stale attribute copy.
        """
        entity_id = options.get(OPT_WEATHER_FORECAST_ENTITY)
        if not entity_id or not horizon:
            return {}, None
        try:
            entries = await self.ports.history.hourly_forecast(entity_id)
        except HouseholdReadError as err:
            _LOGGER.debug("Outdoor forecast unavailable from %s: %s", entity_id, err)
            return {}, None

        records: list[tuple[datetime, float]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            when = entry.get("datetime")
            temperature = entry.get("temperature")
            if not isinstance(when, str) or temperature is None:
                continue
            try:
                moment = datetime.fromisoformat(when.replace("Z", "+00:00"))
            except ValueError:
                continue
            if moment.tzinfo is None:
                continue
            records.append((moment, float(temperature)))
        if not records:
            return {}, None
        return interpolate_hourly_forecast(records, horizon), entity_id

    async def _thermal_quarters(
        self,
        options: dict[str, Any],
        devices: list[dict[str, Any]],
        start: datetime,
        end: datetime,
        room_history: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Build complete quarter-hour thermal observations for every zone.

        ``room_history`` maps each room to the earliest quarter already sent
        for it. A room that is new, or not yet sent back to
        ``THERMAL_ROOM_HISTORY_HOURS``, also gets its older quarters in the room
        left in this push, newest first. The shared upload watermark cannot do
        this: it follows the outdoor rows a pool home sends every push, so a
        room mapped later would otherwise start with an hour of history and
        wait days for enough to fit. Where each room has got to is left in
        ``pending_room_history``, to be kept once the website accepts the push.
        """
        from .configuration_schema import shared_devices
        self.pending_room_history = None
        zones = thermal_zone_inputs(
            shared_devices(devices, options), options.get(OPT_DEVICE_CONTROL_MAPPINGS, {}),
        )
        if start >= end:
            return []
        await self._check_room_temperature_flatlines(zones, end)
        if not zones:
            # No room is modelled here, but the pool still loses heat to the
            # same air and its fit needs that series. Outdoor temperature is a
            # home-level observation, so it is recorded on its own rather than
            # riding along on zones this home does not have.
            outdoor_only = await self._outdoor_temperature_quarters(
                options, start, end
            )
            if not outdoor_only:
                return []
            return build_thermal_slots({}, outdoor_only)[-MAX_THERMAL_SLOTS_PER_PUSH:]

        slots = (await self._zone_thermal_slots(
            options, devices, zones, start, end, outdoor=True
        ))[-MAX_THERMAL_SLOTS_PER_PUSH:]
        if room_history is None:
            return slots
        floor = end - timedelta(hours=THERMAL_ROOM_HISTORY_HOURS)
        sent_from = {}
        # The house is sent back a week like a room, so rooms can learn from
        # it on the next refit instead of a week later.
        for key in [*zones, HOUSE_HISTORY_KEY]:
            try:
                sent_from[key] = datetime.fromisoformat(room_history[key]).astimezone(timezone.utc)
            except (KeyError, TypeError, ValueError):
                sent_from[key] = start.astimezone(timezone.utc)
        behind = {key: value for key, value in sent_from.items() if value > floor}
        room = MAX_THERMAL_SLOTS_PER_PUSH - len(slots)
        if behind and room > 0:
            history_end = max(behind.values())
            history_start = max(floor, history_end - SLOT * room)
            # The outdoor rows for these quarters were sent when they were
            # current. Sending them again would only ask for their sunshine again.
            history = await self._zone_thermal_slots(
                options, devices, {key: zones[key] for key in behind if key in zones},
                history_start, history_end, outdoor=False,
                house=HOUSE_HISTORY_KEY in behind,
            )
            slots = merge_thermal_slots(slots, history)
            for key in behind:
                sent_from[key] = min(sent_from[key], history_start)
        self.pending_room_history = {key: value.isoformat() for key, value in sent_from.items()}
        return slots

    async def _check_room_temperature_flatlines(self, zones, end):
        """Use recorded value variation for advice, independent of report age."""
        entities = {zone["temperature_entity_id"] for zone in zones.values()}
        end = end.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        start = end - timedelta(hours=ROOM_TEMPERATURE_FLATLINE_HOURS)
        previous = self._flat_room_temperatures
        try:
            # Recorder diagnostics must leave the routine exchange time to finish.
            async with asyncio.timeout(3):
                history = await self.ports.history.statistics(start, end, entities, "hour", None, {"min", "max"}) if entities else {}
        except (HouseholdReadError, TimeoutError) as error:
            _LOGGER.debug("Room temperature diagnostics unavailable: %s", error)
            current = {entity: value for entity, value in previous.items() if entity in entities}
        else:
            current = {entity: value for entity in entities
                       if (value := flat_room_temperature(history.get(entity, ()), end)) is not None}
        if current != previous:
            self._flat_room_temperatures = current
            self.ports.publish()

    async def _zone_thermal_slots(
        self,
        options: dict[str, Any],
        devices: list[dict[str, Any]],
        zones: dict[str, dict[str, Any]],
        start: datetime,
        end: datetime,
        *,
        outdoor: bool,
        house: bool | None = None,
    ) -> list[dict[str, Any]]:
        """Thermal rows for ``zones`` over one window.

        The house temperature rides with the outdoor rows unless ``house`` says
        otherwise: the history window sends it alone while the house catches up.
        """
        temperature_entities = sorted(
            {zone["temperature_entity_id"] for zone in zones.values()}
        )
        helper_entities = sorted({
            entity
            for zone in zones.values()
            for entity in (zone.get("setpoint_entity_id"),)
            if isinstance(entity, str) and entity.strip()
        })
        actuator_entities = sorted(
            {entity for zone in zones.values() for entity in zone["actuator_entity_ids"]}
        )

        temperatures = await self._statistics_means(
            temperature_entities, start, end
        )
        # A setpoint may be a climate entity, whose target lives in an
        # attribute rather than the state, so helpers are read with attributes.
        helper_history = await self._state_history(
            helper_entities, start, end, with_attributes=True
        )
        actuator_history = await self._state_history(
            actuator_entities, start, end, with_attributes=True
        )

        temperature_quarters = {
            entity_id: quarter_means(rows)
            for entity_id, rows in temperatures.items()
        }
        helper_quarters = {
            entity_id: time_weighted_quarters(
                rows, start, end, numeric_value
            )
            for entity_id, rows in helper_history.items()
        }
        actuator_quarters = {
            entity_id: time_weighted_quarters(
                rows, start, end, actuator_value
            )
            for entity_id, rows in actuator_history.items()
        }
        # Cooling is not modelled, only detected. A quarter spent cooling is
        # excluded from training rather than read as a heater that somehow
        # made the room colder.
        cooling_quarters = {
            entity_id: time_weighted_quarters(
                rows, start, end, cooling_value
            )
            for entity_id, rows in actuator_history.items()
        }

        # Heater meters say what was actually drawn and outlive the actuator
        # history, so they decide duty wherever they cover the quarter.
        statistic_by_key = self._device_statistics(devices)
        metered = await self._statistics_changes(sorted({
            statistic_by_key[device_key]
            for zone in zones.values() for device_key in zone["device_keys"]
            if device_key in statistic_by_key
        }), start, end, "5minute")
        device_quarters = self._device_changes(statistic_by_key, metered)
        rated = {str(device["key"]): device.get("active_power_w") for device in devices}

        series: dict[str, dict[str, dict[datetime, float]]] = {}
        for key, zone in zones.items():
            ratings = [rated.get(device_key) for device_key in zone["device_keys"]]
            metered_duty = energy_duty(
                device_quarters, zone["device_keys"],
                sum(ratings) if all(isinstance(value, (int, float)) for value in ratings) else None,
            )
            duties: dict[datetime, list[float]] = {}
            cooling: dict[datetime, list[float]] = {}
            for entity_id in zone["actuator_entity_ids"]:
                for slot, duty in actuator_quarters.get(entity_id, {}).items():
                    duties.setdefault(slot, []).append(duty)
                for slot, duty in cooling_quarters.get(entity_id, {}).items():
                    cooling.setdefault(slot, []).append(duty)
            # Several actuators serving one zone are one zone-level demand.
            # Averaging keeps the value a fraction of the quarter rather than
            # a count of running heaters.
            zone_series: dict[str, dict[datetime, float]] = {
                "room_temperature_c": temperature_quarters.get(
                    zone["temperature_entity_id"], {}
                ),
                "actuator_duty": {
                    **{
                        slot: round(sum(values) / len(values), 4)
                        for slot, values in duties.items()
                        if len(values) == len(zone["actuator_entity_ids"])
                    },
                    **metered_duty,
                },
                # Any actuator cooling taints the whole zone-quarter, so this
                # is a maximum rather than a mean.
                "cooling_duty": {
                    slot: round(max(values), 4)
                    for slot, values in cooling.items()
                    if max(values) > 0
                },
            }
            for field, mapping_key in (("setpoint_c", "setpoint_entity_id"),):
                entity_id = zone.get(mapping_key)
                if isinstance(entity_id, str) and entity_id.strip():
                    zone_series[field] = helper_quarters.get(entity_id, {})
            series[key] = zone_series

        temperatures_outdoor = await self._outdoor_temperature_quarters(options, start, end) if outdoor else {}
        temperatures_house = (await self._house_temperature_quarters(options, start, end, devices=devices)
                              if (outdoor if house is None else house) else {})
        return build_thermal_slots(series, temperatures_outdoor, temperatures_house)

    async def _pool_quarters(
        self, options: dict[str, Any], start: datetime, end: datetime
    ) -> list[dict[str, Any]]:
        """Quarter-hour pool water temperature, when the sensor is mapped.

        This is the training series for the pool's loss coefficient and its
        heat pump's COP against air temperature. Neither is asked for at
        commissioning, and neither can be fitted without it. The pool heater's
        energy is already stored server-side; outdoor temperature is pushed by
        ``_thermal_quarters``, which records it for a home with no room zones
        too, because this fit is the one consumer that needs it without them.
        """
        entity_id = options.get(OPT_POOL_WATER_TEMPERATURE_ENTITY)
        if not isinstance(entity_id, str) or not entity_id.strip():
            return []
        if start >= end:
            return []
        means = await self._statistics_means([entity_id], start, end)
        quarters = quarter_means(means.get(entity_id, []))
        return [
            {
                "start": slot.isoformat(),
                "water_temperature_c": round(value, 3),
                "quality": {
                    "aggregation": "mean_of_recorder_5minute_means",
                    "duration_seconds": 900,
                },
            }
            for slot, value in sorted(quarters.items())
        ][-MAX_THERMAL_SLOTS_PER_PUSH:]

    async def _daily_changes(
        self, entity_ids: list[str], start: datetime, end: datetime
    ) -> dict[str, dict[str, float]]:
        """Return ``{local_date: {entity_id: change_kwh}}``."""
        stats = await self._statistics_changes(entity_ids, start, end, "day")
        per_day: dict[str, dict[str, float]] = {}
        for entity_id, rows in stats.items():
            for start_utc, change in rows:
                day = start_utc.astimezone(self.ports.home().timezone).date().isoformat()
                per_day.setdefault(day, {})[entity_id] = change
        return per_day

    async def _hourly_grid_readings(
        self,
        entities_by_category: dict[str, list[str]],
        start: datetime,
        end: datetime,
    ) -> list[HourlyGridReading]:
        """Sum grid import/export sensor changes into tariff-hour readings."""
        import_entities = entities_by_category.get("grid_import", [])
        export_entities = entities_by_category.get("grid_export", [])
        if not import_entities:
            return []
        all_entities = sorted(set(import_entities) | set(export_entities))
        stats = await self._statistics_changes(all_entities, start, end, "hour")
        import_by_hour: dict[datetime, float] = {}
        export_by_hour: dict[datetime, float] = {}
        for entity_id in import_entities:
            for timestamp, change in stats.get(entity_id, []):
                import_by_hour[timestamp] = import_by_hour.get(timestamp, 0.0) + change
        for entity_id in export_entities:
            for timestamp, change in stats.get(entity_id, []):
                export_by_hour[timestamp] = export_by_hour.get(timestamp, 0.0) + change
        # Energy a meter carried across hours Recorder has no row for. It is
        # kept apart from the measured hours: only local billing may use it.
        carried = getattr(stats, "bridged", {})
        bridged = [
            BridgedGridEnergy(first, last, **{field: energy})
            for field, entities in (("import_kwh", import_entities), ("export_kwh", export_entities))
            for entity_id in entities
            for first, last, energy in carried.get(entity_id, ())
        ]
        return HourlyGridReadings((
            HourlyGridReading(
                start=timestamp,
                import_kwh=change,
                export_kwh=export_by_hour.get(timestamp, 0.0),
            )
            for timestamp, change in sorted(import_by_hour.items())
        ), bridged)

    @staticmethod
    def _supplier_sweep_start(
        stored: dict[str, Any], catalog_hash: str | None, today_start: datetime
    ) -> tuple[datetime, bool]:
        """How far back to re-price supplier cost, and whether that is a deep pass.

        Normally the current month and the one before it: that is the window an
        arriving invoice gets reconciled against, and recomputing it every night
        repairs any day a failed push left behind. Once — and again whenever the
        tariff catalogue changes, so both halves of the bill move together — it
        sweeps the whole retained history instead, which is what recovers months
        that predate the feature.
        """
        deep_sweep = (
            not stored.get("supplier_costs_backfilled")
            or stored.get("supplier_costs_catalog_hash") != catalog_hash
        )
        if deep_sweep:
            return today_start - timedelta(days=SUPPLIER_BACKFILL_MAX_DAYS), True
        first_of_month = today_start.replace(day=1)
        return (first_of_month - timedelta(days=1)).replace(day=1), False

    async def _supplier_daily_costs(
        self,
        entities_by_category: dict[str, list[str]],
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        """Value each hour's grid energy at that hour's supplier price.

        The grid tariff never covers the energy itself, so this is the missing
        half of what a day actually cost. Pricing hour by hour rather than on a
        daily average is the whole point: consumption correlates with price.
        """
        readings = await self._hourly_grid_readings(entities_by_category, start, end)
        if not readings:
            return []

        current_catalog = self.supplier_prices
        if current_catalog is None:
            # Startup history and the periodic cloud refresh run independently.
            # An empty cache is not evidence that there is nothing to price.
            current_catalog = await self.client.prices()
            validate_supplier_prices(current_catalog)
        if current_catalog.get("configuration") is None:
            return []
        terms_valid_from = current_catalog.get("terms_valid_from")
        if not isinstance(terms_valid_from, str):
            raise SupplierPriceError("supplier terms have no effective date")
        cursor = max(
            start.astimezone(self.ports.home().timezone).date(),
            date.fromisoformat(terms_valid_from),
        )

        # The edge endpoint deliberately caps one response. Chunking a deep
        # initial backfill keeps memory and public-source load bounded while
        # retaining the exact same server-owned tariff terms for every day.
        last_day = (end.astimezone(self.ports.home().timezone) - timedelta(
            microseconds=1
        )).date()
        hourly_prices: dict[datetime, dict[str, float]] = {}
        while cursor <= last_day:
            chunk_end = min(cursor + timedelta(days=61), last_day)
            payload = await self.client.prices(
                cursor.isoformat(), chunk_end.isoformat()
            )
            validate_supplier_prices(payload)
            hourly_prices.update(hourly_supplier_price_means(payload))
            cursor = chunk_end + timedelta(days=1)

        self._billing_supplier_estimates = bridged_supplier_costs(
            getattr(readings, "bridged", ()), hourly_prices,
            [reading.start for reading in readings if reading.start in hourly_prices],
            self.ports.home().timezone)

        per_day: dict[str, dict[str, float]] = {}
        for reading in readings:
            prices = hourly_prices.get(reading.start)
            if prices is None:
                # No price for this hour: leave the day short rather than
                # valuing energy at a rate that was never quoted.
                continue
            import_price = prices["import"]
            export_price = prices["export"]
            day = reading.start.astimezone(self.ports.home().timezone).date().isoformat()
            totals = per_day.setdefault(
                day,
                {
                    "import_kwh": 0.0,
                    "import_cost_sek": 0.0,
                    "export_kwh": 0.0,
                    "export_credit_sek": 0.0,
                    "priced_hours": 0.0,
                },
            )
            totals["import_kwh"] += reading.import_kwh
            totals["import_cost_sek"] += reading.import_kwh * import_price
            totals["export_kwh"] += reading.export_kwh
            totals["export_credit_sek"] += reading.export_kwh * export_price
            totals["priced_hours"] += 1

        return [
            {
                "date": day,
                "import_kwh": round(totals["import_kwh"], 3),
                "import_cost_sek": round(totals["import_cost_sek"], 2),
                "export_kwh": round(totals["export_kwh"], 3),
                "export_credit_sek": round(totals["export_credit_sek"], 2),
                "priced_hours": int(totals["priced_hours"]),
            }
            for day, totals in sorted(per_day.items())
        ]

    @staticmethod
    def _catalog_hash(catalog: dict[str, Any]) -> str:
        encoded = json.dumps(
            catalog, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode()
        return hashlib.sha256(encoded).hexdigest()

    async def _tariff_calculations(
        self,
        entities_by_category: dict[str, list[str]],
        days_back: int,
        stored: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], str | None, bool]:
        """Calculate affected months, expanding to history after catalogue changes."""
        catalog = self.tariff_catalog
        if catalog is None:
            # Startup history and cloud status refresh run independently.
            # Fetch the required input rather than marking this day's work
            # successful before the status refresh has populated the cache.
            catalog = await self.client.tariff()
            validate_tariff_catalog(catalog)
        catalog_hash = self._catalog_hash(catalog)
        if catalog.get("configuration") is None:
            self.tariff_status = "missing_customer_input"
            self.last_calculation_error = "; ".join(
                missing_input_labels(catalog, self.ports.home().language)
            )
            return [], catalog_hash, True
        if not entities_by_category.get("grid_import"):
            self.tariff_status = "missing_grid_import"
            self.last_calculation_error = "grid_import_sensor_not_configured"
            return [], catalog_hash, True

        try:
            tariff_tz = tariff_timezone(catalog)
            yesterday = datetime.now(tariff_tz).date() - timedelta(days=1)
            first_published = earliest_tariff_date(catalog)
            if first_published is None:
                self.tariff_status = "not_configured"
                self.last_calculation_error = "no_published_tariff_versions"
                return [], catalog_hash, True
        except (KeyError, TypeError, ValueError, TariffError) as err:
            self.tariff_status = "calculation_error"
            self.last_calculation_error = str(err)
            return [], catalog_hash, True
        if first_published > yesterday:
            self.last_calculation_error = None
            self.tariff_status = "configured"
            return [], catalog_hash, True

        catalog_changed = stored.get("tariff_catalog_hash") != catalog_hash
        if catalog_changed:
            first_affected = first_published
        else:
            first_affected = yesterday - timedelta(days=max(1, days_back) - 1)
        query_start_date = date(first_affected.year, first_affected.month, 1)
        # Billing graphs need the previous month even after the monthly reset.
        previous_month = yesterday.replace(day=1) - timedelta(days=1)
        query_start_date = max(first_published.replace(day=1),
                               min(query_start_date, previous_month.replace(day=1)))
        query_start = datetime.combine(query_start_date, time.min, tariff_tz)
        query_end = datetime.combine(yesterday + timedelta(days=1), time.min, tariff_tz)
        readings = await self._hourly_grid_readings(
            entities_by_category, query_start, query_end
        )
        if not readings:
            self.tariff_status = "calculation_error"
            self.last_calculation_error = "hourly_grid_statistics_not_available"
            return [], catalog_hash, True

        months: list[date] = []
        cursor = query_start_date
        last_month = date(yesterday.year, yesterday.month, 1)
        while cursor <= last_month:
            months.append(cursor)
            cursor = date(
                cursor.year + (cursor.month == 12),
                (cursor.month % 12) + 1,
                1,
            )

        # The catalogue reaches further back than any home's recorder history,
        # so months from before this home started logging are simply out of
        # range. Skipping them keeps the status clean instead of reporting a
        # calculation error for every month the customer was never metered.
        months_with_data = {
            (local.year, local.month)
            for local in (
                reading.start.astimezone(tariff_tz) for reading in readings
            )
        }

        calculations: list[dict[str, Any]] = []
        errors: list[str] = []
        for month in months:
            if (month.year, month.month) not in months_with_data:
                continue
            try:
                calculations.append(calculate_month(catalog, readings, month))
            except TariffError as err:
                errors.append(f"{month:%Y-%m}: {err}")
        self.last_calculation_error = "; ".join(errors[-3:]) or None
        self.tariff_status = "calculation_error" if errors else "configured"
        if calculations:
            self.latest_calculation = max(
                calculations, key=lambda value: value["billing_month"]
            )
        # Presentation uses the same tariff engine and recorder read as upload.
        # A billing problem must never interrupt planning or device execution.
        try:
            self._billing_grid_history = grid_cost_history(
                catalog, readings, getattr(readings, "bridged", ()))
        except TariffError as err:
            self._billing_grid_history = []
            _LOGGER.warning("Billing grid history could not be calculated: %s", err)
        return calculations, catalog_hash, True

    async def async_push_days(self, days_back: int) -> None:
        """Compute and upload daily readings plus affected monthly grid costs."""
        async with self._push_lock:
            await self._async_push_days_unlocked(days_back)

    async def _async_push_days_unlocked(self, days_back: int) -> None:
        """Run one serialized reading/calculation upload."""
        try:
            await self._collect_and_push(days_back)
        finally:
            # Every exit path has to reach the sensors, refusals and crashes
            # included. Returning without this leaves them showing whatever
            # they were created with — typically "unknown" after a restart —
            # and hides the very error that explains why.
            self.async_update_listeners()

    async def _collect_and_push(self, days_back: int) -> None:
        """Aggregate the recorder, calculate, and upload in one pass."""
        stored = await self._store.async_load() or {}
        if not self.electricity_cost_history:
            self.electricity_cost_history = stored.get("electricity_cost_history", [])
        self._billing_grid_history = []
        self._billing_supplier_estimates = {}
        entities_by_category = self._configured_entities()
        daily_entities_by_category = {
            category: entities_by_category[category] for category in CATEGORIES
        }
        all_entities = sorted(
            {
                entity
                for values in daily_entities_by_category.values()
                for entity in values
            }
        )

        today_start = self.local_midnight()
        start = today_start - timedelta(days=days_back)
        per_day = await self._daily_changes(all_entities, start, today_start)
        readings, skipped, incomplete = daily_category_readings(
            per_day, daily_entities_by_category
        )
        self.skipped_readings = skipped
        self.incomplete_readings = incomplete
        if skipped:
            _LOGGER.warning(
                "Skipped implausible daily readings, most likely a reset "
                "counter behind one of the mapped sensors: %s",
                "; ".join(skipped),
            )
        if incomplete:
            _LOGGER.warning(
                "Categories left unreported because a mapped meter is silent. "
                "The portal shows no figure at all for these days until the "
                "sensor reports again: %s",
                "; ".join(incomplete),
            )

        calculations, catalog_hash, tariff_attempted = await self._tariff_calculations(
            daily_entities_by_category, days_back, stored
        )
        supplier_sweep_start, deep_sweep = self._supplier_sweep_start(
            stored, catalog_hash, today_start
        )
        supplier_costs_completed = True
        try:
            supplier_costs = await self._supplier_daily_costs(
                daily_entities_by_category, supplier_sweep_start, today_start
            )
        except (ShsApiError, SupplierPriceError, ValueError) as err:
            supplier_costs_completed = False
            supplier_costs = []
            self._pipeline_error('history_pricing', err)
            _LOGGER.warning("Supplier-cost pricing failed: %s", err)
        else:
            self._pipeline_error('history_pricing', None)
        self.supplier_cost_days = len(supplier_costs)
        if self._billing_grid_history and supplier_costs_completed:
            self.electricity_cost_history = electricity_cost_history(
                self._billing_grid_history, supplier_costs, self.ports.home().timezone,
                self._billing_supplier_estimates,
            )
            stored["electricity_cost_history"] = self.electricity_cost_history
            # Local billing remains durable when the cloud upload fails.
            await self._store.async_save(stored)
        if not readings and not calculations and not supplier_costs:
            if tariff_attempted and catalog_hash:
                stored["tariff_catalog_hash"] = catalog_hash
                await self._store.async_save(stored)
            _LOGGER.debug("No daily readings or tariff calculations to push")
            return

        try:
            result = await self.client.push_readings(
                readings, calculations, supplier_costs
            )
        except ShsSubscriptionInactiveError:
            self.last_push_error = "subscription_inactive"
            self._sync_subscription_issue(False)
            _LOGGER.warning("Push refused: subscription inactive")
            return
        except ShsApiError as err:
            self.last_push_error = str(err)
            self._pipeline_error('history_upload', err)
            _LOGGER.warning("Push failed: %s", err)
            return

        self.last_push_error = None
        self._pipeline_error('history_upload', None)
        if per_day:
            self.last_push_date = max(per_day)
            stored["last_push_date"] = self.last_push_date
        if tariff_attempted and catalog_hash:
            stored["tariff_catalog_hash"] = catalog_hash
        if deep_sweep and supplier_costs_completed:
            # Only once the portal has accepted it, so a failed push repeats the
            # sweep rather than marking history done that never landed.
            stored["supplier_costs_backfilled"] = True
            stored["supplier_costs_catalog_hash"] = catalog_hash
        if self.latest_calculation:
            stored["latest_calculation"] = self.latest_calculation
        await self._store.async_save(stored)
        _LOGGER.debug(
            "Pushed %s readings, %s calculations and %s supplier-cost days "
            "(accepted=%s, calculations_accepted=%s, supplier_costs_accepted=%s)",
            len(readings),
            len(calculations),
            len(supplier_costs),
            result.get("accepted"),
            result.get("calculations_accepted"),
            result.get("supplier_costs_accepted"),
        )

    def house_import_limit_w(self):
        """The website's resolved house limit, independent of any plan or setting."""
        value = (self.tariff_catalog or {}).get("grid_import_limit_w")
        if value is None:
            return None
        limit = parse_number(value, "Website house import limit")
        if limit <= 0:
            raise OptimisationInputError("Website house import limit must be positive")
        return limit

    def _optimisation_options(self) -> dict[str, Any]:
        """Resolve defaults and require only capabilities enabled for this home."""
        options = self.resolved_options()
        # The server resolves the owner's chosen limit against the main fuse.
        # Neither the inverter rating nor a retired local setting can replace it.
        options[OPT_GRID_IMPORT_LIMIT_W] = self.house_import_limit_w()
        if not options.get(OPT_GRID_EXPORT_LIMIT_W) and options.get(
            OPT_GRID_IMPORT_LIMIT_W
        ):
            options[OPT_GRID_EXPORT_LIMIT_W] = options[OPT_GRID_IMPORT_LIMIT_W]
        required = [
            OPT_FORECAST_RESOLUTION_MINUTES,
            OPT_GRID_IMPORT_LIMIT_W,
            OPT_GRID_EXPORT_LIMIT_W,
        ]
        entities = self._configured_entities()
        can_derive_total = bool(entities.get("grid_import"))
        if not entities.get("total_consumption") and not can_derive_total:
            required.append("a whole-home meter or Energy Dashboard grid meter")
        if options.get(OPT_BATTERY_SOC_ENTITY) and options.get("device_modes", {}).get("$battery", "monitoring") != "monitoring":
            required.extend([
                OPT_BATTERY_CAPACITY_KWH,
                OPT_BATTERY_CHARGE_MAX_W,
                OPT_BATTERY_DISCHARGE_MAX_W,
                OPT_BATTERY_MIN_SOC,
                OPT_BATTERY_TARGET_SOC,
                OPT_BATTERY_TARGET_IS_HARD,
                OPT_BATTERY_CHARGE_EFFICIENCY,
                OPT_BATTERY_DISCHARGE_EFFICIENCY,
                OPT_BATTERY_EXPORT_RESERVE_SOC,
                OPT_BATTERY_EXPORT_MIN_PRICE,
                OPT_TERMINAL_SOC_MIN,
                OPT_TERMINAL_ENERGY_VALUE,
            ])
        missing = sorted(
            key for key in required
            if options.get(key) is None or options.get(key) == "" or options.get(key) == []
        )
        if options.get(OPT_FORECAST_RESOLUTION_MINUTES) not in (None, 15):
            missing.append("forecast resolution must be 15 minutes")
        labels = {
            "a whole-home meter or Energy Dashboard grid meter": (
                "Home Assistant Energy Dashboard grid meter is not configured"
            ),
            OPT_GRID_IMPORT_LIMIT_W: "Set the house import limit and main fuse in the website home profile",
            OPT_GRID_EXPORT_LIMIT_W: "Grid export limit is not configured",
        }
        self.optimisation_missing_inputs = [
            labels.get(value, value) for value in missing
        ]
        self.optimisation_missing_remedy = REMEDY_SETTING
        self.optimisation_missing_fix = {"kind": "fields", "fields": [
            {"key": (OPT_PREFIX_ENTITIES + "total_consumption" if key == "a whole-home meter or Energy Dashboard grid meter"
                     else OPT_FORECAST_RESOLUTION_MINUTES if key == "forecast resolution must be 15 minutes" else key),
             "message": labels.get(key, key + " is required or invalid")} for key in missing
        ]} if missing else None
        if OPT_GRID_IMPORT_LIMIT_W in missing:
            self.optimisation_missing_fix = {"kind": "website", "path": "/portal/home-profile"}
        self._sync_optimisation_issue()
        if missing:
            raise OptimisationInputError(
                "energy planning setup incomplete: " + "; ".join(self.optimisation_missing_inputs)
            )
        return options

    def _supplier_price_catalog(self):
        price_catalog = self.supplier_prices
        if price_catalog is None:
            reason = self.last_price_error or "supplier price download has not completed"
            raise SupplierPricesUnavailable(f"Supplier prices are unavailable: {reason}")
        if price_catalog.get("configuration") is None:
            raise OptimisationInputError(
                "supplier and price area must be configured on the website",
                fix={"kind": "website", "path": "/portal/settings/energy-tariffs"},
            )
        return price_catalog

    # (saved, raised) while a manual charge override has raised the car's limit.
    ev_override_limit: tuple[float, float] | None = None

    def _planning_entity_payload(self, entity_id: str) -> dict[str, Any]:
        """Planning sees the car's own charge limit, not one an override raised."""
        payload = self._entity_payload(entity_id)
        override = self.ev_override_limit
        if override is not None and entity_id == self.ports.options().get(OPT_EV_TARGET_SOC_ENTITY):
            saved, raised = override
            try:
                if abs(float(payload["state"]) - raised) < 1e-6:
                    payload = {**payload, "state": str(saved)}
            except (TypeError, ValueError):
                pass
        return payload

    def _entity_payload(self, entity_id: str) -> dict[str, Any]:
        state = self.ports.read_state(entity_id)
        if state is None:
            raise OptimisationInputError(f"{entity_id} does not exist", fix={"kind": "entity", "entity_id": entity_id})
        if state.state in ("unknown", "unavailable"):
            raise OptimisationInputError(
                f"{entity_id} is {state.state}", remedy=REMEDY_WAITING, fix={"kind": "entity", "entity_id": entity_id}
            )
        return {
            "entity_id": entity_id,
            "state": state.state,
            "attributes": dict(state.attributes),
            "last_updated": state.last_updated,
            "last_reported": state.last_reported,
        }

    async def _category_quarter_changes(
        self,
        entities_by_category: dict[str, list[str]],
        start: datetime,
        end: datetime,
    ) -> dict[str, list[tuple[datetime, float]]]:
        all_entities = sorted(
            {entity for values in entities_by_category.values() for entity in values}
        )
        statistics = await self._statistics_changes(
            all_entities, start, end, "5minute"
        )
        return self._category_changes(entities_by_category, statistics)

    @staticmethod
    def _category_changes(entities_by_category, statistics):
        result: dict[str, list[tuple[datetime, float]]] = {}
        for category, entity_ids in entities_by_category.items():
            per_entity = [
                dict(statistics.get(entity_id, [])) for entity_id in entity_ids
            ]
            if not per_entity or any(not values for values in per_entity):
                result[category] = []
                continue
            complete_starts = set(per_entity[0]).intersection(
                *(set(values) for values in per_entity[1:])
            )
            result[category] = [
                (timestamp, sum(values[timestamp] for values in per_entity))
                for timestamp in sorted(complete_starts)
            ]
        return result

    def _price_quarters(
        self,
        supplier_payload: dict[str, Any] | None,
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        """All-in quarter prices for a window, or none when either half is out.

        The portal has no historical price of its own and will not derive one,
        because reproducing the grid transfer and energy tax in TypeScript would
        be a second implementation free to drift from the one that actually
        spent the customer's money (ENERGY_OPTIMISATION_ARCHITECTURE.md
        §1.3.7.1). This is the single source.
        """
        if self.tariff_catalog is None or supplier_payload is None:
            return []
        try:
            grid_slots = {
                datetime.fromisoformat(value["start"]): value
                for value in grid_price_forecast(
                    self.tariff_catalog, start, end, 15
                )
            }
        except TariffError as err:
            _LOGGER.debug("Grid prices unavailable for price push: %s", err)
            return []
        window_start = start.astimezone(timezone.utc)
        window_end = end.astimezone(timezone.utc)
        return [
            slot for slot in all_in_price_slots(supplier_payload, grid_slots)
            if window_start
            <= datetime.fromisoformat(slot["start"])
            < window_end
        ]

    async def async_backfill_prices(self, days: int) -> dict[str, Any]:
        """Reprice a historical window and push it to the portal.

        Prices only start accumulating when this integration version ships, and
        a planner being tuned needs the history that already exists to carry a
        cost. Supplier prices are fetched for the requested dates rather than
        taken from the cached forecast, which only covers today and tomorrow;
        grid tariffs are effective-dated and published ahead, so a past quarter
        resolves exactly rather than being estimated.
        """
        if days < 1 or days > PRICE_BACKFILL_MAX_DAYS:
            raise OptimisationInputError(
                f"days must be between 1 and {PRICE_BACKFILL_MAX_DAYS}"
            )
        if self.tariff_catalog is None:
            raise OptimisationInputError(
                "grid tariff catalogue is unavailable", remedy=REMEDY_WAITING
            )
        start_of_today = self.local_midnight()
        start = start_of_today - timedelta(days=days)
        end = quarter_start(self.ports.utcnow())
        pushed = 0
        cursor = start
        # One request per chunk keeps each spot fetch and each push inside the
        # server's own limits; the ingest upsert makes a repeated chunk free.
        while cursor < end:
            chunk_end = min(cursor + timedelta(days=PRICE_BACKFILL_CHUNK_DAYS), end)
            payload = await self.client.prices(
                cursor.astimezone(tariff_timezone(self.tariff_catalog))
                .date().isoformat(),
                (chunk_end - timedelta(seconds=1))
                .astimezone(tariff_timezone(self.tariff_catalog))
                .date().isoformat(),
            )
            validate_supplier_prices(payload)
            slots = self._price_quarters(payload, cursor, chunk_end)
            if slots:
                await self.client.push_optimisation([], None, [], None, slots)
                pushed += len(slots)
            cursor = chunk_end
        self.async_update_listeners()
        return {
            "days": days,
            "from": start.astimezone(timezone.utc).isoformat(),
            "to": end.astimezone(timezone.utc).isoformat(),
            "price_slots_pushed": pushed,
        }

    async def _measured_soc_quarters(
        self,
        start: datetime,
        end: datetime,
    ) -> dict[str, dict[str, float]]:
        """Quarter-hour mean state of charge for the house and vehicle batteries.

        Both are ``measurement`` sensors, so the recorder keeps five-minute
        means for them exactly as it does for temperatures. Reading them here
        is what lets the portal draw a measured SOC line; deriving one from
        charge and discharge energy would be a second battery model, free to
        drift from the one the planner uses.
        """
        options = self.resolved_options()
        devices = await self._prepared_device_inventory(await self._store.async_read())
        wanted = {
            "battery_soc": options.get(OPT_BATTERY_SOC_ENTITY)
                if "$battery" not in options.get("excluded_device_readings", []) else None,
            "ev_soc": options.get(OPT_EV_SOC_ENTITY)
                if any(d.get("category") == "ev_charging" for d in devices) else None,
        }
        entity_ids = sorted({
            entity_id for entity_id in wanted.values()
            if isinstance(entity_id, str) and entity_id
        })
        if not entity_ids:
            return {}
        statistics = await self._statistics_means(entity_ids, start, end)
        by_start: dict[str, dict[str, float]] = {}
        for field, entity_id in wanted.items():
            if not isinstance(entity_id, str) or not entity_id:
                continue
            for moment, value in quarter_means(
                statistics.get(entity_id, [])
            ).items():
                try:
                    fraction = normalized_fraction(value, entity_id)
                except OptimisationInputError:
                    # A sensor briefly reporting something impossible is not a
                    # reason to drop the quarter's energy.
                    continue
                by_start.setdefault(moment.isoformat(), {})[field] = round(fraction, 6)
        return by_start

    async def _actual_quarters(
        self,
        entities_by_category: dict[str, list[str]],
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        changes = await self._category_quarter_changes(
            entities_by_category, start, end
        )
        rows = aggregate_category_changes(changes)
        # Attached to quarters that already carry energy: a row of nothing but
        # a battery level has no measurement the portal can use.
        soc_by_start = await self._measured_soc_quarters(start, end)
        for row in rows:
            row.update(soc_by_start.get(row["start"], {}))
        return self._complete_actual_quarters(rows, entities_by_category)

    def _complete_actual_quarters(self, rows, entities_by_category):
        """Reconstruct the measured load before applying sharing exclusions."""
        configured = {
            category for category, values in entities_by_category.items() if values
        }
        balance = {
            "grid_import": ("grid_import_kwh", 1),
            "solar_production": ("solar_production_kwh", 1),
            "battery_discharge": ("battery_discharge_kwh", 1),
            "grid_export": ("grid_export_kwh", -1),
            "battery_charge": ("battery_charge_kwh", -1),
        }
        for row in rows:
            if row.get("total_load_kwh") is not None:
                continue
            required = [
                field for category, (field, _sign) in balance.items()
                if category in configured
            ]
            if "grid_import_kwh" not in required or any(
                field not in row for field in required
            ):
                continue
            total = sum(
                float(row[field]) * sign
                for category, (field, sign) in balance.items()
                if category in configured
            )
            row["total_load_kwh"] = round(max(0.0, total), 6)
        if "$battery" in self.ports.options().get("excluded_device_readings", []):
            for row in rows:
                for field in ("battery_soc", "battery_charge_kwh", "battery_discharge_kwh"):
                    row.pop(field, None)
        return rows

    async def _device_actual_quarters(
        self,
        devices: list[dict[str, Any]],
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        """Return complete per-device Energy Dashboard quarters.

        A pool or variable-power device's quarters also carry its power setting
        and metered heat, so the website learns both from the same quarters.
        """
        statistic_by_key = self._device_statistics(devices)
        observed = self._device_observations(devices)
        heat = {key: entry["heat"] for key, entry in observed.items() if "heat" in entry}
        statistics = await self._statistics_changes(
            sorted(set(statistic_by_key.values()) | set(heat.values())), start, end, "5minute"
        )
        quarters = self._device_changes(statistic_by_key, statistics)
        bindings = self._weather_heating_bindings(devices)
        if bindings:
            try:
                history = await self._state_history(
                    [entity for entity, _ in bindings.values()], start, end, with_attributes=True
                )
            except HouseholdReadError as err:
                _LOGGER.debug("Heating activity unavailable for weather learning: %s", err)
            else:
                # A unit whose activity was read says what was found for each
                # quarter, heating or not. One Recorder did not answer for says
                # nothing, and the website keeps what it already has.
                heating = {key: heating_quarters(entity, history[entity], start, end)
                           for key, (entity, _) in bindings.items() if entity in history}
                for row in quarters:
                    evidence = {key: bindings[key][1] if row["start"] in heating[key] else None
                                for key in row["device_energy_kwh"] if key in heating}
                    if evidence:
                        row["device_weather_heating"] = evidence
        if not observed:
            return quarters
        settings: dict[str, dict[str, float]] = {}
        setting_entities = sorted({entry["setting"] for entry in observed.values() if "setting" in entry})
        if setting_entities:
            # A setting is an observation like any other: unreadable history
            # does not withhold the energy. It also says nothing about the
            # setting, so only the entities Recorder answered for are attached:
            # the website keeps a setting it already has for the rest.
            try:
                states = await self.ports.history.states(start, end, setting_entities, with_attributes=False)
            except HouseholdReadError as err:
                _LOGGER.warning("Device power settings could not be read: %s", err)
                states = {}
            settings = {key: quarter_settings(states[entry["setting"]], start, end)
                        for key, entry in observed.items()
                        if "setting" in entry and entry["setting"] in states}
        return with_device_observations(quarters, settings, aggregate_device_changes(
            {key: statistics.get(entity, []) for key, entity in heat.items()}))

    def _device_observations(self, devices: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
        options = self.resolved_options()
        mappings = options.get(OPT_DEVICE_CONTROL_MAPPINGS, {})
        return device_observation_entities(devices, mappings if isinstance(mappings, dict) else {})

    def _weather_heating_bindings(self, devices):
        options = self.resolved_options()
        return weather_heating_bindings(
            devices, options.get(OPT_DEVICE_CONTROL_MAPPINGS, {}), self.ports.read_state,
        )

    def _device_statistics(self, devices):
        from .configuration_schema import shared_devices
        return {
            str(device["key"]): str(device["statistic_id"])
            for device in shared_devices(devices, dict(self.ports.options()))
        }

    @staticmethod
    def _device_changes(statistic_by_key, statistics):
        return aggregate_device_changes({
            key: statistics.get(statistic_id, [])
            for key, statistic_id in statistic_by_key.items()
        })

    @staticmethod
    def _home_days_note(home_days, vacation_slots):
        """Say which days the forecast for a day at home was learned from."""
        if not home_days or not (home_days.left_out or home_days.remembered) or all(vacation_slots):
            return []
        days = lambda quarters: f"{quarters / 96:.1f}".rstrip("0").rstrip(".")
        parts = []
        if home_days.left_out:
            parts.append(f"{days(home_days.left_out)} days measured during the vacation are left out of them")
        if home_days.remembered:
            parts.append(f"{days(home_days.remembered)} days at home from before it are remembered "
                         "until new days at home replace them")
        return [planning_warning(
            "home_days_forecast", "home",
            "Base load, device profiles and hot water for the days at home are forecast from days at home, "
            "not from the empty house.",
            "; ".join(parts).capitalize() + ".",
            evidence={"vacation_quarters_left_out": home_days.left_out,
                      "remembered_quarters": home_days.remembered})]

    async def _planning_actual_quarters(self, entities_by_category, devices, start, end):
        """Read the model's energy evidence once, without display-only SOC."""
        categories = {key: list(values) for key, values in entities_by_category.items()}
        statistic_by_key = self._device_statistics(devices)
        entity_ids = {entity for values in categories.values() for entity in values}
        entity_ids.update(statistic_by_key.values())
        statistics = await self._statistics_changes(sorted(entity_ids), start, end, "5minute")
        rows = aggregate_category_changes(self._category_changes(categories, statistics))
        return (self._complete_actual_quarters(rows, categories),
                self._device_changes(statistic_by_key, statistics))

    async def _daily_meter_totals(
        self,
        entities_by_category: dict[str, list[str]],
        start: datetime,
        end: datetime,
    ) -> dict[str, dict[str, float]]:
        """Return ``{local_date: {entity_id: change_kwh}}`` per configured meter.

        Services are sized from the individual meters they control, so this
        stays per meter rather than pre-summing a category whose members may
        belong to different planning models.
        """
        all_entities = sorted(
            {entity for values in entities_by_category.values() for entity in values}
        )
        return await self._daily_changes(all_entities, start, end)

    def _build_services(
        self,
        options: dict[str, Any],
        horizon: list[datetime],
        device_models: list[dict[str, Any]],
        ev_capacity_kwh: float | None = None,
        device_actuals: list[dict[str, Any]] = (),
        counter_delivered: dict[Any, dict[str, float]] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, Any] | None]:
        """Inject Home Assistant's clock and entity reads into pure planning."""
        return build_services(
            options,
            horizon,
            device_models,
            read_entity=self._planning_entity_payload,
            local_tz=self.ports.home().timezone,
            ev_capacity_kwh=ev_capacity_kwh,
            device_actuals=device_actuals,
            counter_delivered=counter_delivered,
        )

    async def _boiler_running_power_w(self, devices, mappings, start, end):
        """Median on-cycle peaks retain element watts despite short cycles.

        A five-minute or quarter-hour mean dilutes a 3 kW element that heats
        for only a few minutes. Recorder maxima preserve its running draw.
        """
        from statistics import median
        sensors = {device["key"]: mappings.get(device["key"], {}).get("power")
                   for device in devices if is_hot_water(device)}
        sensors = {key: sensor for key, sensor in sensors.items() if isinstance(sensor, str)}
        if not sensors:
            return {}
        statistics = await self.ports.history.statistics(
            start, end, set(sensors.values()), "hour", {"power": "W"}, {"max"},
        )
        result = {}
        for key, sensor in sensors.items():
            peaks = [row["max"] for row in statistics.get(sensor, [])
                     if type(row.get("max")) in (int, float) and isfinite(row["max"])
                     and row["max"] >= RUNNING_PEAK_MIN_W]
            if peaks:
                result[key] = round(median(peaks), 1)
        return result

    async def _boiler_delivered_current_quarter(self, models, captured):
        """Measure elapsed current-quarter kWh from the same owned counters.

        Completed quarter totals end at its start. Recorder's last completed
        five-minute counter state supplies that boundary, while the live
        counter includes electricity consumed since then.
        """
        start = quarter_start(captured)
        if captured == start:
            return []
        sensors = {model["key"]: model["statistic_id"] for model in models if is_hot_water(model)}
        if not sensors:
            return []
        boundary = start - timedelta(minutes=5)
        statistics = await self.ports.history.statistics(
            boundary, start, set(sensors.values()), "5minute", {"energy": "kWh"}, {"state"},
        )
        energy = {}
        for key, sensor in sensors.items():
            live = self.ports.read_state(sensor)
            if live is None:
                continue
            factor = {"kWh": 1, "Wh": .001, "MWh": 1000}.get(live.attributes.get("unit_of_measurement"))
            if factor is None:
                continue
            try:
                current = float(live.state) * factor
            except (ValueError, TypeError):
                continue
            for row in statistics.get(sensor, []):
                at = row.get("start")
                if type(at) in (int, float):
                    at = datetime.fromtimestamp(at, timezone.utc)
                previous = row.get("state")
                if at == boundary and type(previous) in (int, float) and isfinite(previous) and isfinite(current) and usable_device_quarter_kwh(current - previous):
                    energy[key] = current - previous
        return [{"start": start.isoformat(), "device_energy_kwh": energy}] if energy else []

    async def _boiler_delivered_today(self, models, captured, local_tz):
        """Hot-water electricity since local midnight, from each meter's own
        counter: the live reading less its midnight statistic. A late or
        incomplete quarter cannot hide energy from it. A meter that reset or
        has no midnight statistic is left out, so the quarter sum stands."""
        sensors = {model["key"]: model["statistic_id"] for model in models if is_hot_water(model)}
        if not sensors:
            return {}
        today = captured.astimezone(local_tz).date()
        midnight = datetime.combine(today, datetime.min.time(), local_tz).astimezone(timezone.utc)
        statistics = await self.ports.history.statistics(
            midnight - timedelta(minutes=5), midnight, set(sensors.values()), "5minute", {"energy": "kWh"}, {"state"},
        )
        delivered = {}
        for key, sensor in sensors.items():
            live = self.ports.read_state(sensor)
            factor = {"kWh": 1, "Wh": .001, "MWh": 1000}.get(
                live.attributes.get("unit_of_measurement")) if live is not None else None
            if factor is None:
                continue
            try:
                current = float(live.state) * factor
            except (ValueError, TypeError):
                continue
            for row in statistics.get(sensor, []):
                at = row.get("start")
                if type(at) in (int, float):
                    at = datetime.fromtimestamp(at, timezone.utc)
                previous = row.get("state")
                if at == midnight - timedelta(minutes=5) and type(previous) in (int, float) \
                        and isfinite(previous) and isfinite(current) and current >= previous:
                    delivered[key] = current - previous
        return {today: delivered} if delivered else {}

    @staticmethod
    def _observe_calibration(
        stored: dict[str, Any], actuals: list[dict[str, Any]]
    ) -> list[dict[str, float | int]]:
        ledger = dict(stored.get("pv_forecast_ledger") or {})
        observations = list(stored.get("pv_calibration_observations") or [])
        for actual in actuals:
            actual_kwh = actual.get("solar_production_kwh")
            if actual_kwh is None:
                continue
            key = datetime.fromisoformat(actual["start"]).astimezone(timezone.utc).isoformat()
            predictions = ledger.pop(key, {})
            for lead, predicted in predictions.items():
                observations.append({
                    "lead_day": int(lead),
                    "predicted_kwh": float(predicted),
                    "actual_kwh": float(actual_kwh),
                })
        stored["pv_forecast_ledger"] = ledger
        stored["pv_calibration_observations"] = observations[-1500:]
        return observations[-1500:]

    @staticmethod
    def _record_forecast_ledger(
        stored: dict[str, Any], pv: dict[datetime, float], captured: datetime
    ) -> None:
        ledger = dict(stored.get("pv_forecast_ledger") or {})
        for start, watts in pv.items():
            lead = max(0, min(3, int((start - captured).total_seconds() // 86400)))
            entries = dict(ledger.get(start.isoformat()) or {})
            entries[str(lead)] = round(watts / 1000 * 0.25, 6)
            ledger[start.isoformat()] = entries
        cutoff = captured - timedelta(hours=1)
        stored["pv_forecast_ledger"] = {
            key: value for key, value in ledger.items()
            if datetime.fromisoformat(key) >= cutoff
        }

    async def _pool_capture_history(self, models, mappings, pool_state, captured):
        """Acquire electrical evidence independently of switch availability."""
        actuators = pool_heating_actuators(models, mappings)
        history = await self.ports.history.states(
            captured - timedelta(hours=2), captured, sorted(actuators), with_attributes=False,
        ) if actuators else {}
        observations = {}
        if pool_state["heating_running"] is True:
            observations.update(pool_heating_runtime(actuators, history, captured))
        pool_meters = [model for model in models if model.get("planning_service") == "pool"]
        counter_history = await self.ports.history.states(
            quarter_start(captured), captured,
            sorted({model["statistic_id"] for model in pool_meters}), with_attributes=True,
        ) if pool_meters else {}
        observations["electrical_history"] = pool_electrical_history(
            pool_meters, counter_history, quarter_start(captured), captured,
        )
        heating_history = pool_heating_history(actuators, history, quarter_start(captured), captured)
        if heating_history is not None:
            observations["heating_history"] = heating_history
        return observations

    async def _build_optimisation_snapshot(
        self,
        options: dict[str, Any],
        entities_by_category: dict[str, list[str]],
        actuals: list[dict[str, Any]],
        stored: dict[str, Any],
        devices: list[dict[str, Any]],
    ) -> dict[str, Any]:
        from .configuration_schema import shared_devices
        from .operating_modes import planning_devices
        runtime = getattr(self, "battery_runtime", None) if self.control_authority else None
        scope_devices = shared_devices(devices, options)
        requested = stored.get("optimisation_device_configuration", {})
        incomplete_warnings = incomplete_setup_warnings(scope_devices, requested)
        if incomplete_warnings:
            _LOGGER.warning("Planned device setup is incomplete, planned as base load: %s",
                            ", ".join(w["scope"] for w in incomplete_warnings))
        options = dict(options)
        # A store's local sensor configuration is not permission to share it.
        for system, category in (("ev", "ev_charging"), ("pool", "pool_heating")):
            if not any(d.get("category") == category for d in scope_devices):
                options[system + "_enabled"] = False
        devices = planning_devices(scope_devices, options)
        captured = self.ports.utcnow()
        horizon = utc_slots(captured, OPTIMISATION_HORIZON_HOURS)
        horizon_end = horizon[-1] + timedelta(minutes=15)
        # A reading that is unavailable or could not be real leaves out only
        # its own device: switched off for this snapshot exactly as the
        # customer's own switch would, and named in `measurement_issues`.
        # Setup warnings keep reading the configured options.
        configured = dict(options)
        configured_off = disabled_store_paths(options)
        measurement_issues = device_measurement_issues(
            options,
            self.ports.read_state,
            captured,
            battery=bool(
                options.get(OPT_BATTERY_SOC_ENTITY)
                and options.get(OPT_BATTERY_ENABLED, True)
                and "$battery" not in options.get("excluded_device_readings", [])
                and stored.get("home_planning_configuration", {}).get("battery", {}).get("included") is True
            ),
            pool=bool(options.get(OPT_POOL_WATER_TEMPERATURE_ENTITY)) and "pool" not in configured_off,
            ev=bool(options.get(OPT_EV_CONNECTED_ENTITY)) and "ev" not in configured_off,
            devices=devices,
            known_ev_capacity_kwh=stored.get("ev_capacity_kwh"),
        )
        for device in {issue["device"] for issue in measurement_issues}:
            options[{"battery": OPT_BATTERY_ENABLED, "pool": OPT_POOL_ENABLED, "ev": OPT_EV_ENABLED}[device]] = False

        pv_entities = [
            self._entity_payload(entity_id)
            for entity_id in options.get(OPT_PV_FORECAST_ENTITIES, [])
        ]
        if pv_entities:
            pv, pv_used, pv_issued = solar_forecast(pv_entities)
        else:
            pv = {start: 0.0 for start in horizon}
            pv_used = []
            pv_issued = captured
        # A battery switched off is a home without one, so it is not read, not
        # published and not planned. `capabilities.battery` follows from this
        # being None, which keeps one fact in one place.
        battery_entity = (
            self._entity_payload(options[OPT_BATTERY_SOC_ENTITY])
            if options.get(OPT_BATTERY_SOC_ENTITY)
            and options.get(OPT_BATTERY_ENABLED, True)
            and "$battery" not in options.get("excluded_device_readings", [])
            and stored.get("home_planning_configuration", {}).get("battery", {}).get("included") is True
            else None
        )
        price_catalog = self._supplier_price_catalog()
        prices = supplier_price_forecast(price_catalog)
        import_prices = {
            start: values["import"] for start, values in prices.items()
        }
        export_prices = {
            start: values["export"] for start, values in prices.items()
        }
        price_area = price_catalog["configuration"]["price_area"]
        try:
            price_issued = datetime.fromisoformat(
                price_catalog["issued_at"]
            ).astimezone(timezone.utc)
        except (KeyError, TypeError, ValueError) as err:
            raise OptimisationInputError(
                "server supplier prices have no valid issue time"
            ) from err
        # Include every completed quarter. The aggregators require all three
        # five-minute samples and omit incomplete recorder buckets.
        profile_end = quarter_start(captured)
        profile_start = profile_end - timedelta(
            days=OPTIMISATION_PROFILE_DAYS
        )
        await self._refresh_counter_bounds(entities_by_category, devices, stored)
        profile_actuals, device_profile_actuals = await self._planning_actual_quarters(
            entities_by_category, devices, profile_start, profile_end
        )
        control_mappings = options.get(OPT_DEVICE_CONTROL_MAPPINGS, {})
        if not isinstance(control_mappings, dict):
            raise OptimisationInputError(
                "device control mappings must be an object",
                remedy=REMEDY_DEFECT,
            )
        from .room_electrical import attributed_device_quarters, capture_room_on_power
        learned_draws = await self.ports.electrical_device_draws(control_mappings)
        device_profile_actuals = attributed_device_quarters(device_profile_actuals, learned_draws,
                                                             profile_start, profile_end)
        # A day at home is forecast from days at home; a quarter inside a vacation
        # from the house as it has been (home_days.py, docs/vacation-mode.md).
        from .vacation import vacation_active
        try:
            home_days = await self._home_days.evidence(
                profile_actuals, device_profile_actuals, self.vacation, captured, OPTIMISATION_PROFILE_DAYS)
        except Exception:  # noqa: BLE001 - a label that cannot be worked out never fails a plan
            _LOGGER.exception("The days at home could not be told apart; forecasting from the last days as they were")
            home_days = None
        vacation_slots = [vacation_active(self.vacation, start) for start in horizon] if home_days else []
        home_actuals, home_device_actuals = (
            (home_days.totals, home_days.devices) if home_days else (profile_actuals, device_profile_actuals))
        elapsed_days = home_days.elapsed_days if home_days else None
        room_on_power = await capture_room_on_power(self.ports.history, devices, control_mappings,
            profile_start, profile_end,
            learned_draws=learned_draws)
        electrical_bounds = await self.ports.electrical_power_bounds(control_mappings)
        device_models, degraded_devices = build_device_models(
            devices,
            home_device_actuals,
            horizon,
            control_mappings,
            elapsed_days=elapsed_days,
            vacation_slots=(device_profile_actuals, vacation_slots) if any(vacation_slots) else None,
            mapped_power_w=self._mapped_power_w,
            pool_power_w=electrical_bounds,
            room_on_power=room_on_power,
            local_tz=self.ports.home().timezone,
            boiler_running_power_w=await self._boiler_running_power_w(
                devices, control_mappings, profile_start, captured,
            ),
        )
        # planning_devices isolates hypothetical planning changes. The three
        # learned metadata fields still belong to the original inventory that
        # this exchange uploads and persists; otherwise every upload repeats
        # discovery-time watts while the snapshot alone has the fitted draw.
        learned = {device["key"]: device for device in devices}
        for device in scope_devices:
            for field in ("active_power_w", "profile_sample_count", "inference"):
                if field in learned.get(device["key"], {}):
                    device[field] = deepcopy(learned[device["key"]][field])
        # Native state is read at capture, independently of historical models.
        from .heating_overrides import heating_binding
        from .planning import thermostat_facts
        weather_bindings = self._weather_heating_bindings(devices)
        observed_settings = self._device_observations(devices)
        for model in device_models:
            if model.get("planning_service") == "pool":
                # The website learns each pool device's draw per power setting
                # and needs to know which of them the equipment is at now.
                model["power_setting"] = current_power_setting(
                    observed_settings.get(model["key"], {}).get("setting"), self.ports.read_state)
            if model["key"] in weather_bindings:
                model["weather_heating_binding"] = weather_bindings[model["key"]][1]
            if model["control_type"] == "setpoint" and model.get("planning_service") != "pool":
                model["thermostat"] = thermostat_facts(control_mappings.get(model["key"], {}), self.ports.read_state)
            if model["control_type"] == "switch_schedule" and model.get("category") == "heating" and model.get("planning_service") != "pool":
                binding = heating_binding(options, "device:" + model["key"])
                if binding:
                    state = self.ports.read_state(binding[0])
                    model["relay_on"] = state.state == "on" if state and state.state in ("on", "off") else None
        self.optimisation_degraded_devices = degraded_devices
        self._sync_degraded_device_issue()
        modelled_device_keys = tuple(
            str(model["key"]) for model in device_models
        )
        current_residual_w = self._current_base_load_w(device_models, control_mappings)
        # The same captured installation model serves physical execution,
        # live planning and offline simulation. No aggregate AC efficiency is
        # substituted for its directional curves or terminal/stored boundary.
        physical = None
        if battery_entity is not None:
            model_runtime = getattr(self, "battery_model_runtime", None) or getattr(self, "battery_runtime", None)
            if model_runtime is None:
                raise OptimisationInputError("Battery physical model is unavailable", remedy=REMEDY_DEFECT)
            physical = await model_runtime.async_planning_physics(options)
            # The plan adds this model's losses itself, so base load is learned without them.
            house_w = Conversion.read(physical["conversion"]).house_w
            meters = {ACTUAL_FIELD_BY_CATEGORY[category] for category, entities in entities_by_category.items()
                      if entities and category in ACTUAL_FIELD_BY_CATEGORY}
            home_actuals = without_battery_losses(home_actuals, profile_actuals, house_w, meters)
            profile_actuals = without_battery_losses(profile_actuals, profile_actuals, house_w, meters)
        base_load = build_base_load_model(
            home_actuals,
            str(self.ports.home().timezone),
            device_slots=home_device_actuals,
            modelled_device_keys=modelled_device_keys,
            minimum_samples=2,
            now=captured,
            current_residual_w=current_residual_w,
            elapsed_days=elapsed_days,
        )
        self.optimisation_warnings = merge_warnings(base_load["planning_warnings"], incomplete_warnings,
            self._home_days_note(home_days, vacation_slots),
            *[model.get("planning_warnings",[]) for model in device_models])
        if self.optimisation_warnings:
            _LOGGER.info("Planning evidence: %s", self.optimisation_warnings)
        profiles = base_load["by_weekday"]
        # Quarters inside the vacation: the last ten days as they were.
        vacation_profiles = build_base_load_model(
            profile_actuals, str(self.ports.home().timezone), device_slots=device_profile_actuals,
            modelled_device_keys=modelled_device_keys, minimum_samples=2, now=captured,
            current_residual_w=current_residual_w,
        )["by_weekday"] if any(vacation_slots) else None

        services, service_samples, ev_battery = self._build_services(
            options,
            horizon,
            device_models,
            stored.get("ev_capacity_kwh"),
            [*device_profile_actuals, *await self._boiler_delivered_current_quarter(device_models, captured)],
            await self._boiler_delivered_today(device_models, captured, self.ports.home().timezone),
        )
        if ev_battery and 1 <= ev_battery["capacity_kwh"] <= 500:
            # Remembered for a later reading at 0 %, when none can be derived.
            stored["ev_capacity_kwh"] = ev_battery["capacity_kwh"]
        if ev_battery:
            # Saved before any plan can use it, so a restart cannot grant a fresh grace.
            cable = ev_battery["source_entity_ids"]["connected"]
            cable_state = self.ports.read_state(cable)
            plug = observe_plug(stored.get("ev_plug"), cable, ev_battery["connected"],
                getattr(cable_state, "last_changed", None), self.ports.utcnow())
            if plug != stored.get("ev_plug"):
                stored["ev_plug"] = plug
                await self._store.async_save(stored)
            ev_battery["plugged_in_at"] = plug["plugged_in_at"]
            if location := options.get("ev_location_entity"):
                try:
                    reading = await self.ports.history.vehicle_readiness()
                except HouseholdReadError:
                    reading = None
                clock, estimated = location_readiness(reading, location, self.ports.utcnow())
                ev_battery["readiness_clock"] = clock
                ev_battery["source_entity_ids"]["location"] = location
                if estimated:
                    self.optimisation_warnings = merge_warnings(self.optimisation_warnings, [planning_warning(
                        "ev_readiness_estimated", "ev", "The car's home-arrival clock has incomplete location evidence.",
                        "Readiness uses the full charge-limit target until location evidence repairs the clock. "
                        "Charging remains planned; cable state does not replace the configured location.",
                        entity_id=location)])

        if self.tariff_catalog is None:
            raise OptimisationInputError(
                "grid tariff catalogue is unavailable", remedy=REMEDY_WAITING
            )
        grid_slots = {
            datetime.fromisoformat(value["start"]): value
            for value in grid_price_forecast(
                self.tariff_catalog,
                horizon[0],
                horizon_end,
                15,
            )
        }
        observations = self._observe_calibration(stored, actuals)
        calibration = calibration_summary(observations) if pv_entities else {
            "correction_factor_by_lead_day": [1.0, 1.0, 1.0, 1.0],
            "sample_count_by_lead_day": [0, 0, 0, 0],
        }
        errors = [
            abs(float(row["predicted_kwh"]) - float(row["actual_kwh"])) /
            max(float(row["actual_kwh"]), 0.001) * 100
            for row in observations if float(row["actual_kwh"]) > 0.01
        ]
        biases = [
            (float(row["predicted_kwh"]) - float(row["actual_kwh"])) /
            max(float(row["actual_kwh"]), 0.001) * 100
            for row in observations if float(row["actual_kwh"]) > 0.01
        ]

        slots: list[dict[str, Any]] = []
        price_gap = False
        for index, start in enumerate(horizon):
            if start not in pv:
                raise OptimisationInputError(
                    f"PV forecast missing {start.isoformat()}"
                )
            local = start.astimezone(self.ports.home().timezone)
            bucket = (vacation_profiles if vacation_profiles and vacation_slots[index] else profiles)[
                local.weekday()][local.hour * 4 + local.minute // 15]
            supplier_import = import_prices.get(start)
            supplier_export = export_prices.get(start)
            grid = grid_slots.get(start)
            if supplier_import is None or supplier_export is None or grid is None:
                price_gap = True
                all_in_import = None
                all_in_export = None
            else:
                if price_gap:
                    raise OptimisationInputError(
                        "supplier prices contain a gap before a later published slot"
                    )
                all_in_import = supplier_import + float(
                    grid["import_price_sek_per_kwh"]
                )
                all_in_export = supplier_export + float(
                    grid["export_price_sek_per_kwh"]
                )
            slots.append({
                "start": start.isoformat(),
                "pv_forecast_w": round(pv[start], 2),
                "base_load_forecast_w": bucket["median_w"],
                "import_price_sek_per_kwh": (
                    None if all_in_import is None else round(all_in_import, 5)
                ),
                "export_price_sek_per_kwh": (
                    None if all_in_export is None else round(all_in_export, 5)
                ),
            })

        battery_soc = (
            normalized_fraction(
                battery_entity["state"], OPT_BATTERY_SOC_ENTITY,
                battery_entity["attributes"].get("unit_of_measurement"),
            )
            if battery_entity else None
        )
        valid_pv = max(pv) + timedelta(minutes=15)
        valid_prices = max(import_prices) + timedelta(minutes=15)
        calibrated = any(
            count >= 20 for count in calibration["sample_count_by_lead_day"]
        )
        battery_limits = {}
        if battery_entity is not None:
            try:
                battery_limits = resolve_battery_quantities(options, self._entity_payload)
            except OptimisationInputError:
                raise
            except ValueError as error:
                raise OptimisationInputError(str(error)) from error
        battery = None if battery_entity is None else {
            "capacity_kwh": battery_limits[OPT_BATTERY_CAPACITY_KWH],
            "soc": battery_soc,
            "min_soc": battery_limits[OPT_BATTERY_MIN_SOC],
            "max_soc": 1.0,
            "charge_max_w": battery_limits[OPT_BATTERY_CHARGE_MAX_W],
            "discharge_max_w": battery_limits[OPT_BATTERY_DISCHARGE_MAX_W],
            **physical,
        }
        # Derived from the same routing the services were built from, so a
        # capability can never claim a service the snapshot does not carry.
        planned_paths = {
            model.get("planning_service") or planning_path(model["control_type"], model["category"])
            for model in device_models
        }
        # A store the customer switched off leaves the routed paths too, or the
        # snapshot would claim a capability whose service `build_services`
        # deliberately did not build.
        switched_off = disabled_store_paths(options)
        capabilities = {
            "pv": bool(pv_entities),
            "battery": battery is not None,
            "pool": "pool" in planned_paths and "pool" not in switched_off,
            "boiler": "boiler" in planned_paths,
            "ev": "ev" in planned_paths and "ev" not in switched_off,
        }
        # A capability that is off because no meter routes to it is a
        # configuration gap, not a house without the equipment. Say so rather
        # than publishing a snapshot that quietly omits the store.
        self.optimisation_unplanned_services = unplanned_services(
            options,
            planned_paths,
            # Read from the persisted exchange, never from an in-memory cache:
            # a cache filled only when a device exchange happens is empty on
            # every restart, and the first snapshot of the session then claims
            # the home has no meter of the right category at all.
            stored.get("optimisation_device_configuration", {}),
        )
        self._sync_unplanned_service_issue()
        self._sync_battery_control_issue(configured, included=stored.get("home_planning_configuration", {}).get("battery", {}).get("included") is True)
        self._sync_pool_control_issue(
            configured, included="pool" in planned_paths and "pool" not in disabled_store_paths(configured),
        )
        base_source_categories = (
            "total_consumption", "grid_import", "grid_export",
            "solar_production", "battery_charge", "battery_discharge",
        )
        # The pool's state, not its budget. A warm pool asks for nothing, which
        # a median daily kWh could never express (§8.3).
        pool_state: dict[str, Any] | None = None
        pool_entity = options.get(OPT_POOL_WATER_TEMPERATURE_ENTITY)
        if (
            isinstance(pool_entity, str)
            and pool_entity.strip()
            and "pool" not in switched_off
        ):
            pool_payload = self._entity_payload(pool_entity)
            pool_state = {
                "water_temperature_c": round(
                    parse_number(pool_payload["state"], pool_entity), 3
                ),
                "volume_m3": parse_number(
                    options.get(OPT_POOL_VOLUME_M3), OPT_POOL_VOLUME_M3
                ),
                "heating_running": pool_heating_running(
                    device_models, control_mappings,
                    lambda entity: getattr(self.ports.read_state(entity), "state", None),
                ),
                "source_entity_ids": {"water_temperature": pool_entity},
            }
            pool_state.update(await self._pool_capture_history(
                device_models, control_mappings, pool_state, captured,
            ))

        if capabilities["pool"] and pool_state is None:
            raise OptimisationInputError("Pool water temperature is not configured", fix={"kind": "fields", "fields": [{"key": OPT_POOL_WATER_TEMPERATURE_ENTITY}]})
        if capabilities["pool"]:
            pool_state["hardware"] = pool_heater_settings(options, self._entity_payload)

        snapshot = {
            "schema_version": SNAPSHOT_SCHEMA_VERSION,
            "mode": "live",
            "capabilities": capabilities,
            "pool": pool_state,
            "snapshot_id": str(uuid4()),
            "captured_at": captured.isoformat(),
            "timezone": str(self.ports.home().timezone),
            "slot_minutes": 15,
            "slots": slots,
            "sources": {
                "pv": ({
                    "provider": "home_assistant_entity",
                    "entity_ids": pv_used,
                    "issued_at": pv_issued.isoformat(),
                    "valid_until": valid_pv.isoformat(),
                    "quality": "calibrated" if calibrated else "provider_raw",
                    "sample_count": len(observations),
                    "mape_percent": round(sum(errors) / len(errors), 2) if errors else None,
                    "bias_percent": round(sum(biases) / len(biases), 2) if biases else None,
                } if pv_entities else None),
                "base_load": base_load_source(
                    base_load,
                    sorted({
                        entity_id
                        for category in base_source_categories
                        if "$battery" not in options.get("excluded_device_readings", [])
                        or category not in ("battery_charge", "battery_discharge")
                        for entity_id in entities_by_category[category]
                    } | {
                        str(model["statistic_id"]) for model in device_models
                    }),
                    captured,
                ),
                "import_price": {
                    "provider": "smart_home_solutions",
                    "entity_ids": ["shs:supplier_import"],
                    "issued_at": price_issued.isoformat(),
                    "valid_until": valid_prices.isoformat(),
                    "quality": "provider_raw",
                    "location": {"market_area": price_area},
                },
                "export_price": {
                    "provider": "smart_home_solutions",
                    "entity_ids": ["shs:supplier_export"],
                    "issued_at": price_issued.isoformat(),
                    "valid_until": valid_prices.isoformat(),
                    "quality": "provider_raw",
                    "location": {"market_area": price_area},
                },
                "battery": ({
                    "provider": "home_assistant_state",
                    "entity_ids": [options[OPT_BATTERY_SOC_ENTITY]],
                    "issued_at": battery_entity["last_reported"].isoformat(),
                    "valid_until": (captured + timedelta(minutes=75)).isoformat(),
                    "quality": "measured",
                    "sample_count": 1,
                } if battery_entity else None),
            },
            "pv_calibration": calibration,
            "battery": battery,
            "ev_battery": ev_battery,
            "grid": {
                "import_limit_w": parse_number(
                    options[OPT_GRID_IMPORT_LIMIT_W], OPT_GRID_IMPORT_LIMIT_W
                ),
                "export_limit_w": parse_number(
                    options[OPT_GRID_EXPORT_LIMIT_W], OPT_GRID_EXPORT_LIMIT_W
                ),
            },
            "policy": {
                "battery_end_of_solar_target_soc": (
                    parse_number(options[OPT_BATTERY_TARGET_SOC], OPT_BATTERY_TARGET_SOC)
                    if battery else 0
                ),
                "battery_target_is_hard": (
                    bool(options[OPT_BATTERY_TARGET_IS_HARD]) if battery else False
                ),
                "terminal_soc_min": (
                    parse_number(options[OPT_TERMINAL_SOC_MIN], OPT_TERMINAL_SOC_MIN)
                    if battery else 0
                ),
                "terminal_energy_value_sek_per_kwh": (
                    parse_number(options[OPT_TERMINAL_ENERGY_VALUE], OPT_TERMINAL_ENERGY_VALUE)
                    if battery else 0
                ),
                "battery_export_enabled": battery is not None,
                "battery_export_reserve_soc": (
                    parse_number(
                        options[OPT_BATTERY_EXPORT_RESERVE_SOC],
                        OPT_BATTERY_EXPORT_RESERVE_SOC,
                    ) if battery else 0
                ),
                "battery_export_min_price_sek_per_kwh": (
                    parse_number(
                        options[OPT_BATTERY_EXPORT_MIN_PRICE],
                        OPT_BATTERY_EXPORT_MIN_PRICE,
                    ) if battery else 0
                ),
            },
            "device_models": device_models,
            "services": services,
            "service_requirement_sample_days": service_samples,
            "planning_warnings": self.optimisation_warnings,
        }
        if measurement_issues:
            snapshot["measurement_issues"] = measurement_issues
        from .vacation import snapshot_value
        vacation = snapshot_value(self.vacation)
        if vacation is not None and home_days:
            # When the home was empty, so the website reads its own evidence the same way.
            # Its evidence reaches back four weeks; older stretches say nothing to it.
            vacation["away"] = [[start.isoformat(), end.isoformat()] for start, end in home_days.spans
                                if end >= captured - timedelta(days=40)]
        if vacation is not None:
            # Switched on, off early or moved since this backend's last plan: the
            # air conditioners then follow the new plan at once instead of
            # finishing a run the last plan held (owner decision, 6 December 2026).
            from .vacation import planned_for, planning_key
            vacation["changed"] = not planned_for(self.vacation_submitted, planning_key(self.vacation), captured)
            # The household's own statement; the planner reads it and decides what it means.
            snapshot["vacation"] = vacation
        from .planning import build_operating_scope
        snapshot["operating_scope"] = build_operating_scope(
            options, scope_devices, device_models, device_profile_actuals, horizon
        )
        # Outdoor temperature is what makes a thermal projection forward-
        # looking. It is attached only when a provider actually covered the
        # horizon, so a short or missing forecast leaves the field absent
        # rather than flat-filled with today's weather.
        outdoor_forecast, outdoor_entity = await self._outdoor_forecast(
            options, horizon
        )
        outdoor_series = [outdoor_forecast.get(start) for start in horizon]
        if outdoor_forecast and None not in outdoor_series:
            snapshot["outdoor_temperature_c"] = outdoor_series
            snapshot["sources"]["outdoor_temperature"] = {
                "provider": "home_assistant_weather",
                "entity_ids": [outdoor_entity] if outdoor_entity else [],
                "issued_at": captured.isoformat(),
                "valid_until": horizon_end.isoformat(),
                "quality": "provider_raw",
                "sample_count": len(outdoor_forecast),
            }
        elif outdoor_forecast:
            _LOGGER.debug(
                "Outdoor forecast covers %s of %s planning quarters, so room "
                "comfort forecasting is left to the website",
                len(horizon) - outdoor_series.count(None),
                len(horizon),
            )
        if pv_entities:
            self._record_forecast_ledger(
                stored, {start: pv[start] for start in horizon}, captured
            )
        if runtime is not None and snapshot.get("battery") and device_mode(options, "battery") in ("controlling", "control_verification"):
            battery = snapshot["battery"]
            snapshot["battery_execution_feedback"] = await runtime.capture_feedback(
                round(battery["soc"] * battery["capacity_kwh"] * 1e6), "planning_snapshot_soc", round(datetime.fromisoformat(snapshot["sources"]["battery"]["issued_at"]).timestamp()*1000))
        return snapshot

    def _delivery_retry(self, record: dict, error: ShsApiError) -> None:
        """Persist paced delivery, or an actionable terminal refusal."""
        if not error.retryable:
            record["terminal_error"] = str(error)
            record.pop("retry_at", None)
            return
        record.pop("terminal_error", None)
        backoff = RetryBackoff(initial=record.get("retry_ceiling", 5))
        record["retry_at"] = (self.ports.utcnow() + timedelta(seconds=backoff.next())).isoformat()
        record["retry_ceiling"] = backoff.ceiling

    def _delivery_delay(self, record: dict) -> float:
        due = record.get("retry_at")
        return max(0, (datetime.fromisoformat(due) - self.ports.utcnow()).total_seconds()) if due else 0

    async def _retry_pending_plan_ack(self, stored: dict[str, Any], *, exchange=False) -> bool:
        """Deliver one exact ACK independently from planning and upload work."""
        if not self.control_authority:
            return stored.pop("optimisation_pending_plan_ack", None) is not None
        pending = stored.get("optimisation_pending_plan_ack")
        if not isinstance(pending, dict) or not isinstance(pending.get("plan"), dict):
            return False
        if self._delivery_delay(pending) or (pending.get("terminal_error") and not exchange):
            return False
        pending.pop("terminal_error", None)
        try:
            await self.client.acknowledge_optimisation_plan(
                pending["plan"], str(pending["outcome"]), pending.get("error"))
        except (KeyError, TypeError) as err:
            self._pipeline_error('acknowledgement', err)
            pending["terminal_error"] = str(err)
            return True
        except ShsApiError as err:
            if err.code == "stale_plan_ack":
                self._pipeline_error('acknowledgement', None)
                stored.pop("optimisation_pending_plan_ack", None)
                return True
            self._pipeline_error('acknowledgement', err)
            self._delivery_retry(pending, err)
            _LOGGER.warning("Plan acknowledgement failed: %s", err)
            return True
        self._pipeline_error('acknowledgement', None)
        stored.pop("optimisation_pending_plan_ack", None)
        return True

    def _queue_planning_recapture(self, stored, pending, *, replaces_job_id=None) -> None:
        """Retire obsolete input into fresh-capture intent, keeping its purpose."""
        intent = {"replan_request_id": pending.get("replan_request_id")}
        if replaces_job_id is not None:
            intent["replaces_job_id"] = replaces_job_id
        if pending.get("execution_replan"):
            intent["execution_replan"] = pending["execution_replan"]
            journal = stored.setdefault("execution_replanning", {})
            execution_evidence.failed(journal, pending["execution_replan"]["changes"])
            journal.pop("retry_on_exchange", None)
        stored["optimisation_recapture"] = intent
        self._planning_job_wake.set()

    async def _request_recapture(self, stored, recapture) -> bool:
        """Acquire and persist current capture purpose; telemetry can still run."""
        if stored.get("optimisation_pending_plan_ack") or recapture.get("terminal_error") or self._delivery_delay(recapture):
            return False
        try:
            request_id = await self.client.request_replan(reason=recapture["request_reason"])
        except ShsApiError as error:
            self._pipeline_error('replan_request', error)
            self._delivery_retry(recapture, error)
            await self._store.async_save(stored)
            self.async_update_listeners()
            return False
        recapture["replan_request_id"] = request_id
        recapture.pop("request_reason")
        recapture.pop("retry_at", None)
        recapture.pop("retry_ceiling", None)
        await self._store.async_save(stored)
        self._pipeline_error('replan_request', None)
        return True

    def _queue_ended_publication(self, stored, result, pending) -> None:
        """A finite published horizon can end while its delivery is interrupted.

        Validate the published contract at issuance before recognizing its actual
        final slot end. Contract/schema defects remain terminal; source age and
        a validity timestamp alone cannot authorize this refresh.
        """
        if result.get("state") != "published" or stored.get("optimisation_pending_submission"):
            return
        plan = result["plan"]
        try:
            issued = datetime.fromisoformat(plan["issued_at"])
            validate_plan_contract(plan, issued)
            slots = plan["plans"]["priority"]["slots"]
            end = datetime.fromisoformat(slots[-1]["start"]) + timedelta(minutes=plan["slot_minutes"])
        except (OptimisationInputError, KeyError, TypeError, ValueError):
            return
        if end > self.ports.utcnow():
            return
        self._queue_planning_recapture(stored, pending)
        stored["optimisation_recapture"].update({
            "published_job_id": result["job_id"],
            "original_replan_request_id": pending.get("replan_request_id"),
            "replan_request_id": None,
            "request_reason": "capture_horizon_ended",
        })

    @staticmethod
    def _planning_receipt_identity(pending: dict[str, Any]) -> tuple:
        return pending.get("job_id"), pending.get("snapshot_id")

    def _planning_retry_status(self, stored, result) -> None:
        error = result.get("last_error") if result.get("state") == "pending" else None
        self._pipeline_error('planning_retry', (error.get("detail") or error["code"]) if error else None)
        job = stored.get("optimisation_pending_job")
        if job and job["job_id"] == result.get("job_id"):
            if error:
                job["last_error"] = error
            else:
                job.pop("last_error", None)

    async def _journal_planning_acceptance(self, stored, result, pending) -> None:
        stored.pop("optimisation_pending_submission", None)
        stored.pop("optimisation_recapture", None)
        if pending.get("execution_replan"):
            execution_evidence.admitted(stored.setdefault("execution_replanning", {}), pending["execution_replan"]["changes"])
        # Even an inline terminal receipt stays recoverable until plan/ACK or
        # recapture intent is saved. A crash between these stages loses no work.
        stored["optimisation_pending_job"] = {
            key: value for key, value in pending.items()
            if key not in ("snapshot_id", "devices", "body", "submission_error", "retry_at", "retry_ceiling", "terminal_error", "recapture_required")
        }
        job = stored["optimisation_pending_job"]
        job["job_id"] = result["job_id"]
        job["execution_availability"] = pending.get("body", {}).get("snapshot", {}).get("execution_availability", [])
        if result["state"] == "pending":
            job["retry_at"] = (self.ports.utcnow() + timedelta(milliseconds=result["retry_after_ms"])).isoformat()
        self._planning_retry_status(stored, result)
        if pending.get("replan_request_id"):
            stored["answered_replan_request_id"] = pending["replan_request_id"]
            self._answered_replan_request_id = pending["replan_request_id"]
        await self._store.async_save(stored)
        self._planning_job_wake.set()

    async def _poll_planning_job(self, pending: dict[str, Any]) -> float:
        """Read outside the exchange lock; install only the still-current receipt."""
        recovering_submission = "job_id" not in pending
        record_key = "optimisation_pending_submission" if recovering_submission else "optimisation_pending_job"
        try:
            result = await (
                self.client.planning_submission_status(pending["snapshot_id"])
                if recovering_submission else self.client.planning_status(pending["job_id"])
            )
        except ShsApiError as error:
            async with self._push_lock:
                stored = await self._store.async_load() or {}
                if self._planning_receipt_identity(stored.get(record_key, {})) != self._planning_receipt_identity(pending):
                    return 0
                record = stored[record_key]
                if recovering_submission and error.code == "planning_job_not_found":
                    options = self.ports.options()
                    excluded = set(options.get("excluded_device_readings", []))
                    setups = options.get(DEVICE_SETUPS, {})
                    settings_changed = any(
                        row["key"] in excluded or row.get("app_setup") != setups.get(row["key"])
                        for row in record.get("devices", [])
                    )
                    if (record.get("recapture_required") or "body" not in record
                            or record["body"].get("planning_exchange_version") == 2 or settings_changed):
                        # One-way migration: old releases lacked replayable bytes
                        # or captured a retired exchange contract.
                        # A confirmed missing receipt permits a NEW capture, never
                        # reconstructing an unknown body under its old identity.
                        stored.pop(record_key)
                        self._queue_planning_recapture(stored, pending)
                        await self._store.async_save(stored)
                        return 0
                    try:
                        result = await self.client.submit_optimisation(record["body"])
                    except ShsApiError as failure:
                        error = failure
                    else:
                        error = None
                if error is not None and recovering_submission and error.recapture:
                    stored.pop(record_key)
                    self._queue_planning_recapture(stored, pending)
                    await self._store.async_save(stored)
                    return 0
                if error is not None and not recovering_submission and error.code == "invalid_response_envelope":
                    # A receipt this app cannot read will not become readable by
                    # asking again. Keeping the job blocked every later capture,
                    # so planning stopped; it is retired into a fresh capture
                    # with the same purpose, and the error stays visible.
                    _LOGGER.warning("Planning job %s has an unreadable receipt; capturing afresh: %s",
                                    pending.get("job_id"), error)
                    self.last_optimisation_error = str(error)
                    self._pipeline_error('delivery', error)
                    stored.pop(record_key)
                    self._queue_planning_recapture(stored, pending)
                    await self._store.async_save(stored)
                    self.async_update_listeners()
                    return 0
                if error is not None:
                    self.last_optimisation_error = str(error)
                    self._pipeline_error('delivery', error)
                    if error.code == "planning_job_not_found" or (recovering_submission and not error.retryable):
                        stored.pop(record_key, None)
                        if pending.get("execution_replan"):
                            execution_evidence.failed(stored.setdefault("execution_replanning", {}), pending["execution_replan"]["changes"])
                    else:
                        self._delivery_retry(record, error)
                    await self._store.async_save(stored)
                    self.async_update_listeners()
                    if recovering_submission and not error.retryable and pending.get("replan_request_id"):
                        await self._report_replan_failure(pending["replan_request_id"], str(error))
                    return self._delivery_delay(record) if error.retryable else 0
        async with self._push_lock:
            stored = await self._store.async_load() or {}
            if self._planning_receipt_identity(stored.get(record_key, {})) != self._planning_receipt_identity(pending):
                return 0
            self._pipeline_error('delivery', None)
            self._planning_retry_status(stored, result)
            if result.get("state") == "pending" and not recovering_submission:
                record = stored[record_key]
                record.pop("terminal_error", None)
                record.pop("retry_ceiling", None)
                record["retry_at"] = (self.ports.utcnow() + timedelta(milliseconds=result["retry_after_ms"])).isoformat()
                await self._store.async_save(stored)
                self.last_optimisation_error = None
                self.async_update_listeners()
                return result["retry_after_ms"] / 1000
            if recovering_submission:
                if result.get("job_id"):
                    await self._journal_planning_acceptance(stored, result, pending)
                else:
                    stored.pop("optimisation_pending_submission", None)
                self._pipeline_error('upload', None)
                try:
                    await self._record_device_exchange(stored, pending["devices"], result)
                except (ShsApiError, HouseholdReadError, OptimisationInputError, KeyError, TypeError, ValueError) as error:
                    self.last_optimisation_error = str(error)
                    self._pipeline_error('configuration', error, fix=getattr(error,'fix',None))
                else:
                    self.last_optimisation_error = None
                    self._pipeline_error('configuration', None)
                for remote, local in (
                    ("actuals_accepted_until", "optimisation_actuals_accepted_until"),
                    ("thermal_slots_accepted_until", "thermal_slots_accepted_until"),
                ):
                    if result.get(remote):
                        stored[local] = result[remote]
                self.exchange_warnings = merge_warnings(result.get("planning_warnings", []))
                self.last_actual_slots_accepted = int(result.get("actual_slots_accepted") or 0)
                self.last_thermal_slots_accepted = int(result.get("thermal_slots_accepted") or 0)
                self.actuals_accepted_until = stored.get("optimisation_actuals_accepted_until")
                self.replan_recommendations = stored["replan_recommendations"] = result.get("replan_recommendations", [])
                self.last_optimisation_push = stored["last_optimisation_push"] = self.ports.utcnow().isoformat()
            if result.get("state") == "published":
                await self._accept_returned_plan(stored, result["plan"])
                self._queue_ended_publication(stored, result, pending)
            elif result.get("state") == "failed":
                self.last_optimisation_error = result.get("detail") or result.get("code") or "planning failed"
                self._pipeline_error('planning', self.last_optimisation_error)
                if result.get("recapture") and not stored.get("optimisation_pending_submission"):
                    self._queue_planning_recapture(stored, pending,
                        replaces_job_id=result["recapture"]["replaces_job_id"])
                elif pending.get("execution_replan"):
                    execution_evidence.failed(stored.setdefault("execution_replanning", {}), pending["execution_replan"]["changes"])
            if result.get("state") == "superseded" and pending.get("execution_replan"):
                execution_evidence.failed(stored.setdefault("execution_replanning", {}), pending["execution_replan"]["changes"])
            if result.get("state") in ("published", "failed", "superseded"):
                # Superseded work supplies no replacement. Keep the accepted plan.
                stored.pop("optimisation_pending_job", None)
            await self._store.async_save(stored)
            if await self._retry_pending_plan_ack(stored):
                await self._store.async_save(stored)
            self.async_update_listeners()
        await self.async_report_runtime()
        await self.async_battery_inputs_refresh()
        return result["retry_after_ms"] / 1000 if result.get("state") == "pending" else 0

    def _execution_configuration(self) -> str:
        """Identity of the settings HA checks device work against."""
        return hashlib.sha256(json.dumps(native_options(self.resolved_options()),
            sort_keys=True, default=str).encode()).hexdigest()

    def _suppressed_execution_owners(self, stored) -> set[str]:
        owners = {row["owner"] for row in (self.optimisation_plan or {}).get("execution_availability", [])}
        for key in ("optimisation_pending_submission", "optimisation_pending_job"):
            receipt = stored.get(key, {})
            owners.update(change["owner"] for change in receipt.get("execution_replan", {}).get("changes", [])
                          if change["status"] != "recovered")
            owners.update(row["owner"] for row in receipt.get("body", {}).get("snapshot", {}).get("execution_availability", []))
            owners.update(row["owner"] for row in receipt.get("execution_availability", []))
        plan = self.optimisation_plan or {}
        for slot in plan.get("plans", {}).get("priority", {}).get("slots", []):
            owners.update(owner for owner, command in slot.get("device_commands", {}).items()
                          if command.get("type") == "unavailable")
        return owners

    def _retain_relevant_recoveries(self, stored) -> None:
        pending = stored.get("execution_replanning", {}).get("pending", {})
        relevant = self._suppressed_execution_owners(stored)
        for owner, change in list(pending.items()):
            if change["status"] == "recovered" and owner not in relevant:
                pending.pop(owner)

    async def async_capacity_recovered(self, owners: list[str]) -> None:
        """Consume positive gateway headroom proof for known capacity curtailment.

        A suppressed owner has no executable demand intent to retry. Its gateway
        still owns the original demand witness; this evidence can recover that
        specific opportunity independently of the currently suppressed schedule.
        """
        if not self.control_authority or not owners:
            return
        async with self._push_lock:
            stored = await self._store.async_load() or {}
            journal = stored.get("execution_replanning", {})
            options = self.resolved_options()
            relevant = self._suppressed_execution_owners(stored)
            changed = False
            for owner in set(owners):
                row = journal.get("owners", {}).get(owner)
                if (not row or row["status"] not in ("temporarily_absent", "capacity_limited")
                        or execution_evidence.cause_identity(row["cause"]) != "house_import_capacity"
                        or device_mode(options, owner) != "controlling"):
                    continue
                execution_evidence.observe(journal, owner, {}, None,
                    recovery_requires_replan=owner in relevant)
                changed = True
            if not changed:
                return
            await self._store.async_save(stored)
        self._planning_job_wake.set()
        self.async_update_listeners()

    async def async_execution_observed(self, device, plan, slot, condition) -> datetime | None:
        """Journal Controlling evidence; the existing delivery owner replans it."""
        if not self.control_authority or device_mode(self.resolved_options(), device) != "controlling":
            return
        if not plan or not plan.get("plan_id") or not slot:
            return
        deadline = None
        async with self._push_lock:
            current = await self._store.async_read() or {}
            journal = deepcopy(current.get("execution_replanning", {}))
            owner = execution_evidence.owner_key(device)
            gap = condition is not None and condition.get("status") == "observation_gap"
            if condition is not None and "available_entities" in condition:
                required = set(journal.get("recovery_sources", {}).get(owner, ()))
                required.update(journal.get("observation_gaps", {}).get(owner, ()))
                row = journal.get("owners", {}).get(owner)
                if required:
                    if not required.issubset(condition["available_entities"]):
                        return
                elif (row is None or row["status"] != "faulted"
                        or journal.get("recovery_configuration", {}).get(owner) == self._execution_configuration()):
                    # Readable controls never prove that a refused write now
                    # works. Changed settings can; a fault an older version
                    # journalled without them is retried once (a new refusal holds).
                    return
                condition = None
            elif (condition is not None and condition["status"] == "faulted" and not owner.startswith("$")
                    and not condition.get("recover_when_entities")):
                condition = {**condition, "recover_when_configuration": self._execution_configuration()}
            if gap:
                deadline = execution_evidence.observe_gap(journal, owner, slot, condition["cause"],
                    condition["entities"], self.ports.utcnow())
            else:
                recovery_required = owner in self._suppressed_execution_owners(current)
                execution_evidence.observe(journal, owner, slot, condition, recovery_requires_replan=recovery_required)
            if journal == current.get("execution_replanning", {}):
                return deadline
            pending_changed = journal.get("pending", {}) != current.get("execution_replanning", {}).get("pending", {})
            stored = await self._store.async_load() or {}
            stored["execution_replanning"] = journal
            await self._store.async_save(stored)
        if not gap or pending_changed:
            self._planning_job_wake.set()
        self.async_update_listeners()
        return deadline

    async def async_planning_delivery(self) -> None:
        """One owner schedules due outbox, job, ACK and fresh-capture work."""
        while True:
            self._planning_job_wake.clear()
            async with self._push_lock:
                stored = await self._store.async_load() or {}
                if await self._retry_pending_plan_ack(stored):
                    await self._store.async_save(stored)
                    self.async_update_listeners()
                ack = stored.get("optimisation_pending_plan_ack")
                candidates = [stored[key] for key in ("optimisation_pending_submission", "optimisation_pending_job")
                              if stored.get(key) and not stored[key].get("terminal_error")]
                pending = next((row for row in candidates if not self._delivery_delay(row)), None)
                journal = stored.get("execution_replanning", {})
                requested = stored.get("optimisation_requested_replan")
                manual_due = bool(requested) and not requested.get("terminal_error")
                recapture = stored.get("optimisation_recapture")
                capture_due = (not recapture.get("terminal_error") and not self._delivery_delay(recapture)) if recapture else (
                    self.control_authority and bool(journal.get("pending")) and not journal.get("retry_on_exchange"))
                capture_due = (manual_due or capture_due) and not ack and (manual_due or not stored.get("optimisation_pending_submission"))
                if stored.get("optimisation_pending_job") and not recapture and not manual_due:
                    capture_due = False
                delays = [self._delivery_delay(row) for row in candidates if self._delivery_delay(row)]
                if ack and not ack.get("terminal_error"):
                    delays.append(self._delivery_delay(ack))
                if recapture and not recapture.get("terminal_error") and self._delivery_delay(recapture):
                    delays.append(self._delivery_delay(recapture))
            if capture_due:
                await self.async_optimisation_push(force_plan=True)
                # A missing physical input remains visible. Retry on the next
                # delivery wake, paced independently of ordinary telemetry.
                self._planning_job_wake.clear()
                delay = 5
            elif pending:
                delay = await self._poll_planning_job(pending)
                if delays and delay:
                    delay = min(delay, *delays)
            else:
                delay = min(delays) if delays else None
            if delay == 0:
                continue
            try:
                await asyncio.wait_for(self._planning_job_wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def _accept_returned_plan(self, stored, returned_plan) -> None:
        """Validate, retain or install and journal the exact plan acknowledgement."""
        plan_error: str | None = None
        acknowledgement_plan = (
            {
                key: returned_plan.get(key)
                for key in ("plan_id", "snapshot_id", "schema_version")
            }
            if isinstance(returned_plan, dict)
            else None
        )
        if returned_plan:
            self._pipeline_error('delivery', None)
            runtime=getattr(self,"battery_runtime",None) if self.control_authority else None
            try:
                validate_plan_contract(returned_plan, self.ports.utcnow())
            except OptimisationInputError as err:
                plan_error = str(err)
                if runtime is not None and isinstance(returned_plan, dict) and (
                    returned_plan.get("battery") or "battery_execution" in returned_plan
                ):
                    await runtime.reject_plan_response(returned_plan, plan_error)
                _LOGGER.warning("Optimisation plan refused: %s", err)

        if plan_error is not None:
            # Keep whatever plan is already cached rather than replacing it
            # with one that failed its contract, and say so loudly enough
            # to be noticed while the executor continues its previous plan.
            self.last_optimisation_error = plan_error
            self._sync_plan_refused_issue(plan_error)
            stored["optimisation_pending_plan_ack"] = {
                "plan": acknowledgement_plan,
                "outcome": "rejected",
                "error": {
                    "code": "plan_contract_rejected",
                    "message": plan_error,
                    "path": None,
                    "details": [plan_error],
                },
            }
        elif returned_plan:
            if runtime is not None:
                try:
                    runtime.validate_plan_response(returned_plan)
                except (KeyError, TypeError, ValueError, OverflowError) as error:
                    await runtime.reject_plan_response(returned_plan, str(error))
            self._pipeline_error('planning', None)
            self._pipeline_error('acceptance', None)
            self.last_optimisation_error = None
            self._plan_configuration_changed = stored["plan_configuration_changed"] = False
            self.optimisation_plan = returned_plan
            stored["optimisation_plan"] = self.optimisation_plan
            self._sync_plan_refused_issue(None)
            if self.control_authority:
                stored["optimisation_pending_plan_ack"] = {
                    "plan": acknowledgement_plan,
                    "outcome": "accepted",
                    "error": None,
                }
        elif self.optimisation_plan is None:
            self.optimisation_plan = stored.get("optimisation_plan")

    @asynccontextmanager
    async def _planning_exchange(self):
        try:
            async with self._push_lock:
                await self.async_report_runtime()
                yield
        finally:
            self._planning_job_wake.set()
            await self.async_report_runtime()

    async def async_optimisation_push(
        self,
        _now: datetime | None = None,
        *,
        force_plan: bool = False,
        replan_request_id: str | None = None,
        replan_reason: str | None = None,
    ) -> None:
        """Upload completed quarters and refresh or retry the rolling plan.

        `replan_request_id` names a replan the household asked for on the
        website, so the server can mark it answered by the plan this push
        produces. It travels with the snapshot rather than alone: only a
        generated plan settles a request.
        """
        async with self._planning_exchange():
            stored = await self._store.async_load() or {}
            if replan_request_id is not None:
                stored["optimisation_requested_replan"] = {"replan_request_id": replan_request_id}
                await self._store.async_save(stored)
            else:
                replan_request_id = stored.get("optimisation_requested_replan", {}).get("replan_request_id")
            if await self._retry_pending_plan_ack(stored, exchange=True):
                await self._store.async_save(stored)
            self.last_optimisation_attempt = self.ports.utcnow().isoformat()
            stored["last_optimisation_attempt"] = self.last_optimisation_attempt
            await self._store.async_save(stored)
            self.optimisation_plan = self.optimisation_plan or stored.get(
                "optimisation_plan"
            )
            recapture = stored.get("optimisation_recapture") if replan_request_id is None else None
            recapture_ready = (await self._request_recapture(stored, recapture)
                               if recapture and recapture.get("request_reason") else True)
            if recapture:
                replan_request_id = recapture.get("replan_request_id")
            self._retain_relevant_recoveries(stored)
            journal = stored.get("execution_replanning", {})
            execution_changes = list(journal.get("pending", {}).values())
            execution_request = None
            if self.control_authority and execution_changes and self.optimisation_plan:
                execution_request = {"request_id": str(uuid4()),
                    "accepted_plan_id": self.optimisation_plan["plan_id"],
                    "observed_at": self.ports.utcnow().isoformat(), "changes": execution_changes}
            if recapture and not recapture.get("published_job_id") and recapture.get("execution_replan") and not execution_request:
                # Recovery already restored all useful work. Do not invent a
                # changed owner merely to spend an obsolete capture ticket.
                stored.pop("optimisation_recapture", None)
                recapture = None
                await self._store.async_save(stored)
            snapshot_error: str | None = None
            stage = 'collection'
            try:
                devices = await self._prepared_device_inventory(stored)
                entities = category_meters(self._configured_entities(), devices)
                # Query through the last completed quarter. Aggregation rejects
                # incomplete buckets; a blanket extra-quarter delay also
                # suppressed readings that the recorder had already finished.
                complete_end = quarter_start(self.ports.utcnow())
                accepted = stored.get("optimisation_actuals_accepted_until")
                observations = self._device_observations(devices)
                for key, (_, binding) in self._weather_heating_bindings(devices).items():
                    observations.setdefault(key, {})["weather_heating"] = binding
                observation_signature_now = observation_signature(observations)
                if accepted:
                    # Re-offer the recent quarters behind the watermark. The
                    # database upsert keeps the unique row count at 96/day,
                    # while a quarter whose statistics settled late, or a
                    # device quarter that was incomplete, is filled rather
                    # than left as a permanent hole.
                    start = min(
                        datetime.fromisoformat(accepted).astimezone(timezone.utc),
                        complete_end - timedelta(hours=OPTIMISATION_ACTUAL_RESWEEP_HOURS),
                    )
                    # A newly observed power setting or heat meter is learned from
                    # the retained quarters too, not only from those to come.
                    observations_changed = observation_signature_now != stored.get(
                        "optimisation_device_observations_sent", observation_signature({})
                    )
                    # A counter caught up for a stall that began before the
                    # quarters last read. The stall and its catch-up are only
                    # recognised together, so the retained quarters are read
                    # again as one stretch and the stalled ones replaced.
                    catch_up_reread = bool(stored.get("optimisation_catch_up_pending"))
                    if observations_changed or catch_up_reread:
                        start = complete_end - timedelta(hours=OPTIMISATION_ACTUAL_BACKFILL_HOURS)
                else:
                    observations_changed = catch_up_reread = False
                    start = complete_end - timedelta(
                        hours=OPTIMISATION_ACTUAL_BACKFILL_HOURS
                    )
                start = max(
                    start.astimezone(timezone.utc),
                    complete_end - timedelta(hours=OPTIMISATION_ACTUAL_BACKFILL_HOURS),
                )
                # A manual capture needs the same completed electrical history
                # as a routine exchange: pool thermal memory advances from these
                # quarters before the server prepares the new plan.
                measured = bool(entities.get("total_consumption") or entities.get("grid_import")) \
                    and start < complete_end
                await self._refresh_counter_bounds(entities, devices, stored)
                self._open_catch_up = None
                actuals = await self._actual_quarters(entities, start, complete_end) if measured else []
                if measured:
                    self.measured_quarters = prune_quarters({**self.measured_quarters,
                        **quarter_completeness(actuals, entities, start, complete_end)}, complete_end)
                if devices and start < complete_end:
                    # Device energy is its own evidence. A quarter whose grid,
                    # solar or battery meters are incomplete, or a home with no
                    # household meter, still uploads its device quarters.
                    actuals = with_device_quarters(
                        actuals, await self._device_actual_quarters(devices, start, complete_end))
                # The older retained quarters of a changed observation follow,
                # one stretch per routine exchange. They ride on the upload
                # only: the calibration and completeness ledgers below have
                # already seen them, and a replan the household is waiting for
                # is not made to carry them.
                resend_budget = MAX_ACTUAL_SLOTS_PER_PUSH - len(actuals)
                resend = None if observations_changed or replan_request_id is not None else history_resend_window(
                    stored.get("optimisation_history_resend"), observation_signature_now, complete_end,
                    chunk=timedelta(minutes=15 * resend_budget),
                    reach=timedelta(hours=OPTIMISATION_HISTORY_RESEND_HOURS))
                # A counter that caught up for a stall reaching back past these
                # quarters: the quarters before them were sent as zeros nobody
                # measured. Once per catch-up, the next exchange reads the
                # retained quarters again. A stall longer than those is left.
                stalled_before = self._open_catch_up
                if stalled_before and stalled_before.isoformat() <= str(stored.get("optimisation_catch_up_resent", "")):
                    stalled_before = None
                resent_actuals: list[dict[str, Any]] = []
                if resend and devices:
                    resent_actuals = with_device_quarters(
                        await self._actual_quarters(entities, *resend) if measured else [],
                        await self._device_actual_quarters(devices, *resend))
                # Consume forecast/actual pairs on every quarter-hour exchange,
                # not only during the hourly replan. Otherwise three out of
                # four observations would pass the upload watermark before the
                # calibration ledger saw them.
                self._observe_calibration(stored, actuals)
                # Thermal observations are independent of the electrical
                # watermark: a zone sensor can settle after its energy meter,
                # so the window is re-swept every push and de-duplicated by
                # the server's upsert rather than by a local high-water mark.
                thermal_options = self.resolved_options()
                thermal_start = complete_end - timedelta(
                    hours=THERMAL_BACKFILL_HOURS
                )
                accepted_thermal = stored.get("thermal_slots_accepted_until")
                if accepted_thermal:
                    thermal_start = max(
                        thermal_start,
                        datetime.fromisoformat(accepted_thermal).astimezone(
                            timezone.utc
                        ) - timedelta(hours=1),
                    )
                self.pending_room_history = None
                try:
                    thermal_slots = await self._thermal_quarters(
                        thermal_options, devices, thermal_start, complete_end,
                        stored.get("thermal_room_history_from", {}),
                    ) if replan_request_id is None else []
                except (HouseholdReadError, OptimisationInputError, ValueError) as err:
                    # A missing thermal sensor must never stop the electrical
                    # plan; the website reports the gap on its readiness panel.
                    _LOGGER.debug("Thermal observations unavailable: %s", err)
                    self._pipeline_error('thermal_inputs', err, fix=getattr(err,'fix',None))
                    thermal_slots = []
                else:
                    if replan_request_id is None:
                        self._pipeline_error('thermal_inputs', None)
                heating_observations, heating_probe_observations, pending_heating_history = None, None, None
                try:
                    # Optional learning capture cannot stall planning while a
                    # Recorder query is unavailable. The cursor remains put.
                    async with asyncio.timeout(8):
                        heating_observations, heating_probe_observations, pending_heating_history = await self._heating_history_upload(
                            thermal_options, devices, complete_end, stored.get("heating_history_cursor"),
                            include_history=replan_request_id is None, lineage=stored.get("heating_history_sources"), stored=stored)
                except (HouseholdReadError, OptimisationInputError, ValueError, KeyError, TypeError, TimeoutError) as err:
                    _LOGGER.warning("Native heating observations unavailable: %s", err)
                    self._pipeline_error('heating_inputs', err, fix=getattr(err, 'fix', None))
                else:
                    deferred = (pending_heating_history or {}).get('deferred_rooms', [])
                    if deferred:
                        self._pipeline_error('heating_inputs', HouseholdReadError(
                            f"Heating history is waiting for recorded power evidence for {len(deferred)} room(s); planning continues"))
                    elif pending_heating_history is None:
                        # No configured heating sources remain to upload.
                        self._pipeline_error('heating_inputs', None)
                room_humidity, pending_room_humidity = None, None
                sensors = humidity_sensors(thermal_options.get("rooms"))
                # Only once the website has said it stores humidity, and never
                # on an exchange that answers a replan request.
                if sensors and replan_request_id is None and stored.get("room_humidity_supported") is True:
                    try:
                        async with asyncio.timeout(4):
                            room_humidity, pending_room_humidity = await capture_room_humidity(
                                self.ports.history, stored.get("room_humidity_cursor"), sensors, complete_end)
                    except (HouseholdReadError, ValueError, KeyError, TypeError, AttributeError, TimeoutError) as err:
                        # Late or missing humidity is ordinary input: nothing is
                        # reported, and the next exchange reads the same hours again.
                        _LOGGER.debug("Room humidity unavailable: %s", err)
                        room_humidity, pending_room_humidity = None, None
                try:
                    pool_slots = (await self._pool_quarters(
                        thermal_options, thermal_start, complete_end
                    )) if replan_request_id is None and any(d.get("category") == "pool_heating" for d in devices) else []
                except (HouseholdReadError, OptimisationInputError, ValueError) as err:
                    _LOGGER.debug("Pool observations unavailable: %s", err)
                    self._pipeline_error('pool_inputs', err, fix=getattr(err,'fix',None))
                    pool_slots = []
                else:
                    if replan_request_id is None and any(d.get('category')=='pool_heating' for d in devices):
                        self._pipeline_error('pool_inputs', None)
                last_plan = stored.get("optimisation_plan")
                # Recommendations still upload telemetry; only an explicit
                # request can supersede an in-flight battery generation.
                plan_due = optimisation_plan_due(
                    last_plan,
                    self.ports.utcnow(),
                    force=force_plan or replan_request_id is not None or execution_request is not None or bool(recapture),
                    retry_after_error=bool(self.last_optimisation_error),
                ) and (replan_request_id is not None or recapture is not None or not (
                    stored.get("optimisation_pending_job") or stored.get("optimisation_pending_submission")))
                if stored.get("optimisation_pending_plan_ack") or not recapture_ready:
                    plan_due = False
                snapshot = None
                if plan_due:
                    mode = self.resolved_options()[OPT_PLANNING_MODE]
                    if mode == PLANNING_MODE_DISABLED:
                        self.optimisation_missing_inputs = []
                        self.optimisation_missing_remedy = REMEDY_SETTING
                        self._sync_optimisation_issue()
                    elif mode == PLANNING_MODE_LIVE:
                        try:
                            options = self._optimisation_options()
                            capture_started = monotonic()
                            snapshot = await self._build_optimisation_snapshot(
                                options, entities, actuals, stored, devices
                            )
                            self._pipeline_error('inputs', None)
                            _LOGGER.debug("Replan %s fresh snapshot captured in %.0f ms", replan_request_id, (monotonic() - capture_started) * 1000)
                        except SupplierPricesUnavailable as err:
                            # Price refresh owns the notice and wakes pending captures on recovery.
                            _LOGGER.debug("Planning capture is waiting for prices: %s", err)
                        except OptimisationInputError as err:
                            snapshot_error = str(err)
                            self._pipeline_error('inputs', err, fix=err.fix, covered_by=ISSUE_OPTIMISATION_CONFIGURATION)
                            if not self.optimisation_missing_inputs:
                                self.optimisation_missing_inputs = list(
                                    err.reasons or [snapshot_error]
                                )
                                self.optimisation_missing_remedy = err.remedy
                                self.optimisation_missing_fix = err.fix
                            self._sync_optimisation_issue()
                            _LOGGER.warning("Optimisation plan skipped: %s", err)
                        except (KeyError, TypeError, ValueError) as err:
                            # Not a missing input: a defect. Reporting it as a
                            # configuration gap sent the reader looking for a
                            # setting to fix, and the bare Python text named
                            # neither the file nor the line.
                            snapshot_error = (
                                "internal error while building the plan "
                                f"({type(err).__name__}: {err}); the Home "
                                "Assistant log holds the traceback"
                            )
                            self._pipeline_error('inputs', snapshot_error, covered_by=ISSUE_OPTIMISATION_CONFIGURATION)
                            if not self.optimisation_missing_inputs:
                                self.optimisation_missing_inputs = [snapshot_error]
                                self.optimisation_missing_remedy = REMEDY_DEFECT
                            self._sync_optimisation_issue()
                            _LOGGER.exception(
                                "Unable to build the optimisation snapshot"
                            )
                    else:
                        snapshot_error = (
                            f"unsupported planning mode {mode!r}; review the integration"
                        )
                        self.optimisation_missing_inputs = [snapshot_error]
                        self.optimisation_missing_remedy = REMEDY_DEFECT
                        self._sync_optimisation_issue()
                if snapshot is not None:
                    if journal:
                        scope = snapshot["operating_scope"]
                        owners = {"$battery", *(scope["device_owners"].get(model["key"], model["key"])
                            for model in snapshot["device_models"])}
                        current_options = self.resolved_options()
                        excluded = set(current_options.get("excluded_device_readings", []))
                        active = {owner for owner in owners
                            if scope["modes"].get(owner) == "controlling" and owner not in excluded
                            and (not owner.startswith("$") or current_options.get(owner[1:] + "_enabled", True))}
                        execution_evidence.retain_authority(journal, active)
                        if execution_request is not None:
                            changes = list(journal.get("pending", {}).values())
                            execution_request = {**execution_request, "changes": changes} if changes else None
                    snapshot["execution_availability"] = list(journal.get("owners", {}).values())
                # Price the quarters just measured as well as the ones ahead, so
                # the portal's history tab is priced on the same exchange that
                # gives it the energy rather than a push behind.
                price_slots = self._price_quarters(
                    self.supplier_prices,
                    complete_end - timedelta(
                        hours=OPTIMISATION_ACTUAL_BACKFILL_HOURS
                    ),
                    quarter_start(self.ports.utcnow()) + timedelta(
                        hours=OPTIMISATION_HORIZON_HOURS
                    ),
                )
                self._pipeline_error('collection', None)
                if (
                    not actuals
                    and snapshot is None
                    and not devices
                    and not thermal_slots
                    and not price_slots
                    and not pool_slots
                    and heating_observations is None
                ):
                    self.last_optimisation_error = snapshot_error
                    if snapshot_error and stored.get("optimisation_requested_replan"):
                        stored["optimisation_requested_replan"]["terminal_error"] = snapshot_error
                        await self._store.async_save(stored)
                    self.async_update_listeners()
                    return
                # Everything measured above has used this exchange's own
                # quarters; the upload also carries the older stretch.
                actuals = [*resent_actuals, *actuals]
                body = ShsApiClient.prepare_optimisation_submission(
                    actuals,
                    snapshot,
                    devices,
                    thermal_slots,
                    price_slots,
                    pool_slots,
                    device_inventory_complete=True,
                    heating_observations=heating_observations,
                    heating_probe_observations=heating_probe_observations,
                    room_humidity=room_humidity,
                    replan_request_id=replan_request_id,
                    replan_recommendation=(replan_reason or "Integration configuration or controller conditions changed. Review the retained schedule and consider a manual replan.")
                        if force_plan and replan_request_id is None and execution_request is None else None,
                    execution_replan=execution_request if snapshot is not None else None,
                    equipment=self.equipment_presence(),
                    replaces_job_id=recapture.get("replaces_job_id") if recapture else None,
                )
                if snapshot is not None and snapshot.get("snapshot_id"):
                    if stored.get("optimisation_requested_replan", {}).get("replan_request_id") == replan_request_id:
                        stored.pop("optimisation_requested_replan", None)
                    stored.pop("optimisation_recapture", None)
                    from .vacation import planning_key
                    self.vacation_submitted = stored["vacation_submitted"] = planning_key(snapshot.get("vacation"))
                    stored["optimisation_pending_submission"] = {
                        "snapshot_id": snapshot["snapshot_id"],
                        "replan_request_id": replan_request_id,
                        "devices": devices,
                        "body": body,
                        **({"execution_replan": execution_request} if execution_request is not None else {}),
                    }
                    await self._store.async_save(stored)
                ingest_started = monotonic()
                stage = 'upload'
                try:
                    result = await self.client.submit_optimisation(body)
                except ShsApiError as error:
                    # A definitive rejection has no job to recover. Keep the
                    # original reason instead of replacing it with a later 404.
                    if not error.retryable and not error.recapture and snapshot is not None:
                        stored.pop("optimisation_pending_submission", None)
                        if execution_request is not None:
                            execution_evidence.failed(stored.setdefault("execution_replanning", {}), execution_request["changes"])
                        await self._store.async_save(stored)
                    elif snapshot is not None and snapshot.get("snapshot_id"):
                        # Receipt lookup resolves ambiguous admission. A missing
                        # receipt retries these exact bytes, including after restart.
                        if error.recapture:
                            stored["optimisation_pending_submission"]["recapture_required"] = True
                        stored["optimisation_pending_submission"]["submission_error"] = {
                            "message": error.message, "code": error.code,
                            "request_id": error.request_id, "path": error.path,
                            "retryable": error.retryable, "recapture": error.recapture,
                        }
                        await self._store.async_save(stored)
                    raise
                self._pipeline_error('upload', None)
                stage = 'configuration'
                if result.get("job_id"):
                    await self._journal_planning_acceptance(stored, result,
                        stored["optimisation_pending_submission"])
                else:
                    # The server accepted telemetry without starting a solve.
                    if snapshot is not None:
                        stored.pop("optimisation_pending_submission", None)
                self.replan_recommendations = stored["replan_recommendations"] = result.get("replan_recommendations", [])
                _LOGGER.debug("Replan %s cloud ingest completed in %.0f ms", replan_request_id, (monotonic() - ingest_started) * 1000)
                try:
                    await self._record_device_exchange(stored, devices, result)
                except (ShsApiError, HouseholdReadError, OptimisationInputError, KeyError, TypeError, ValueError) as error:
                    self._pipeline_error('configuration', error, fix=getattr(error, 'fix', None))
                else:
                    self._pipeline_error('configuration', None)
                self.exchange_warnings = merge_warnings(result.get("planning_warnings", []))
                self.last_actual_slots_accepted = int(
                    result.get("actual_slots_accepted") or 0
                )
                self.actuals_accepted_until = result.get(
                    "actuals_accepted_until"
                ) or stored.get("optimisation_actuals_accepted_until")
            except ShsSubscriptionInactiveError:
                self.last_optimisation_error = "subscription_inactive"
                self._sync_subscription_issue(False)
                return
            except (ShsApiError, HouseholdReadError, OptimisationInputError, KeyError, TypeError, ValueError) as err:
                self.last_optimisation_error = str(err)
                self._pipeline_error(stage, err, fix=getattr(err,'fix',None))
                _LOGGER.warning("Optimisation push skipped: %s", err)
                self.async_update_listeners()
                return

            # The exchange itself succeeded, so the upload watermarks below are
            # advanced whatever the plan turns out to be. Validating the plan
            # inside the try above meant one unreadable plan also abandoned the
            # actuals and thermal watermarks and the plan-due cache, so the same
            # quarters were re-uploaded and a full replan was requested every
            # quarter. An unusable plan must cost the plan, and nothing else.
            self.last_optimisation_error = snapshot_error
            self.last_optimisation_push = self.ports.utcnow().isoformat()
            if result.get("actuals_accepted_until"):
                stored["optimisation_actuals_accepted_until"] = result[
                    "actuals_accepted_until"
                ]
                stored["optimisation_device_observations_sent"] = observation_signature_now
                if observations_changed:
                    stored["optimisation_history_resend"] = {
                        "signature": observation_signature_now,
                        "before": (complete_end - timedelta(hours=OPTIMISATION_ACTUAL_BACKFILL_HOURS)).isoformat()}
                elif resend:
                    stored["optimisation_history_resend"] = {
                        "signature": observation_signature_now, "before": resend[0].isoformat()}
                elif resend_budget > 0 and stored.get("optimisation_history_resend") and replan_request_id is None:
                    # Reached the oldest quarter the website accepts, or superseded.
                    stored.pop("optimisation_history_resend")
                if catch_up_reread:
                    stored.pop("optimisation_catch_up_pending", None)
                if stalled_before:
                    stored["optimisation_catch_up_resent"] = stalled_before.isoformat()
                    stored["optimisation_catch_up_pending"] = True
            if result.get("heating_power_peaks_supported") is True:
                stored["heating_power_peaks_supported"] = True
            if result.get("room_humidity_supported") is True:
                stored["room_humidity_supported"] = True
            # Hours the website did not confirm are simply read again next time.
            accepted_humidity = accepted_humidity_cursor(result, room_humidity, pending_room_humidity)
            if accepted_humidity is not None:
                stored["room_humidity_cursor"] = accepted_humidity
            accepted_cursor = accepted_heating_cursor(result, heating_observations, pending_heating_history,
                stored.get("heating_history_cursor"), probe_observations=heating_probe_observations)
            if accepted_cursor is not None:
                accepted_cursor = await self.settle_history_check(accepted_cursor, result, heating_probe_observations,
                                                                  pending_heating_history, complete_end)
                stored["heating_history_cursor"] = accepted_cursor
            if pending_heating_history is not None and heating_observations is not None:
                complete = (accepted_cursor is not None and accepted_cursor.get("rooms") == pending_heating_history.get("rooms")
                            and type(result.get("heating_observations_accepted")) is int
                            and result["heating_observations_accepted"] == len(heating_observations)
                            and type(result.get("heating_probe_observations_accepted")) is int
                            and result["heating_probe_observations_accepted"] == len(heating_probe_observations or [])
                            and not pending_heating_history.get("probe_capture", {}).get("read_failed_windows"))
                if not pending_heating_history.get("deferred_rooms"):
                    if complete:
                        self._pipeline_error("heating_inputs", None)
                    else:
                        errors = result.get("heating_history_errors", [])
                        if errors:
                            detail = " ".join(errors)
                        elif pending_heating_history.get("probe_capture", {}).get("read_failed_windows"):
                            detail = "Some temperature probe history could not be read from Home Assistant; SHS will retry automatically."
                        elif result.get("heating_observations_accepted") is None:
                            detail = "The server could not store the heating history upload; SHS will retry automatically."
                        elif result.get("heating_probe_observations_accepted") != len(heating_probe_observations or []):
                            detail = "The server did not confirm all temperature probe history; SHS will retry automatically."
                        else:
                            detail = "The server did not confirm all heating history sources; SHS will retry the affected rooms automatically."
                        self._pipeline_error("heating_inputs", ValueError(detail))
            if result.get("thermal_slots_accepted_until"):
                stored["thermal_slots_accepted_until"] = result[
                    "thermal_slots_accepted_until"
                ]
                if self.pending_room_history is not None:
                    stored["thermal_room_history_from"] = self.pending_room_history
            self.last_thermal_slots_accepted = int(
                result.get("thermal_slots_accepted") or 0
            )
            await self._accept_returned_plan(stored, result.get("plan"))
            self._queue_ended_publication(stored, result, stored.get("optimisation_pending_job", {}))
            if result.get("state") == "pending":
                self.last_optimisation_error = None
            elif result.get("state") == "failed":
                self.last_optimisation_error = result.get("detail") or result.get("code") or "planning failed"
                self._pipeline_error('planning', self.last_optimisation_error)
                if result.get("recapture"):
                    self._queue_planning_recapture(stored, {
                        "replan_request_id": replan_request_id, "execution_replan": execution_request},
                        replaces_job_id=result["recapture"]["replaces_job_id"])
                elif execution_request is not None:
                    execution_evidence.failed(stored.setdefault("execution_replanning", {}), execution_request["changes"])
            if result.get("state") in ("published", "failed", "superseded"):
                stored.pop("optimisation_pending_job", None)
            if snapshot_error and stored.get("optimisation_requested_replan"):
                stored["optimisation_requested_replan"]["terminal_error"] = snapshot_error
            stored["last_optimisation_push"] = self.last_optimisation_push
            await self._store.async_save(stored)
            if await self._retry_pending_plan_ack(stored):
                await self._store.async_save(stored)
            self.async_update_listeners()
        await self.async_battery_inputs_refresh()

    @property
    def current_plan_slot(self) -> dict[str, Any] | None:
        """Current priority-plan slot, only while its full contract is valid."""
        if not self.operational_status["actionable"]:
            return None
        plan = self.optimisation_plan
        now = self.ports.utcnow()
        slots = plan["plans"]["priority"]["slots"]
        for slot in slots:
            start = datetime.fromisoformat(slot["start"])
            if start <= now < start + timedelta(minutes=15):
                return slot
        return None

    def binding_plan_for(self, device, options):
        """Select and validate the physical or hypothetical plan as one unit."""
        from .operating_modes import scoped_plan
        from .presentation import operational_status
        plan = scoped_plan(self.optimisation_plan, options, device)
        now = self.ports.utcnow()
        # Check the cached branch itself: the battery view below is a new object on
        # every call, and its added contract is checked only as part of the root.
        status = operational_status(plan, options.get("planning_mode", "live"), [], now,
                                    validate=self._plan_contract)
        if device == "battery" and plan and self.optimisation_plan.get("battery_execution"):
            plan = {**plan, "battery_execution": self.optimisation_plan["battery_execution"]}
        if not status["actionable"]:
            return plan or {}, None
        slot = next((slot for slot in plan["plans"]["priority"]["slots"]
                     if datetime.fromisoformat(slot["start"]) <= now
                     < datetime.fromisoformat(slot["start"]) + timedelta(minutes=15)), None)
        return plan, slot

    def run_summary(self, device, options):
        """The device's whole-run summary, built once for each accepted plan.

        Live control compares these few rows; it never scans the plan again.
        """
        from .operating_modes import scoped_plan
        from .run_priority import summarize_runs
        plan = scoped_plan(self.optimisation_plan, options, device)
        if not plan:
            return None
        contract = self.optimisation_plan.get("battery_execution") if device == "battery" else None
        cached = self._run_summaries.get(device)
        if cached is None or cached[0] is not plan or cached[1] is not contract:
            source = {**plan, "battery_execution": contract} if device == "battery" else plan
            try:
                runs = summarize_runs(source)
            except Exception:  # A summary is advisory; execution never depends on it.
                _LOGGER.exception("Cannot summarise the plan's runs; live priority uses measurements only")
                runs = {}
            cached = self._run_summaries[device] = (plan, contract, runs)
        return cached[2].get(device)

    @property
    def reactive_surplus_w(self) -> float | None:
        """Measured export opportunity for one central local allocator."""
        entity_id = self.ports.options().get(OPT_GRID_EXPORT_POWER_ENTITY)
        if not entity_id:
            return None
        state = self.ports.read_state(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        try:
            value = parse_number(state.state, entity_id)
        except OptimisationInputError:
            return None
        unit = state.attributes.get("unit_of_measurement")
        if unit == "kW":
            value *= 1_000
        elif unit != "W":
            return None
        return max(0.0, value)

    async def async_scheduled_push(self, _now: datetime | None = None) -> None:
        """Nightly job: push yesterday and catch up missed raw-reading days."""
        stored = await self._store.async_load()
        self.latest_calculation = self.latest_calculation or stored.get(
            "latest_calculation"
        )
        last_pushed = stored.get("last_push_date")
        self.last_push_date = self.last_push_date or last_pushed

        yesterday = (self.local_midnight() - timedelta(days=1)).date()
        if last_pushed:
            try:
                gap = (yesterday - datetime.fromisoformat(last_pushed).date()).days
            except ValueError:
                gap = 1
            days_back = max(1, min(gap, BACKFILL_MAX_DAYS))
        else:
            days_back = BACKFILL_MAX_DAYS
        await self.async_push_days(days_back)
