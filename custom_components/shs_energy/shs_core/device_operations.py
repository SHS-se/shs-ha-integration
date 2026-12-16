"""Shared physical execution and verification of admitted device intentions."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timezone, timedelta
import logging
from math import floor
from types import SimpleNamespace
from time import perf_counter
from uuid import uuid4

from .command_journal import Command
from .native_commands import (finite, native_command, native_thermostat_facts, heating_setpoint,
    supports_heat_activation)
from .native_numbers import floor_native
from .grid_capacity import EV_WATTS_PER_AMP, GridCapacityConfigurationError
from .device_ownership import DeviceOwnership
from .api_contract import INTEGRATION_VERSION
from .operating_modes import device_mode, EXECUTING_MODES
from .verification import OPERATIONS, operation_name, evaluation_record, observation
from .controller_metrics import ControllerMetrics, fingerprint, record_time
from .battery_commands import validate_battery_command, battery_mode_key
from .device_commands import actuator_targets, execution_setup_errors, slot_command
from .hot_water import is_hot_water, heating_permission, hot_water_setup_errors, HotWaterConfigurationError
from .device_controls import device_planning_path, pool_control_errors, pool_control_mapping, planning_path
from .device_controls import pool_requested_w, pool_permission
from .heat_pump_protection import HeatPumpProtected, check_start, is_heat_pump, note_start, note_stop, result as protected_result
from .heating_overrides import DEFAULT_MINUTES, heating_binding, relay_heat, room_temperature
from .ev_charge_override import (URGENT_SLACK_H, capacity_kwh, charge_need_kwh, efficiency,
                                 override_current, override_slack_h)

_LOGGER = logging.getLogger(__name__)
DEVICES = ("battery", "ev", "pool")
CONFIRM_SECONDS = 15
# A battery-powered Zigbee thermostat can take this long to act on a lower
# setting. Until then a pause is not lowered a further step.
PAUSE_RESPONSE_SECONDS = 60
# Tessie showed a new current 116 s after the write (20 November 2026). Within a
# minute the same setting is not sent again; the car may also have dropped a
# setting sent before it started, which this corrects after a minute.
EV_RESEND_SECONDS = 60
# A charging switch that turns off this long after SHS switched it on was on
# in between: Tessie reports it only when it changes, never re-reports it.
OUTSIDE_STOP_SETTLE_SECONDS = 30
# A car that drew power during an override and has drawn none for a minute,
# with SHS's charger switch still on, was stopped in the car (20 November 2026).
CAR_DRAWING_W = 1000
CAR_IDLE_W = 100
CAR_STOP_SECONDS = 60
# A Tesla often stops one percentage point short of its charge limit.
CAR_STOP_SHORT = 0.01
# Restarts and reconnects hide an entity for about a minute; longer needs attention.
OBSERVATION_GRACE_SECONDS = 5 * 60
# A setting SHS sent this recently may still be landing (a polled aircon, a
# sleeping Zigbee thermostat). A mismatch within it never starts an override.
MANUAL_OVERRIDE_SETTLE_SECONDS = 90


def heat_pump_by_mode(model, mapping):
    """Whether room heat is delivered by switching this unit between Heat and Off.

    User requirement, 5 December 2026: a room heat pump (an Inverter load on a
    Setpoint control, such as an air conditioner) heats at the setting chosen
    on the unit itself. Heat is the unit's Heat mode and no heat is Off. SHS
    never writes its temperature setting. Floor and other resistive
    thermostats keep the ambient-following setpoint and stay in Heat.
    """
    targets = actuator_targets(mapping)
    return (mapping.get('control_type') == 'setpoint' and model.get('category') == 'heating'
            and model.get('load_type') == 'inverter' and device_planning_path(model) == 'room'
            and len(targets) == 1 and targets[0].startswith('climate.'))


class ControlObservationError(ValueError):
    """An unusable observation with a concrete inspection destination."""
    def __init__(self, message, entity, next_step, *, unavailable=False):
        super().__init__(message)
        self.entity = entity
        self.unavailable = unavailable
        self.details = {"next_step": next_step,
                        "fix": {"kind": "entity", "entity_id": entity} if entity else {"kind": "device"}}

    @property
    def transient(self):
        """A reading interrupted by a restart or reconnect, which returns by itself."""
        return self.unavailable


class PowerHistoryError(ControlObservationError):
    """Missing runtime evidence is retryable; it is never a configuration fault."""
    def __init__(self, key, mapping):
        sensor = mapping.get('power')
        super().__init__(f'{key}: no positive recorded power is available for {sensor}; waiting for power history before increasing demand',
            sensor if isinstance(sensor, str) else None,
            'Inspect the mapped power sensor and its Recorder history.')


class ActuatorUnavailableError(ControlObservationError):
    """The entity SHS writes cannot be reached, so nothing can be sent or handed back yet."""


class PlanChangedError(ValueError):
    """A superseded execution snapshot, with evidence for the exact stop reason."""
    def __init__(self, code, message, context):
        super().__init__(f"plan changed or expired during execution: {message}")
        self.message = message
        self.details = {"blocked_reason": code, "blocked_context": context}


class ControlDeadlineError(ValueError):
    """The next eligible transition already has an explicit wake-up deadline."""


class HeatingDeferred(ControlDeadlineError):
    """A user heating request is being arbitrated or has been superseded."""


class ControlPlanError(ValueError):
    """An explicit invalid plan command needs a changed plan, not a software retry."""


class ControlCommandError(ValueError):
    """An attempted command did not receive its required physical confirmation."""


def rounded_limit(target, attributes):
    """The car's charge limit setting that covers the override target."""
    step = finite(attributes.get("step", 1)) or 1
    low, high = finite(attributes.get("min", 0)), finite(attributes.get("max", 100))
    value = min(high, max(low, -(-target // step) * step))
    return int(value) if float(value).is_integer() else value


def correction_details(error):
    if isinstance(error, (HotWaterConfigurationError, GridCapacityConfigurationError)):
        return {"fix": error.fix, "next_step": error.next_step}
    return error.details if isinstance(error, (ControlObservationError, PlanChangedError)) else {}


def checked_state(state, entity):
    if state is None or state.state in ("unknown", "unavailable"):
        raise ControlObservationError(
            f"{entity or 'required entity'} is unavailable", entity,
            "Check the source entity and its integration for an unavailable reading. "
            "If the entity was replaced, select its replacement in this device's setup.",
            unavailable=True,
        )
    return state


def battery_limit_value(entity, watts, state):
    if state is None:
        raise ValueError(f"{entity} is unavailable")
    unit = state.attributes.get("unit_of_measurement")
    if not entity.startswith("number.") or unit not in ("W", "kW"):
        raise ValueError(f"{entity} must be a W or kW limit control")
    low, high = finite(state.attributes["min"]), finite(state.attributes["max"])
    step = finite(state.attributes.get("step", 1))
    if low != 0 or high <= 0 or step <= 0:
        raise ValueError(f"{entity} must support non-negative limits including zero")
    value = finite(watts) / (1000 if unit == "kW" else 1)
    if not 0 <= value <= high:
        raise ValueError(f"{entity}: requested ceiling is outside hardware bounds")
    return int(value / step + 1e-8) * step


def rounded_setpoint(target, origin, step):
    if step <= 0:
        raise ValueError("invalid temperature step")
    # The nearest native step, halves up, including above the plan's range
    # when the thermostat cannot represent the exact target.
    return origin + floor((target - origin) / step + 0.5 + 1e-9) * step


class DeviceOperations:
    """Unscheduled physical transactions; the host supplies decision authority.

    Owns baseline capture, native setting order, restoration and run obligations.
    It never fetches a plan, schedules a policy loop, or loads battery accounting.
    execution_plan() supplies an already admitted device request; check_authority()
    validates its host/session before each physical effect.
    """
    # The HA gateway's manual EV charge override store (ev_charge_override.py).
    ev_override = None

    def make_command(self, identity, phase, action):
        return Command(identity, 'controller', self.device, phase, action)

    def observed_state(self, entity):
        state = self.inputs.read(entity) if entity else None
        if self.diagnostic_evaluation is not None and not self.verifying and entity:
            value = observation(state)
            self.diagnostic_evaluation["observations"].setdefault(entity, value)
            self.diagnostic_evaluation.setdefault("final_observations", {})[entity] = value
        self.metrics.observe(entity, state)
        if self.scheduler is not None:
            self.scheduler.observe(self.device, entity, state)
        return state

    def state(self, entity):
        state = (self.shadow.get(entity) if self.verifying else None) or self.observed_state(entity)
        if self.verifying and entity not in self.shadow:
            self.verification_observations[entity] = observation(state)
        return checked_state(state, entity)

    def actuator_state(self, entity):
        try:
            return self.state(entity)
        except ControlObservationError as error:
            if not error.unavailable:
                raise
            raise ActuatorUnavailableError(str(error), entity, error.details["next_step"], unavailable=True) from None

    def number(self, entity):
        return finite(self.state(entity).state)

    def watts(self, entity):
        state = self.state(entity)
        unit = state.attributes.get("unit_of_measurement")
        if unit not in ("W", "kW"):
            raise ValueError(f"{entity} must report W or kW")
        return finite(state.state) * (1000 if unit == "kW" else 1)

    def fraction(self, entity):
        state = self.state(entity)
        value = finite(state.state)
        if state.attributes.get("unit_of_measurement") == "%":
            value /= 100
        if not 0 <= value <= 1:
            raise ValueError(f"{entity} must report SOC as % or a fraction")
        return value

    def requires_grid_capacity(self, entity, value):
        """Stopping a switch, or setting EV current while off, adds no demand."""
        if entity.split('.')[0] in ('switch', 'input_boolean', 'climate') and value == 'off':
            return False
        if self.device == 'ev':
            record = self.ownership.records.get('ev')
            options = record['options'] if self.restoring and record else self.options()
            if entity == options.get('ev_target_soc_entity'):
                return False  # The car's charge limit draws nothing.
            switch = options.get('ev_charge_switch_entity')
            if entity != switch and self.actuator_state(switch).state == 'off':
                return False
            if not self.restoring and entity != switch and finite(value) <= self.number(entity):
                return False
        return self.device != 'battery'

    def check_room_heat_activation(self, entity, target):
        facts = native_thermostat_facts(entity, self.actuator_state(entity))
        if not facts or not facts.get('can_activate_heat') or self.inputs.temperature_unit() != '°C':
            raise ControlObservationError('Room thermostat cannot confirm its Celsius settings and Heat/Off modes',
                entity, 'Check the thermostat temperature, saved target, native step and supported modes.')
        setting = rounded_setpoint(target, facts['minimum_c'], facts['step_c'])
        if not facts['minimum_c'] <= setting <= facts['maximum_c']:
            raise ValueError(f'{entity}: scheduled target outside hardware bounds')

    async def command(self, entity, value, *, room_activation_target=None, restore_off_target=False):
        if self.battery_writer_fence is not None and not self.verifying:
            self.battery_writer_fence.check_device_command(entity)
        self.check_authority()
        domain = entity.split(".")[0]
        state = ((self.shadow.get(entity) if self.verifying else None) or self.observed_state(entity)) if getattr(self, "device", None) == "battery" and domain == "number" else self.actuator_state(entity)
        if room_activation_target is not None:
            self.check_room_heat_activation(entity, room_activation_target)
        native = native_command(entity, value, state, restore_off_target=restore_off_target,
                                temperature_unit=self.inputs.temperature_unit() if domain == "climate" else None)
        value, equal = native.value, native.equal
        if equal and not self.verifying and self.native_executor.requires_command(entity, value):
            equal = False
        in_flight = getattr(self.native_executor, 'command_in_flight', None)
        if not equal and not self.verifying and in_flight is not None and in_flight(entity, value):
            # The control still reports its value from before this write
            # (Tessie lags about 40 s). Re-sending it is not a correction.
            equal = True
        if (not equal and not self.verifying and getattr(self, "device", None) == "ev"
                and domain == "number" and self.recently_sent(entity, value)):
            # Tessie echoes a sent setting at once and then polls the car's
            # older value for up to a minute. Within that minute the same
            # setting is not sent again (20 November 2026: rewritten every
            # ten seconds because the echo had settled the change).
            equal = True
        protected = None
        if not equal and not self.verifying and not self.restoring and value in ("on", "heat", "off"):
            protected = self.heat_pump_record()
            if protected is not None and value != "off" and state.state == "off":
                await self.check_heat_pump_start(protected)
        _, service, service_data = native.action.service_call()
        data = {key: item for key, item in service_data.items() if key != "entity_id"}
        now = datetime.now(timezone.utc)
        command = {"at": now.isoformat(), "phase": "handover" if self.restoring else "plan",
                   "domain": domain, "service": service, "data": {"entity_id": entity, **data},
                   "value": value, "observed_value": state.state}
        if self.verifying:
            self.verification_commands.append({**command,
                "trigger": "if a baseline handover is requested" if self.restoring else "current binding slot",
                "would_call": not equal})
            attributes = dict(state.attributes)
            if service == 'set_temperature':
                attributes["temperature"] = value
            next_state = state.state if service == 'set_temperature' else str(value)
            self.shadow[entity] = SimpleNamespace(state=next_state, attributes=attributes)
            record = self.ownership.records.get(self.device)
            if record is not None and not self.restoring and service != 'set_hvac_mode':
                record.setdefault("last_commands", {})[entity] = value
            return
        command.update(called=False, transport="not_sent", settings_confirmation="not_checked")
        if self.diagnostic_evaluation is not None:
            self.diagnostic_evaluation["commands"].append(command)
        try:
            record = self.ownership.records.get(getattr(self, "device", ""))
            self.check_authority()
            if not equal:
                if self.battery_writer_fence is not None:
                    self.battery_writer_fence.check_device_command(entity)
                if not restore_off_target and self.requires_grid_capacity(entity, value) and not self.before_external_command(self.device, entity=entity, value=value):
                    if self.scheduler is not None:
                        self.scheduler.device_deadline(self.device,"battery_headroom",datetime.now(timezone.utc)+timedelta(seconds=5))
                    raise ControlDeadlineError("Waiting for battery charging to release grid capacity")
                def authorize():
                    self.check_authority()
                    if room_activation_target is not None:
                        self.check_room_heat_activation(entity, room_activation_target)
                    if not restore_off_target and self.requires_grid_capacity(entity, value) and not self.before_external_command(self.device, entity=entity, value=value):
                        raise ControlDeadlineError('Waiting for battery charging to release grid capacity')
                    if self.battery_writer_fence is not None:
                        self.battery_writer_fence.check_device_command(entity)

                def sent():
                    self.command_times[entity] = datetime.now(timezone.utc)
                    if getattr(self, "device", None) == "ev":
                        self.__dict__.setdefault("ev_sends", {})[entity] = (value, self.command_times[entity])
                    if protected is not None and value == "off":
                        note_stop(protected)
                    elif protected is not None and state.state == "off":
                        note_start(protected, self.command_times[entity])
                    command.update(called=True, transport="ambiguous")

                command["command_id"] = self.command_identity()
                request = self.make_command(command["command_id"], command["phase"], native.action)
                await self.native_executor.execute(request, authorize=authorize,
                    timeout=CONFIRM_SECONDS, on_sent=sent)
                command["transport"] = "accepted"
                # Reports up to now may be the integration echoing this request.
                self.__dict__.setdefault("returned_at", {})[entity] = datetime.now(timezone.utc)
            if record is not None and not self.restoring and service != 'set_hvac_mode':
                record.setdefault("last_commands", {})[entity] = value
                await self.save()
            elif protected is not None:
                await self.save()
            # Service completion records an accepted setting. Ordinary readings
            # and explicit device workflows assess the physical response.
        except (Exception, asyncio.CancelledError) as err:
            command["error"] = str(err) or type(err).__name__
            if protected is not None and command.get("called") and isinstance(err, Exception):
                await self.save()  # It may have reached the unit, so it counts.
            raise
        finally:
            command["completed_at"] = datetime.now(timezone.utc).isoformat()

    def heat_pump_record(self):
        """The ownership record of the heat pump this command is for, or None."""
        device = getattr(self, "device", None)
        if device != "pool" and not str(device).startswith("device:"):
            return None
        key = device.removeprefix("device:")
        model = next((m for m in (self.execution_plan() or {}).get("device_models", ()) if m.get("key") == key), None)
        return self.ownership.records.get(device) if is_heat_pump(device, model) else None

    async def check_heat_pump_start(self, record):
        """The circuit breaker: withhold a start that would be one too many (docs/heat-pump-protection.md)."""
        try:
            check_start(record, datetime.now(timezone.utc))
        except HeatPumpProtected as protection:
            self.device_deadline("heat_pump_protection", datetime.fromisoformat(protection.row["retry_at"]))
            if protection.tripped_now:
                _LOGGER.error("%s: heat pump protection tripped after %s starts within an hour; next start no earlier than %s",
                              self.device, protection.row["tripped_starts"], protection.row["retry_at"])
                await self.save()
                self.heat_pump_protection_tripped(self.device, dict(protection.row))
            raise

    def heat_pump_protection_tripped(self, device, row):
        """The host tells the household; the base class has no one to tell."""

    def ev_raise_held(self, entity, admitted, power_entity=None):
        """Raise the car's current only once the last one is confirmed; reductions apply at once.

        Confirmed means the car's meter, read after the send, shows it drawing
        the sent current within one ampere. Tessie's readback cannot confirm:
        it echoes a sent value at once and reports the car's older value for
        up to two minutes. Without confirmation the raise waits a minute (a car
        can stay below its setting). 20 November 2026: as the car ramped up,
        SHS sent 7, 11, 12 and 11 A within 14 seconds.
        """
        sent = self.__dict__.get("ev_sends", {}).get(entity)
        if (self.verifying or sent is None or admitted <= finite(sent[0])
                or datetime.now(timezone.utc) - sent[1] >= timedelta(seconds=EV_RESEND_SECONDS)
                or self.ev_current_confirmed(power_entity, finite(sent[0]), sent[1])):
            return admitted
        return finite(sent[0])

    def ev_current_confirmed(self, power_entity, current, sent_at):
        reading = self.state(power_entity) if power_entity else None
        if reading is None or reading.state in ("unknown", "unavailable"):
            return False
        reported = getattr(reading, "last_reported", None) or getattr(reading, "last_updated", None)
        if reported is None or reported <= sent_at:
            return False
        try:
            watts = finite(reading.state) * (1000 if reading.attributes.get("unit_of_measurement") == "kW" else 1)
        except (TypeError, ValueError):
            return False
        return abs(watts - current * EV_WATTS_PER_AMP) <= EV_WATTS_PER_AMP

    def recently_sent(self, entity, value):
        """The same car setting was sent within the equipment response window."""
        sent = self.__dict__.get("ev_sends", {}).get(entity)
        if sent is None or datetime.now(timezone.utc) - sent[1] >= timedelta(seconds=EV_RESEND_SECONDS):
            return False
        try:
            return abs(float(sent[0]) - float(value)) < 1e-6
        except (TypeError, ValueError):
            return sent[0] == value

    def reported_since_return(self, entity, state):
        """The control reported after SHS's last call to it returned, not only echoed it."""
        returned = self.__dict__.get("returned_at", {}).get(entity)
        reported = getattr(state, "last_reported", None) or getattr(state, "last_updated", None)
        return returned is None or reported is None or reported > returned

    def switched_off_after_landing(self, switch, reading):
        """The switch changed to off well after SHS's switch-on returned, so it was on in between."""
        returned = self.__dict__.get("returned_at", {}).get(switch)
        changed = getattr(reading, "last_changed", None) or getattr(reading, "last_updated", None)
        return (returned is not None and changed is not None
                and changed - returned >= timedelta(seconds=OUTSIDE_STOP_SETTLE_SECONDS))

    def matches(self, entity, value):
        state = (self.shadow.get(entity) if self.verifying else None) or self.observed_state(entity)
        if state is None or state.state in ("unknown", "unavailable"):
            return False
        if isinstance(value, (int, float)):
            measured = state.attributes.get("temperature") if entity.startswith("climate.") else state.state
            try:
                return abs(finite(measured) - value) < 1e-6
            except (TypeError, ValueError):
                return False
        return state.state == value

    async def confirm(self, predicate, error):
        if self.verifying:
            return
        deadline = asyncio.get_running_loop().time() + CONFIRM_SECONDS
        while True:
            self.observation_changed.clear()
            self.check_authority()
            if predicate():
                return
            try:
                await asyncio.wait_for(self.observation_changed.wait(),
                                       timeout=max(0, deadline - asyncio.get_running_loop().time()))
            except TimeoutError:
                self.check_authority()
                if predicate():
                    return
                raise ControlCommandError(error) from None

    def device_deadline(self, name, when):
        if self.scheduler is not None and not self.verifying:
            self.scheduler.device_deadline(self.device, name, when)

    async def save(self):
        if self.verifying:
            return
        await self.ownership.save()


    def manual_override_changed(self):
        """The host refreshes override controls; the base class has none."""

    def manual_override_minutes(self, device, options):
        """The device's Override duration: 60 minutes unless the user set another."""
        heating = getattr(self, 'heating', None)
        return heating.duration([device]) if heating is not None else DEFAULT_MINUTES

    def manual_override_reading(self, entity):
        """What an outside change is judged by: the mode and setpoint of a climate entity."""
        state = self.observed_state(entity)
        if state is None or state.state in ('unknown', 'unavailable'):
            return None
        if entity.startswith('climate.'):
            return [state.state, state.attributes.get('temperature')]
        return state.state

    def changed_outside(self, device, targets, *, by_mode=False):
        """Actuators found in a setting SHS did not send (docs/control-continuity.md)."""
        record = self.ownership.records.get(device)
        if self.verifying or not record:
            return {}
        now = datetime.now(timezone.utc)
        sent = getattr(self, 'command_times', {})
        changed = {}
        for entity in targets:
            state = self.observed_state(entity)
            if state is None or state.state in ('unknown', 'unavailable'):
                continue  # Unknown, never an outside change.
            if entity in sent and now - sent[entity] < timedelta(seconds=MANUAL_OVERRIDE_SETTLE_SECONDS):
                continue  # SHS's own write may still be landing.
            mode = record.get('mode_commands', {}).get(entity)
            value = record.get('last_commands', {}).get(entity)
            if by_mode:
                # The unit's own temperature setting is its owner's (5 December 2026).
                if mode is not None and state.state != mode:
                    changed[entity] = state.state
            elif value is not None and not self.matches(entity, value):
                changed[entity] = state.state
            elif (value is not None and entity.startswith('climate.') and state.state != 'heat'
                    and record.get('heating_suspended') != entity):
                # SHS sends a setpoint only in Heat and never switches such a thermostat Off.
                changed[entity] = state.state
        return changed

    def start_manual_override(self, record, device, options, readings, changed, now):
        minutes = self.manual_override_minutes(device, options)
        row = {'started_at': now.isoformat(), 'expires_at': (now + timedelta(minutes=minutes)).isoformat(),
               'readings': readings, 'changed': changed}
        record['manual_override'] = row
        _LOGGER.warning("%s: changed outside SHS (%s); override until %s", device,
                        ", ".join(f"{entity} ({state})" for entity, state in changed.items()), row['expires_at'])
        return row

    async def end_manual_override(self, device):
        """Accept the device as it was left; the plan resumes from there.

        A room heat pump left in a mode SHS does not use is switched Off, so
        the admitted Heat activation can follow the plan again.
        """
        record = self.ownership.records.get(device)
        row = (record or {}).pop('manual_override', None)
        if row is None:
            return False
        for entity in row.get('readings', {}):
            state = self.observed_state(entity)
            if state is None or state.state in ('unknown', 'unavailable'):
                continue
            modes = record.get('mode_commands', {})
            if entity in modes:
                if state.state not in ('heat', 'off'):
                    await self.command(entity, 'off')
                modes[entity] = 'off' if state.state not in ('heat', 'off') else state.state
            elif entity in record.get('last_commands', {}):
                value = state.attributes.get('temperature') if entity.startswith('climate.') else state.state
                if value is not None and (not entity.startswith('climate.') or state.state == 'heat'):
                    record['last_commands'][entity] = value
                else:
                    # A thermostat left Off has no setpoint from SHS to compare; the
                    # plan's Heat activation or its "already Off" hold takes it from here.
                    record['last_commands'].pop(entity)
        await self.save()
        self.device_deadline('manual_override', None)
        self.manual_override_changed()
        return True

    async def manual_override_hold(self, device, options, targets, *, by_mode=False, detect=True):
        """Hold a device changed outside SHS as it was set, for its override time.

        User requirement, 11 December 2026 (docs/control-continuity.md): a
        change made outside SHS, by anyone, starts a timed device override
        instead of being switched back. It is not a release. A further change
        starts the time again. Returns the held status, or None when SHS
        controls the device.
        """
        if self.verifying:
            return None
        record = self.ownership.records.get(device)
        if record is None:
            return None
        now = datetime.now(timezone.utc)
        row = record.get('manual_override')
        if row is not None and now >= datetime.fromisoformat(row['expires_at']):
            await self.end_manual_override(device)
            # The device was just accepted as it was left; nothing in it is new.
            row, detect = None, False
        if row is not None:
            readings = {entity: self.manual_override_reading(entity) for entity in targets}
            changed = {entity: (reading[0] if isinstance(reading, list) else reading)
                       for entity, reading in readings.items()
                       if reading is not None and reading != row['readings'].get(entity)}
            if changed:
                # Readings that are unavailable now keep what was last seen.
                row = self.start_manual_override(record, device, options,
                    {**row['readings'], **{e: r for e, r in readings.items() if r is not None}}, changed, now)
                await self.save()
                self.manual_override_changed()
        elif detect and (changed := self.changed_outside(device, targets, by_mode=by_mode)):
            readings = {entity: self.manual_override_reading(entity) for entity in targets}
            row = self.start_manual_override(record, device, options,
                {e: r for e, r in readings.items() if r is not None}, changed, now)
            await self.save()
            self.manual_override_changed()
        if row is None:
            return None
        expires = datetime.fromisoformat(row['expires_at'])
        self.device_deadline('manual_override', expires)
        return {'state': 'manual',
                'reason': 'Changed outside SHS. SHS leaves it as set until the override time ends.',
                'manual_override': {key: row[key] for key in ('started_at', 'expires_at', 'changed')}}

    async def capture(self, device, options, entities):
        if device in self.ownership.records:
            return self.ownership.records[device]
        states = {entity: self.actuator_state(entity) for entity in entities if entity}
        originals = {entity: state.attributes["temperature"] if entity.startswith("climate.") else state.state
                     for entity, state in states.items()}
        mapping = options.get('device_control_mappings', {}).get(device.removeprefix('device:'), {})
        modes = {entity: state.state for entity, state in states.items()
                 if device.startswith('device:') and mapping.get('control_type') == 'setpoint' and entity.startswith('climate.')}
        if self.verifying:
            # Verification owns only a hypothetical record, never a disk write.
            record = {"options": deepcopy(options), "originals": originals}
            if modes:
                record['original_hvac_modes'] = modes
            self.ownership.records[device] = record
            return record
        return await self.ownership.capture(device, options, originals, original_hvac_modes=modes)

    async def restore(self, device):
        self.device = device
        record = self.ownership.records.get(device)
        if record is None:
            return
        if not self.verifying and device_mode(self.options(), device) == 'control_verification':
            await self.ownership.abandon({device})
            return
        options, original = record["options"], record["originals"]
        record["restoration_pending"] = True
        await self.save()
        self.restoring = True
        try:
            if device.startswith("device:"):
                changed = set(record.get("externally_changed", []))
                for entity, expected in record.get("last_commands", {}).items():
                    if self.verifying:
                        continue
                    # Unavailable is unknown, never changed: the handover waits for it.
                    state = self.actuator_state(entity)
                    if record.get('heating_suspended') == entity and state.state == 'off':
                        continue
                    if not self.matches(entity, expected) and not self.matches(entity, original[entity]):
                        changed.add(entity)
                if changed:
                    record["externally_changed"] = sorted(changed)
                    await self.save()
                for entity, value in original.items():
                    mode = record.get('original_hvac_modes', {}).get(entity)
                    if mode and self.actuator_state(entity).state not in ('heat', 'off'):
                        continue  # A different HVAC mode belongs to the outside writer.
                    if mode == 'off':
                        # An earlier Heat write may still be outstanding even when the equipment reads Off.
                        await self.command(entity, 'off')
                        await self.confirm(lambda: self.matches(entity, 'off'), 'Thermostat has not returned to Off')
                    elif ((record.get('heating_suspended') == entity or record.get('mode_commands', {}).get(entity) == 'off')
                          and self.actuator_state(entity).state == 'off'):
                        await self.command(entity, 'heat')
                        await self.confirm(lambda: self.matches(entity, 'heat'), 'Thermostat has not returned to heating mode')
                    if entity in record.get('mode_commands', {}) and entity not in record.get('last_commands', {}):
                        continue  # A heat pump's own setting was never written, so there is none to return.
                    if entity not in changed:
                        if mode and self.matches(entity, 'off'):
                            # An earlier target may still be in flight even if the saved value is visible.
                            await self.command(entity, value, restore_off_target=True)
                            await self.confirm(lambda: self.matches(entity, 'off') and self.matches(entity, value),
                                               'Thermostat has not confirmed its saved Off target')
                        else:
                            await self.command(entity, value)
            elif device == "battery":
                # One-time handover of a persisted pre-native ownership record.
                # This is not a battery policy or a physical-response gate.
                for entity, value in original.items():
                    await self.command(entity, value)
            elif device == "pool":
                # Never write temperature registers, even from a pre-upgrade journal.
                if any(entity.split(".")[0] not in ("switch", "input_boolean") for entity in original):
                    self.ownership.retired_pool_temperature_settings = {entity: value for entity, value in original.items()
                        if entity.split(".")[0] not in ("switch", "input_boolean")}
                    self.report("pool", "legacy_control_retired",
                        reason="Old temperature control has been removed. Check the heater's own temperature settings; SHS will only use its switch.",
                        retired_temperature_settings={entity: value for entity, value in original.items()
                            if entity.split(".")[0] not in ("switch", "input_boolean")})
                for entity, value in original.items():
                    if entity.split(".")[0] in ("switch", "input_boolean"):
                        await self.command(entity, value)
            else:
                switch = options["ev_charge_switch_entity"]
                await self.command(switch, "off")
                for entity, value in original.items():
                    if entity != switch:
                        await self.command(entity, finite(value))
                await self.command(switch, original[switch])
            del self.ownership.records[device]
            await self.save()
        except Exception as err:
            # A failed service may recover without any entity event. Retain the
            # previous retry interval only while real handover remains pending.
            if not isinstance(err, (ControlObservationError, ControlDeadlineError)):
                self.device_deadline("restoration_retry", datetime.now(timezone.utc) + timedelta(seconds=5))
            else:
                self.device_deadline("restoration_retry", None)
            raise
        finally:
            self.restoring = False

    def ev_candidates(self, options):
        plan = self.execution_plan() or {}
        keys = set((self.active_slot or {}).get("device_loads_w", {}))
        models = plan.get("device_models", [])
        # The plan's reviewed device inventory owns category routing.
        routed = {m["key"] for m in models
                  if planning_path(m.get("control_type"), m.get("category")) == "ev"}
        mappings = options.get("device_control_mappings", {})
        return [mappings[key] for key in sorted(routed & keys) if key in mappings]

    def ev_power_entity(self, options, switch):
        """The car's metered charging power; the gateway uses its admitted source."""
        powers = sorted({m["power"] for m in self.ev_candidates(options) if isinstance(m.get("power"), str)})
        return powers[0] if powers else None

    def ev_mapping(self, options):
        candidates = self.ev_candidates(options)
        targets = {(m.get("control_entity_id"), m.get("minimum_value"),
                    m.get("maximum_value")) for m in candidates}
        if len(targets) != 1:
            raise ValueError("EV requires one planned, reviewed current control")
        entity, low, high = targets.pop()
        if self.actuator_state(entity).attributes.get("unit_of_measurement") != "A":
            raise ValueError("EV current control must use amperes")
        return entity, finite(low), finite(high)

    async def ev_import_current(self, entity, switch, current, minimum, *, maximum, spare_house_w,
                                hold_spare_increase=False):
        return current

    async def execute_ev(self, options, slot):
        entity, low, high = self.ev_mapping(options)
        switch = options.get("ev_charge_switch_entity")
        self.actuator_state(switch)
        connected = self.state(options.get("ev_connected_entity")).state
        if connected not in ("on", "off", "true", "false", "connected", "disconnected"):
            raise ValueError("EV connection state is not a supported boolean")
        soc = self.fraction(options.get("ev_soc_entity"))
        target_soc = self.fraction(options.get("ev_target_soc_entity"))
        current = finite(slot["ev_target_current_a"])
        if current and not low <= current <= high:
            raise ControlPlanError("planned EV current exceeds reviewed bounds")
        slot_minimum = finite(slot["ev_min_current_a"])
        slot_maximum = finite(slot["ev_max_current_a"])
        if not slot_minimum <= current <= slot_maximum:
            raise ControlPlanError("planned EV current exceeds its slot envelope")
        self.check_targets("ev", [entity, switch])
        await self.capture("ev", options, [entity, switch])
        disconnected = connected in ("off", "false", "disconnected")
        forced = await self.ev_charge_override(options, soc, disconnected, low, high)
        if forced is not None:
            # The override is a floor on the plan, within the charger's reviewed range.
            current = max(current, forced["current_a"])
            slot_minimum, slot_maximum = low, high
            # Live priority sizes the car from this, also in other owners' decisions.
            self.ev_override.live = dict(current_a=current, slack_h=forced["slack_h"],
                                         urgent=forced["slack_h"] <= URGENT_SLACK_H,
                                         started_at=forced["started_at"])
            target_soc = forced["target_soc"]
            slot = {**slot, "spare_house_w": None}
        held = await self.manual_override_hold("ev", options, [switch], detect=False)
        if (held is not None and forced is not None and datetime.fromisoformat(forced["started_at"])
                > datetime.fromisoformat(held["manual_override"]["started_at"])):
            # Setting a charge override is an explicit request to charge now.
            await self.end_manual_override("ev")
            held = None
        if held is None and (changed := self.ev_started_outside(switch)):
            held = await self.ev_manual_override(options, switch, changed)
        if held is not None:
            return self.ev_held(held, switch)
        if current == 0 or disconnected or soc >= target_soc:
            self.forget_charging_seen("ev")
            reason = ("plan requests charging off" if current == 0 else
                      "vehicle disconnected" if connected in ("off", "false", "disconnected") else
                      "charge target reached")
            await self.command(switch, "off")
            return {"state": "stopped", "requested_current_a": current,
                    "execution_condition": ({"status": "temporarily_absent", "cause": "vehicle_disconnected"}
                        if connected in ("off", "false", "disconnected") and soc < target_soc else None),
                    "reason": "off slot, disconnected, or charge target reached",
                    "decision": {"kind": "ev", "charging": False, "current_a": 0, "reason": reason}}
        if (forced is not None and soc >= forced["target_soc"] - CAR_STOP_SHORT
                and self.actuator_state(switch).state == "off"
                and self.ownership.records["ev"].get("last_commands", {}).get(switch) == "on"):
            # The car stopped itself at the limit SHS raised, often one point
            # short of it: the target is reached, not stopped outside SHS.
            await self.end_ev_charge_override(options)
            await self.command(switch, "off")
            self.forget_charging_seen("ev")
            return {"state": "stopped", "requested_current_a": 0,
                    "reason": "The charge override reached its target; the car follows the plan again.",
                    "decision": {"kind": "ev", "charging": False, "current_a": 0,
                                 "reason": "charge override target reached"}}
        if forced is not None and self.car_stopped_itself("ev", options, switch):
            # SHS's own switch is still on: a stop in the car's app ends the
            # override, and the car stays stopped so it can be unplugged.
            await self.end_ev_charge_override(options)
            return {"state": "stopped", "requested_current_a": 0,
                    "reason": "The car stopped charging outside SHS, so the charge override has ended.",
                    "decision": {"kind": "ev", "charging": False, "current_a": 0,
                                 "reason": "charging stopped outside SHS"}}
        if changed := await self.ev_stopped_outside(switch):
            if forced is not None:
                await self.end_ev_charge_override(options)
            return self.ev_held(await self.ev_manual_override(options, switch, changed), switch)
        native = self.actuator_state(entity).attributes
        available = current
        if current > finite(native["max"]):
            # Some chargers expose their full range only once charging starts.
            # Apply a supported setting before enabling, then follow the
            # reported range on the next evaluation.
            ceiling = floor_native(current, native)
            if ceiling is None or ceiling < max(low, slot_minimum) or ceiling <= 0:
                raise ControlObservationError(f"{entity}: the car's available current is below the planned minimum",
                    entity, "Inspect the available current reported by the car.")
            available = float(ceiling)
        admitted = await self.ev_import_current(entity, switch, available, max(low, slot_minimum),
            maximum=min(high, slot_maximum), spare_house_w=slot.get('spare_house_w'),
            hold_spare_increase=slot.get('hold_spare_increase', False))
        admitted = self.ev_raise_held(entity, admitted, self.ev_power_entity(options, switch))
        if admitted == 0:
            # Zero is a charging pause, not necessarily a supported number
            # setting. Keep the scheduled target so meter events can resume it.
            await self.command(switch, 'off')
            return {'state': 'limited', 'requested_current_a': 0,
                    'reason': 'House import capacity is below the minimum charging current.',
                    'decision': {'kind': 'ev', 'charging': False, 'current_a': 0}}
        await self.command(entity, admitted)
        if forced is not None:
            await self.command(switch, "on")
            result = {"state": "commanded" if admitted >= current else "limited",
                      "requested_current_a": admitted, "reason": forced["reason"],
                      "charge_override": forced["row"],
                      "decision": {"kind": "ev", "charging": True, "current_a": admitted}}
            if admitted < current:
                result["reason"] += (f" House import capacity allows {admitted:g} A for now." if admitted < available
                                     else f" The car reports a limit of {available:g} A for now.")
            return result
        if admitted > current:
            return {"state": "commanded", "requested_current_a": admitted,
                    "reason": f"Using spare house capacity at {admitted:g} A. The plan requests {current:g} A.",
                    "decision": {"kind": "ev", "charging": True, "current_a": admitted}}
        await self.command(switch, "on")
        if admitted < current:
            reason = (f"House import capacity allows {admitted:g} A. The plan requests {current:g} A."
                      if admitted < available else
                      f"The car reports a limit of {available:g} A. The plan requests {current:g} A.")
            result = {"state": "limited", "requested_current_a": admitted, "reason": reason,
                      "decision": {"kind": "ev", "charging": True, "current_a": admitted}}
            if admitted == available:
                result["fix"] = {"kind": "entity", "entity_id": entity}
            return result
        return {"state": "commanded", "requested_current_a": current,
                "reason": "current and charge switch accepted; delivered power not inferred",
                "decision": {"kind": "ev", "charging": True, "current_a": current}}

    async def ev_stopped_outside(self, switch):
        """A stop made outside SHS: {switch: 'off'}, otherwise {}.

        A switch that has not reported charging since SHS switched it on is
        SHS's own command still landing, never an outside stop (20 November
        2026). Since 11 December 2026 an outside stop starts the car's device
        override instead of a one-minute pause.
        """
        if self.verifying:
            return {}
        record = self.ownership.records["ev"]
        reading = self.actuator_state(switch)
        commanded = record.get("last_commands", {}).get(switch)
        before = record.get("charging_seen")
        changed = {}
        # A one-minute pause journalled before 11 December 2026 has expired by now.
        legacy = record.pop("outside_stop_until", None) is not None
        if reading.state == "on":
            if commanded == "on" and self.reported_since_return(switch, reading):
                # Tessie's echo of SHS's own switch-on is not the car charging.
                record["charging_seen"] = True
        elif commanded == "on" and (before or self.switched_off_after_landing(switch, reading)):
            changed = {switch: "off"}
            record.pop("charging_seen", None)
        else:
            record.pop("charging_seen", None)
        if legacy or record.get("charging_seen") != before:
            await self.save()
        return changed

    def ev_started_outside(self, switch):
        """Charging switched on outside SHS after SHS's switch-off landed."""
        record = self.ownership.records.get("ev") or {}
        if self.verifying or record.get("last_commands", {}).get(switch) != "off":
            return {}
        reading = self.actuator_state(switch)
        if reading.state != "on" or not self.reported_since_return(switch, reading):
            return {}  # Still SHS's own switch-off landing, or not on.
        sent = getattr(self, "command_times", {}).get(switch)
        if sent is not None and datetime.now(timezone.utc) - sent < timedelta(seconds=MANUAL_OVERRIDE_SETTLE_SECONDS):
            return {}
        return {switch: "on"}

    async def ev_manual_override(self, options, switch, changed):
        record = self.ownership.records["ev"]
        readings = {switch: self.manual_override_reading(switch)}
        self.start_manual_override(record, "ev", options, {e: r for e, r in readings.items() if r is not None},
                                   changed, datetime.now(timezone.utc))
        await self.save()
        self.manual_override_changed()
        return await self.manual_override_hold("ev", options, [switch], detect=False)

    def ev_held(self, held, switch):
        charging = self.actuator_state(switch).state == "on"
        return {**held, "requested_current_a": 0,
                "decision": {"kind": "ev", "charging": charging, "current_a": 0,
                             "reason": "changed outside SHS"}}

    async def ev_charge_override(self, options, soc, disconnected, low, high):
        """The manual override's current, or None once it has ended or is absent.

        See docs/ev-charge-override.md. The override only adds charging: it
        never writes a setting while the device is not Controlling, and the
        charge limit it raised is the only setting it hands back.
        """
        store = getattr(self, "ev_override", None)
        if store is None or self.verifying or store.active is None:
            return None
        row = store.active
        target = row["target_soc"] / 100
        if row.get("ending") or disconnected or soc >= target:
            await self.end_ev_charge_override(options)
            return None
        limit_entity = options.get("ev_target_soc_entity")
        if (limit_entity and limit_entity.startswith("number.") and row.get("raised_limit") is None
                and self.fraction(limit_entity) < target):
            limit = self.actuator_state(limit_entity)
            saved = finite(limit.state)
            saved = int(saved) if saved.is_integer() else saved
            raised = rounded_limit(row["target_soc"], limit.attributes)
            await self.command(limit_entity, raised)
            await store.record_limit(saved, raised)
        remaining = options.get("ev_energy_remaining_entity")
        size = capacity_kwh(soc, finite(self.state(remaining).state) if remaining else None)
        now = datetime.now(timezone.utc)
        deadline = store.deadline()
        if size is None:
            current, need = high, None
        else:
            need = charge_need_kwh(soc, target, size, efficiency(options))
            current = override_current(need, deadline, now, low, high)
        slack = override_slack_h(need, deadline, now, high)
        self.device_deadline("charge_override", now + timedelta(minutes=5))
        if deadline is None:
            by = " as fast as possible"
        else:
            minutes = max(0, int((deadline - now).total_seconds() // 60))
            by = f" within {minutes // 60} h {minutes % 60} min"
        return {"current_a": current, "target_soc": target, "started_at": row["started_at"],
                "slack_h": slack, "row": {**row, "need_kwh": need},
                "reason": f"Charge override to {row['target_soc']:g}%{by}."}

    async def end_ev_charge_override(self, options):
        """Hand back the charge limit only if the car still reports what SHS set."""
        store = self.ev_override
        row = store.active
        limit_entity = options.get("ev_target_soc_entity")
        if row and row.get("raised_limit") is not None and limit_entity:
            state = self.state(limit_entity)
            try:
                unchanged = abs(finite(state.state) - row["raised_limit"]) < 1e-6
            except (TypeError, ValueError):
                unchanged = False
            if unchanged:
                await self.command(limit_entity, row["saved_limit"])
        await store.clear()
        (self.ownership.records.get("ev") or {}).pop("override_drawn", None)
        self.device_deadline("charge_override", None)

    def car_stopped_itself(self, device, options, switch):
        """The car drew power during the override and has drawn none for a minute.

        With the charger switch still on, only the car (its app, its screen)
        stops the charge. A car that stopped at its target is handled first.
        """
        record = self.ownership.records[device]
        if self.verifying or self.actuator_state(switch).state != "on" or record.get("last_commands", {}).get(switch) != "on":
            record.pop("override_drawn", None)
            return False
        entity = self.ev_power_entity(options, switch)
        reading = self.state(entity) if entity else None
        if reading is None or reading.state in ("unknown", "unavailable"):
            return False
        try:
            watts = finite(reading.state) * (1000 if reading.attributes.get("unit_of_measurement") == "kW" else 1)
        except (TypeError, ValueError):
            return False
        if watts >= CAR_DRAWING_W:
            record["override_drawn"] = True
            return False
        changed = getattr(reading, "last_changed", None) or getattr(reading, "last_updated", None)
        return bool(record.get("override_drawn") and watts < CAR_IDLE_W and changed is not None
                    and datetime.now(timezone.utc) - changed >= timedelta(seconds=CAR_STOP_SECONDS))

    def forget_charging_seen(self, device):
        record = self.ownership.records.get(device)
        if not self.verifying and record is not None:
            record.pop("charging_seen", None)

    def pool_temperature(self, entity, *, read_state=None):
        """Use the filtered temperature and validate availability of its raw source."""
        reader = read_state or self.state
        selected = entity
        visited = set()
        sources = {}
        temperature = None
        while True:
            if entity in visited:
                raise ControlObservationError(
                    f"{selected}: filter source cycle at {entity}", entity,
                    "Correct the Filter sensor's source so it does not refer back to itself.",
                )
            visited.add(entity)
            state = reader(entity)
            if state.attributes.get("unit_of_measurement") != "°C":
                raise ValueError(f"{entity}: pool control requires Celsius")
            value = finite(state.state)
            if entity == selected:
                temperature = value
            if self.inputs.platform(entity) != "filter":
                sources[entity] = None
                return temperature, sources
            source = state.attributes.get("entity_id")
            if not isinstance(source, str) or not source.startswith("sensor."):
                raise ControlObservationError(
                    f"{entity}: Filter sensor has no valid temperature source", entity,
                    "Check the source entity configured in this Filter sensor.",
                )
            sources[entity] = source
            entity = source

    def pool_request(self, options, slot, *, read_state=None, plan=None):
        reader = read_state or self.state
        if plan is None:
            plan, _ = self.binding_execution_plan("pool", options)
        key, mapping = pool_control_mapping(options, plan.get("device_models", []))
        fields = {}
        errors = pool_control_errors(options, mapping, field_errors=fields)
        if errors:
            error = ControlObservationError("; ".join(errors), None, "Complete the highlighted pool settings.")
            error.details["fix"] = {"kind": "fields", "fields": [
                {"key": field, "message": "; ".join(messages),
                 **({"scope": "mapping", "device_key": key} if field == "actuator_entity_ids" else {})}
                for field, messages in fields.items()]}
            raise error
        entity = mapping["actuator_entity_ids"][0]
        if (read_state or self.actuator_state)(entity).state not in ("on", "off"):
            raise ValueError(f"{entity}: pool control must report on or off")
        target = (plan.get("pool") or {}).get("stop_temperature_c")
        if target is None:
            error = ControlObservationError(
                "The plan is missing the pool's Stop at temperature.", None,
                "Refresh the plan after updating the planner. If this continues, check the website's pool preference and download diagnostics.")
            error.details["fix"] = {"kind": "diagnostics"}
            raise error
        target = finite(target)
        water, sources = self.pool_temperature(options.get("pool_water_temperature_entity"), read_state=reader)
        requested = finite(pool_requested_w(plan, slot))
        heating = pool_permission(plan, slot)
        on = heating and water < target
        reason = ("The pool heater is allowed to run as planned." if on else
                  "The water has reached your Stop at temperature; the pool heater is off." if heating else
                  "The plan is pausing pool heating; the pool heater is off.")
        return {"device_key": key, "control_entity": entity, "requested_switch_state": "on" if on else "off",
                "water_temperature_c": water, "stop_temperature_c": target,
                "requested_power_w": requested, "reason": reason,
                "decision": {"kind": "pool", "heating": on, "water_temperature_c": water,
                             "stop_temperature_c": target}}, sources

    async def execute_pool(self, options, slot):
        request, _ = self.pool_request(options, slot)
        entity = request["control_entity"]
        # Refuse shared targets before either controller can acquire ownership.
        for key, mapping in options.get("device_control_mappings", {}).items():
            if key == request["device_key"] or key in options.get("excluded_device_readings", []):
                continue
            if device_mode(options, "device:" + key) in EXECUTING_MODES and entity in actuator_targets(mapping):
                raise ValueError("another enabled device shares the pool actuator")
        self.check_targets("pool", [entity])
        await self.capture("pool", options, [entity])
        held = await self.manual_override_hold("pool", options, [entity])
        if held is not None:
            # The relay stays as it was set; report what it is, not what was planned.
            return {**request, **held, "requested_switch_state": self.actuator_state(entity).state}
        try:
            await self.command(entity, request["requested_switch_state"])
        except HeatPumpProtected as protection:
            return {**request, "requested_switch_state": "off", **protected_result(protection.row)}
        return {"state": "scheduled", **request}

    def check_targets(self, device, targets):
        """A new control entity is adopted through the select, never by a silent release."""
        record = self.ownership.records.get(device)
        if record is None:
            return
        # A pre-upgrade pool journal also named temperature settings, which are never written.
        owned = {entity for entity in record["originals"]
                 if device != "pool" or entity.split(".")[0] in ("switch", "input_boolean")}
        if owned != set(targets):
            raise ValueError("The control entity changed while this device was Controlling; set it to "
                             "Verification and back to Controlling to apply the change")

    def heating_permission_for(self, mapping, commanded, planned, demand):
        """The same active-cycle rule for execution and capacity feasibility."""
        entity = actuator_targets(mapping)[0]
        permission = self.actuator_state(entity).state
        if permission not in ('on','off'):
            raise ValueError('Hot-water permission switch must report on or off')
        # Only heating SHS permitted may finish; an outside ON during an
        # inhibition never acquires protection.
        permitted = permission == 'on' and commanded.get(entity,'on') == 'on'
        return heating_permission(planned,permitted,demand)

    async def pause_thermostat(self, device, options, entity, accepted=None, *, by_mode=False):
        """Stop a thermostat's call for heat while it stays in Heat.

        User requirement, 10 November 2026: a controller-driven pause never
        sends Off, which blanks the display of the laundry, master-bathroom
        and pool-bathroom thermostats. Only the setpoint moves, to the highest
        supported step at or below the thermostat's own temperature, so the
        call for heat ends whatever its dead zone. Scheduled import relief and
        manual heating-override relief share this routine. `accepted` is the
        target to return to; the pause keeps the first one it was given.

        A room heat pump (`by_mode`) is the exception (5 December 2026): its
        own setting is never written, so it pauses by Off and returns to Heat
        through the normal admitted Heat activation.
        """
        state = self.actuator_state(entity)
        if not entity.startswith('climate.'):
            raise HeatingDeferred('Thermostat cannot pause heating')
        if by_mode:
            if state.state not in ('heat', 'off') or not supports_heat_activation(state.attributes):
                raise HeatingDeferred('Thermostat cannot pause its current mode')
            if state.state == 'heat':
                record = await self.capture(device, options, [entity])
                record['heating_suspended'] = entity
                record['mode_commands'] = {entity: 'off'}
                await self.save()
                await self.command(entity, 'off')
            return {'state': 'manual', 'reason': 'Making room for a heating override'}
        record = self.ownership.records.get(device)
        if state.state == 'off' and record and record.get('heating_suspended') == entity:
            # Paused with Off by an earlier version. It is already not
            # heating; it returns to Heat when the pause clears.
            return {'state': 'manual', 'reason': 'Making room for a heating override'}
        if state.state != 'heat':
            raise HeatingDeferred('Thermostat cannot pause its current mode')
        attrs = state.attributes
        try:
            current, target = finite(attrs['current_temperature']), finite(attrs['temperature'])
            step, low = finite(attrs.get('target_temp_step', 0.1)), finite(attrs['min_temp'])
            if step <= 0:
                raise ValueError('invalid temperature step')
        except (KeyError, TypeError, ValueError) as error:
            raise ControlObservationError(f'{entity}: the thermostat does not report the temperature and setting '
                'a pause needs', entity, 'Check the thermostat’s own temperature and target.') from error
        pause = low + floor((current - low) / step + 1e-9) * step
        paused = (record or {}).get('heating_pause')
        sent = self.command_times.get(entity)
        if (paused and paused.get('entity') == entity and attrs.get('hvac_action') == 'heating' and target <= pause
                and (sent is None or datetime.now(timezone.utc) - sent >= timedelta(seconds=PAUSE_RESPONSE_SECONDS))):
            # The lower setting was acknowledged and the thermostat still
            # calls for heat: go one more supported step down.
            pause = target - step
        pause = max(low, min(pause, target))
        record = await self.capture(device, options, [entity])
        if not paused or paused.get('entity') != entity:
            record['heating_pause'] = {'entity': entity, 'target_c': target if accepted is None else accepted}
            await self.save()
        if pause < target:
            await self.command(entity, pause)
        return {'state': 'manual', 'reason': 'Making room for a heating override'}

    def shed_scheduled_heat(self, entity, state):
        return False

    def paused_room_is_warm(self, entity, state, planned):
        attrs = state.attributes
        try:
            if attrs.get('hvac_action') == 'heating':
                return False
            if attrs.get('hvac_action') not in ('idle', 'off'):
                raise ValueError('The thermostat’s heating state is unavailable')
            temperature = room_temperature(entity, state.state, attrs, self.inputs.temperature_unit())
            # Use the planned target for the same 0.5 °C start margin as the room model.
            return temperature > planned - 0.5
        except (KeyError, TypeError, ValueError) as error:
            raise ControlObservationError(str(error), entity,
                'Check the thermostat’s room temperature and heating state.') from error

    def controlled_room_temperature(self, options, room, plan):
        from .room_targets import current_room_temperature
        entity = (options.get('rooms', {}).get(room) or {}).get('temperature_entity_id')
        if not entity:
            raise ControlPlanError('Select the room temperature sensor in the room settings')
        try:
            return current_room_temperature(entity, self.observed_state, self.inputs.temperature_unit(), plan.get('room_group'))
        except (AttributeError, TypeError, ValueError) as error:
            raise ControlObservationError(str(error), entity,
                'Check the configured room thermometer group; existing settings are retained.', unavailable=True) from error

    def room_heat_request(self, device, options, plan, slot, *, target_c=None):
        """One read-only demand resolution for execution and capacity recovery."""
        from .room_targets import room_target, requested_heat
        key = device.removeprefix('device:')
        mapping = options['device_control_mappings'][key]
        model = next(m for m in plan['device_models'] if m['key'] == key)
        area = mapping.get('room_area_id')
        try:
            policy = None if target_c is not None else room_target(plan, slot, area, key)
        except ValueError as error:
            raise ControlPlanError(str(error)) from error
        temperature = self.controlled_room_temperature(options, area, plan)
        native = self.actuator_state(actuator_targets(mapping)[0])
        # Inverter Heat mode remains the latch while its compressor idles.
        previous = (native.state == 'on' if mapping['control_type'] == 'switch_schedule'
                    else native.state == 'heat' if heat_pump_by_mode(model, mapping)
                    else native.attributes.get('hvac_action') == 'heating')
        command = slot_command(slot, key) if target_c is None else {}
        economic = command.get('heating') is True or command.get('on_seconds') == 900
        if economic and heat_pump_by_mode(model, mapping):
            # A planned inverter run stays in Heat at the unit's own setting.
            # Floors and explicit overrides still use the room thermostat below.
            return not bool((slot or {}).get('heating_curtailed'))
        return requested_heat(temperature, target_c if policy is None else policy.target_c,
            economic=economic, floor=policy.floor_c if policy else None, previous=previous,
            curtailed=bool((slot or {}).get('heating_curtailed')))

    async def execute_device(self, device, options, slot, *, target_c=None, suspend_heat=False):
        try:
            return await self._execute_device(device, options, slot, target_c=target_c, suspend_heat=suspend_heat)
        except HeatPumpProtected as protection:
            # Nothing was sent: the unit is off and stays off until the test start.
            return protected_result(protection.row)

    async def _execute_device(self, device, options, slot, *, target_c=None, suspend_heat=False):
        key = device.removeprefix("device:")
        mapping = options["device_control_mappings"][key]
        selected, _ = self.binding_execution_plan(device, options)
        models = selected["device_models"]
        command = (slot_command(slot, key) if target_c is None
                   else {"type": mapping["control_type"], "target_c": target_c})
        if command["type"] == "unavailable":
            # A plan that cannot drive the device releases nothing; only the select does.
            # Positive availability observations can recover a known missing
            # entity; reading controls never executes this unavailable command.
            entities = set(actuator_targets(mapping))
            entities.update(value for key, value in mapping.items()
                if key in ("power", "temperature_entity_id") and isinstance(value, str))
            available = []
            for entity in sorted(entities):
                state = self.observed_state(entity)
                if state is not None and state.state not in ("unknown", "unavailable"):
                    available.append(entity)
            return {"state": "unsupported", "reason": self.holding(device, command["reason"]),
                    "execution_available_entities": available}
        kind = mapping["control_type"]
        errors = execution_setup_errors(mapping)
        if errors:
            raise ValueError("; ".join(errors))
        model = next(m for m in models if m["key"] == key)
        by_mode = heat_pump_by_mode(model, mapping)
        held = await self.manual_override_hold(device, options, actuator_targets(mapping), by_mode=by_mode)
        if held is not None:
            return held
        area = mapping.get('room_area_id')
        room_interval = (model.get('category') == 'heating' and command['type'] in ('heating_schedule', 'switch_schedule'))
        room_override = target_c is not None and model.get('category') == 'heating' and area
        room_demand = None
        if room_interval or room_override:
            room_demand = self.room_heat_request(device, options, selected, slot, target_c=target_c)
            if kind == 'switch_schedule':
                command = {'type':'switch_schedule', 'on_seconds':900 if room_demand else 0}
        interval_heat = command["type"] == "heating_schedule" or room_override and kind == 'setpoint'
        heat_requested = room_demand if room_demand is not None else command.get("heating") if interval_heat else None
        if interval_heat:
            model = next(m for m in models if m["key"] == key)
            if kind != "setpoint" or model.get("category") != "heating" or model.get("load_type") not in ("fixed_full_load", "duty_cycle", "inverter"):
                raise ControlPlanError("Interval heating requires a reviewed room Setpoint control")
            values = []
            for entity in actuator_targets(mapping) if by_mode else ():
                # Heat at the unit's own setting, or Off. No temperature is chosen or written.
                state = self.actuator_state(entity)
                if state.state == "off" and not heat_requested:
                    record = self.ownership.records.get(device)
                    relief = suspend_heat or (slot or {}).get('heating_curtailed')
                    if record and not relief and record.pop('heating_suspended', None):
                        # A pause ended with no heat wanted: Off is now the scheduled state.
                        record['mode_commands'] = {entity: 'off'}
                        await self.save()
                    return {"state": "commanded", "reason": "The scheduled thermostat is already Off",
                            "decision": {"kind": "setpoint", "heating": False, "mode": "off"}}
                if state.state not in ("heat", "off"):
                    raise ValueError("setpoint execution requires an active Celsius heating thermostat")
                if not supports_heat_activation(state.attributes):
                    raise ControlPlanError("The heat pump must offer both Heat and Off to follow scheduled heating")
                values.append(state.attributes.get("temperature"))
            for entity in () if by_mode else actuator_targets(mapping):
                state = self.actuator_state(entity)
                attrs = state.attributes
                if entity.startswith("climate."):
                    ambient = attrs.get("current_temperature")
                    low, high, step = attrs.get("min_temp"), attrs.get("max_temp"), attrs.get("target_temp_step")
                    if state.state == "off" and not heat_requested:
                        return {"state": "commanded", "reason": "The scheduled thermostat is already Off",
                                "decision": {"kind": "setpoint", "heating": False}}
                else:
                    sensor = mapping["temperature_entity_id"]
                    observed = self.state(sensor)
                    ambient = room_temperature(sensor, observed.state, observed.attributes, self.inputs.temperature_unit())
                    low, high, step = attrs.get("min"), attrs.get("max"), attrs.get("step")
                try:
                    ambient = finite(ambient)
                except (TypeError, ValueError) as error:
                    raise ControlObservationError("Live ambient temperature is unavailable", entity,
                        "Check the thermostat's current temperature; its settings are retained.") from error
                try:
                    values.append(heating_setpoint(heat_requested, ambient, low, high, step))
                except (TypeError, ValueError) as error:
                    raise ControlPlanError(str(error)) from error
            if len(values) != 1:
                raise ControlPlanError("Interval heating requires exactly one native control")
            command = {"type": "setpoint", "target_c": values[0]}
        # Scheduled or room-override heat on a heat pump is a mode, never a target.
        mode_control = by_mode and interval_heat
        room_relay = command["type"] == "room_relay"
        if room_relay:
            if (kind != "switch_schedule" or command["room_key"] != mapping.get("room_area_id")
                    or not heating_binding(options, device)
                    or not any(m["key"] == key and m.get("category") == "heating" for m in models)):
                raise ControlPlanError("The planned room no longer matches the heater's reviewed room and sensor")
        elif command["type"] != kind:
            raise ValueError("the website command does not match the reviewed local method")
        targets = actuator_targets(mapping)
        # Every enabled owner reserves its targets, even before it captures a
        # baseline. This refuses both sides of an overlap before either writes.
        for other_key, other in options.get("device_control_mappings", {}).items():
            if other_key != key and device_mode(options, "device:" + other_key) in EXECUTING_MODES and set(targets) & set(actuator_targets(other)):
                raise ValueError("another enabled device shares this actuator")
        system_targets = {options.get(field) for field in (
            "battery_charge_limit_entity", "battery_discharge_limit_entity", "battery_mode_entity",
            "ev_charge_switch_entity")}
        _, pool_mapping = pool_control_mapping(options, models)
        system_targets.update(pool_mapping.get("actuator_entity_ids", []))
        if set(targets) & system_targets:
            raise ValueError("actuator is assigned to a system controller")
        self.check_targets(device, targets)
        record = self.ownership.records.get(device)
        if suspend_heat:
            return await self.pause_thermostat(device, options, targets[0], by_mode=by_mode)
        model = next(m for m in models if m["key"] == key)
        charge_setback = (target_c is None and kind == 'setpoint' and slot.get('charge_setback')
            and targets[0].startswith('climate.') and model.get('category') == 'heating'
            and device_planning_path(model) == 'room')
        if not mode_control and record and (entity := record.get('heating_suspended')):
            state = self.actuator_state(entity)
            if state.state == 'off':
                if charge_setback:
                    step = finite(state.attributes.get('target_temp_step', 0.1))
                    origin = finite(state.attributes['min_temp'])
                    planned = rounded_setpoint(command['target_c'], origin, step)
                    if self.paused_room_is_warm(entity, state, planned):
                        # A paused thermostat already cannot start. Leave it
                        # paused until the room calls for heat or the slot changes.
                        return {'state': 'commanded', 'reason': 'Idle thermostat remains paused during planned charging',
                                'decision': {'kind': 'setpoint', 'heating': False, 'planned_target_c': planned}}
                await self.command(entity, 'heat')
                if not self.matches(entity, 'heat'):
                    raise HeatingDeferred('Resuming scheduled heating')
        reactivated = False
        if (kind == 'setpoint' and model.get('category') == 'heating'
                and device_planning_path(model) == 'room' and targets[0].startswith('climate.')
                and self.matches(targets[0], 'off')):
            entity = targets[0]
            mode = device_mode(options, device)
            if mode != ('control_verification' if self.verifying else 'controlling'):
                raise ControlPlanError('Room Heat activation requires heating control permission')
            if target_c is None and self.shed_scheduled_heat(entity, self.actuator_state(entity)):
                return self.scheduled_heat_limited()
            self.check_room_heat_activation(entity, command['target_c'])
            record = await self.capture(device, options, targets)
            # Heat may start at the saved target, even when the plan will lower it.
            reactivated = (record.get('mode_commands', {}).get(entity) == 'heat' if mode_control
                           else entity in record.get('last_commands', {}))
            await self.command(entity, 'heat', room_activation_target=command['target_c'])
            if mode_control:
                record['mode_commands'] = {entity: 'heat'}
            if not self.matches(entity, 'heat'):
                raise HeatingDeferred('Waiting for the room thermostat to report Heat')
        commanded = dict(record.get("last_commands", {})) if record else {}
        for entity in commanded:
            # Unavailable is unknown, never an external change.
            self.actuator_state(entity)
        # SHS owns a Controlling device (user requirement, 18 October 2026): a
        # setting changed outside SHS is switched back by the commands below, in
        # the evaluation the actuator's own state change starts. It never
        # suspends control or hands the device back.
        outside = {entity: self.state(entity).state for entity, value in commanded.items()
                   if not self.matches(entity, value)}
        if mode_control:
            # The unit's own setting belongs to its user. Only the mode SHS last sent is compared.
            last = (record or {}).get('mode_commands', {}).get(targets[0])
            outside = {targets[0]: 'heat'} if last == 'off' and self.matches(targets[0], 'heat') else {}
        values = {}
        demand = None
        water = is_hot_water(model)
        if water:
            if hot_water_setup_errors(mapping):
                raise HotWaterConfigurationError(mapping, key)
            demand = self.watts(mapping["power"])
        if kind == "setpoint":
            for entity in targets if mode_control else ():
                if self.state(entity).state not in ("heat", "off") or self.inputs.temperature_unit() != "°C":
                    raise ValueError("setpoint execution requires an active Celsius heating thermostat")
                values[entity] = "heat" if heat_requested else "off"
            for entity in () if mode_control else targets:
                state = self.state(entity)
                if entity.startswith("climate."):
                    if state.state != "heat" or self.inputs.temperature_unit() != "°C":
                        raise ValueError("setpoint execution requires an active Celsius heating thermostat")
                    step = finite(state.attributes.get("target_temp_step", 0.1))
                    origin = finite(state.attributes["min_temp"])
                else:
                    if state.attributes.get("unit_of_measurement") != "°C":
                        raise ValueError("temperature control must use Celsius")
                    step, origin = finite(state.attributes.get("step", 1)), finite(state.attributes["min"])
                values[entity] = rounded_setpoint(command["target_c"], origin, step)
            if target_c is None and ("room_target_c" in command or interval_heat and heat_requested) and self.shed_scheduled_heat(targets[0], self.actuator_state(targets[0])):
                await self.pause_thermostat(device, options, targets[0], by_mode=by_mode,
                                            accepted=None if mode_control else values[targets[0]])
                return self.scheduled_heat_limited()
        else:
            if room_relay or (target_c is not None and kind == "switch_schedule" and room_demand is None):
                sensor = mapping["temperature_entity_id"]
                measured = self.state(sensor)
                try:
                    temperature = room_temperature(sensor, measured.state, measured.attributes, self.inputs.temperature_unit())
                except (TypeError, ValueError) as error:
                    raise ControlObservationError(str(error), sensor, 'Check the configured room temperature sensor.') from error
                state = self.actuator_state(targets[0])
                target = command["target_c"]
                on = relay_heat(temperature, target, state.state) == 'on'
                if room_relay and self.shed_scheduled_heat(targets[0], state) and on:
                    await self.capture(device, options, targets)
                    await self.command(targets[0], 'off')
                    return self.scheduled_heat_limited()
            else:
                on = command["permitted"] if kind == "permit_inhibit" else command["on_seconds"] == 900
                if target_c is None and on and model.get("category") == "heating" and self.shed_scheduled_heat(targets[0], self.actuator_state(targets[0])):
                    await self.capture(device, options, targets)
                    await self.command(targets[0], 'off')
                    return self.scheduled_heat_limited()
            if water:
                on = self.heating_permission_for(mapping,commanded,command["permitted"],demand)
            values = {entity: "on" if on else "off" for entity in targets}
        reverted = {entity: state for entity, state in outside.items()
                    if target_c is None and entity in values and not self.matches(entity, values[entity])}
        if reactivated:
            reverted[targets[0]] = 'off'
        if reverted and not self.verifying:
            _LOGGER.warning("%s: switching back %s, changed outside SHS", device,
                            ", ".join(f"{entity} ({state})" for entity, state in reverted.items()))
        record = await self.capture(device, options, targets)
        if mode_control:
            record['mode_commands'] = dict(values)
        for entity, value in values.items():
            await self.command(entity, value)
        record.pop('charge_setback_c', None)
        record.pop('heating_suspended', None)
        record.pop('heating_pause', None)
        await self.save()
        if mode_control:
            decision = {"kind": kind, "heating": heat_requested, "mode": values[targets[0]]}
        elif kind == "setpoint":
            decision = {"kind": kind, "target_c": sorted(set(values.values())),
                        **({"heating": heat_requested} if interval_heat else {})}
        elif kind == "switch_schedule":
            decision = {"kind": kind, "on": on}
        else:
            decision = {"kind": kind, "permitted": on}
            if demand is not None:
                decision.update(heater_power_w=demand, planned_permitted=command["permitted"], finishing_heating=on and not command["permitted"])
        result = {"state": "commanded", "reason": "actuator targets acknowledged; delivered heat or power is not inferred",
                  "decision": decision}
        if reverted:
            result.update(reason="Switched back after a change outside SHS; " + result["reason"],
                          reverted_external_change=reverted)
        return result

    @staticmethod
    def scheduled_heat_limited():
        return {"state": "limited", "reason": "Scheduled heating paused for the house import limit",
                "heating_curtailed": True, "retry_automatically": True}

    def preview_state(self, entity):
        """Read real HA state without scheduling observations or changing journals."""
        state = self.inputs.read(entity) if entity else None
        return checked_state(state, entity)


    def preview_commands(self, slot, *, plan=None, options=None):
        """Describe intended targets without writes, simulation, or authority changes.

        Pool switching depends on current water readings; future execution
        recalculates it. Other adapters publish the same fields/basis/error shape.
        """
        options = self.options() if options is None else options
        previews = {}
        if slot.get("battery_command"):
            try:
                command = validate_battery_command(slot)
                mode = options[battery_mode_key(command)]
                mode_entity = options["battery_mode_entity"]
                if mode not in self.preview_state(mode_entity).attributes.get("options", []):
                    raise ValueError("Choose a supported battery mode in device setup")
                fields = [{"label": "Mode", "value": mode}]
                for direction in ("charge", "discharge"):
                    entity = options[f"battery_{direction}_limit_entity"]
                    state = self.inputs.read(entity)
                    value = battery_limit_value(entity, command[f"{direction}_limit_w"], state)
                    fields.append({"label": f"{direction.capitalize()} limit", "value": value,
                                   "unit": state.attributes["unit_of_measurement"]})
                previews["battery"] = {"fields": fields}
            except (KeyError, TypeError, ValueError) as err:
                previews["battery"] = {"error": str(err)}
        if slot.get("pool_w") is not None and options.get("pool_enabled"):
            try:
                if 'pool_permitted' in slot and pool_permission(plan, slot) is None:
                    previews["pool"] = {"fields": [{"label": "Pool heater", "value": "Existing settings retained"}]}
                    return previews
                request, _ = self.pool_request(options, slot, read_state=self.preview_state, plan=plan)
                fields = [{"label": "Pool heater", "value": request["requested_switch_state"].capitalize()},
                          {"label": "Water temperature", "value": request["water_temperature_c"], "unit": "°C"},
                          {"label": "Stop at", "value": request["stop_temperature_c"], "unit": "°C"}]
                previews["pool"] = {"fields": fields, "basis": "current_readings"}
            except (KeyError, TypeError, ValueError) as err:
                previews["pool"] = {"error": str(err)}
        return previews
