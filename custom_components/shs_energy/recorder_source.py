"""Read-only Home Assistant history and forecast adapters."""
import logging
from datetime import datetime, timedelta, timezone
from time import perf_counter, thread_time
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.components.recorder.statistics import statistics_during_period, statistic_during_period
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry, entity_registry
from .shs_core.grid_capacity import positive_power, power_setting_value, setting_peak_key
from .shs_core.household_ports import HouseholdReadError
from .shs_core.probe_evidence import probe_source_topology

_LOGGER = logging.getLogger(__name__)

class _DeviceLookup:
    """Look devices up by id; `DeviceRegistry.devices` stops being a mapping in 2027.9."""

    def __init__(self, registry):
        self.get = registry.async_get


class RecorderSource:
    """Read source rows; aggregation and planning belong to the household."""

    def __init__(self, hass):
        self.hass = hass

    async def probe_sources(self, entities):
        return probe_source_topology(entities, entity_registry.async_get(self.hass).entities,
            _DeviceLookup(device_registry.async_get(self.hass)), self.hass.states.get)

    async def power_peaks(self, entities):
        """Aggregate all retained short/long-term maxima, normalized by Recorder."""
        def read():
            return {entity:statistic_during_period(self.hass, None, None, entity,
                    {'max'}, {'power':'W'}).get('max') for entity in sorted(entities)}
        try:
            return await get_instance(self.hass).async_add_executor_job(read)
        except HomeAssistantError as error:
            raise HouseholdReadError(str(error)) from error

    async def setting_power_peaks(self, pairs):
        """Greatest recorded watts while each native power setting held one value.

        Settings keep no long-term statistics, so attribution is limited to the
        Recorder's retained setting states. Power maxima inside each span come
        from the same normalized statistics as the all-time peak.
        """
        def read():
            end = datetime.now(timezone.utc)
            start = end - timedelta(days=get_instance(self.hass).keep_days)
            settings = sorted({setting for _, setting in pairs})
            history = get_significant_states(self.hass, start, end, settings,
                include_start_time_state=True, significant_changes_only=False,
                minimal_response=False, no_attributes=True) or {}
            result = {}
            for setting in settings:
                spans = []
                for state in history.get(setting, []):
                    value = power_setting_value(state.state)
                    if spans and spans[-1][2] == value:
                        continue
                    at = max(start, state.last_changed)
                    if spans:
                        spans[-1][1] = at
                    spans.append([at, end, value])
                for sensor in sorted(sensor for sensor, paired in pairs if paired == setting):
                    for begin, finish, value in spans:
                        if value is None or finish <= begin:
                            continue
                        peak = positive_power(statistic_during_period(self.hass, begin, finish, sensor,
                                              {'max'}, {'power':'W'}).get('max'))
                        key = setting_peak_key(sensor, setting, value)
                        if peak is not None and peak > result.get(key, 0):
                            result[key] = peak
            return result
        try:
            return await get_instance(self.hass).async_add_executor_job(read)
        except HomeAssistantError as error:
            raise HouseholdReadError(str(error)) from error

    async def statistics(self, start, end, entities, period, units, kinds):
        requested = perf_counter()
        def read():
            started, cpu = perf_counter(), thread_time()
            rows = statistics_during_period(self.hass, start, end, entities, period, units, kinds)
            _LOGGER.debug('Recorder statistics: period=%s requested_ids=%s returned_ids=%s rows=%s '
                         'executor_wait_ms=%.1f read_wall_ms=%.1f read_cpu_ms=%.1f',
                         period, len(entities), len(rows), sum(len(values) for values in rows.values()),
                         (started-requested)*1000, (perf_counter()-started)*1000, (thread_time()-cpu)*1000)
            return rows
        try:
            return await get_instance(self.hass).async_add_executor_job(read)
        except HomeAssistantError as error:
            raise HouseholdReadError(str(error)) from error

    async def states(self, start, end, entities, *, with_attributes):
        try:
            history = await get_instance(self.hass).async_add_executor_job(
                lambda: get_significant_states(
                    self.hass, start, end, entities,
                    include_start_time_state=True, significant_changes_only=False,
                    minimal_response=False, no_attributes=not with_attributes,
                )
            )
        except HomeAssistantError as error:
            raise HouseholdReadError(str(error)) from error
        result = {}
        for entity, states in (history or {}).items():
            rows = []
            for state in states:
                changed = getattr(state, 'last_updated', None) or getattr(state, 'last_changed', None)
                if changed is not None:
                    rows.append((changed, getattr(state, 'state', None),
                                 dict(getattr(state, 'attributes', None) or {}) if with_attributes else None))
            result[entity] = rows
        return result

    async def hourly_forecast(self, entity):
        try:
            response = await self.hass.services.async_call(
                'weather', 'get_forecasts', {'entity_id': entity, 'type': 'hourly'},
                blocking=True, return_response=True,
            )
        except HomeAssistantError as error:
            raise HouseholdReadError(str(error)) from error
        return ((response or {}).get(entity) or {}).get('forecast') or []
