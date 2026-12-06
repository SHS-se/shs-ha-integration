"""Inputs and host effects required by the household planner.

Reads expose domain values, not an application framework. Hosts own task lifetime,
canonical settings and source I/O; constructing a household starts no jobs.
"""
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import Any, Protocol

from .controller_inputs import ObservedState


class HouseholdReadError(Exception):
    """A source operation failed without producing usable observations."""


class HouseholdRefreshError(Exception):
    """The first cloud status could not be loaded."""


class ConfigurationChanged(HouseholdReadError):
    """Canonical settings changed while admission was being requested."""


class RecordStore(Protocol):
    async def async_load(self) -> dict | None: ...
    async def async_save(self, value: dict) -> None: ...
    def async_delay_save(self, callback: Callable[[], dict], delay: float) -> None: ...


@dataclass(frozen=True)
class HomeFacts:
    latitude: float
    longitude: float
    language: str
    timezone: tzinfo


class HistorySource(Protocol):
    async def vehicle_readiness(self) -> dict | None: ...

    async def probe_sources(self, entities: set[str]) -> dict: ...

    async def statistics(self, start: datetime, end: datetime, entities: set[str],
                         period: str, units: dict | None, kinds: set[str]) -> dict: ...

    async def states(self, start: datetime, end: datetime, entities: list[str], *,
                     with_attributes: bool) -> dict[str, list[tuple[datetime, Any, dict | None]]]: ...

    async def hourly_forecast(self, entity: str) -> list[dict]: ...


@dataclass(frozen=True)
class HouseholdPorts:
    home: Callable[[], HomeFacts]
    options: Callable[[], dict]
    admit: Callable[[dict, dict], Awaitable[None]]
    read_state: Callable[[str], ObservedState | None]
    entity_ids: Callable[[], set[str]]
    entity_names: Callable[[], dict[str, str]]
    area_names: Callable[[], dict[str, str]]
    entity_areas: Callable[[], dict[str, str]]
    inventory: Callable[[], Awaitable[list[dict]]]
    battery_report: Callable[[str], dict | None]
    history: HistorySource
    utcnow: Callable[[], datetime]
    recovering: Callable[[], bool]
    repair: Callable[[str, str | None, dict[str, str]], None]
    publish: Callable[[], None]
    spawn: Callable[[Coroutine, str], Any]
    electrical_power_bounds: Callable[[dict[str, dict]], Awaitable[dict[str, float | None]]]
    electrical_device_draws: Callable[[dict[str, dict]], Awaitable[dict[str, dict]]]
    # Each room's dated list of thermometers (room_thermometers). A host that
    # keeps none gives every room its present thermometer for all time, as before.
    room_thermometers: Callable[[], dict] = dict
    # Told after each room catalogue upload whether this backend reads the
    # lists. A host gives a backend that does not none of them, so that
    # backend goes on reading every room exactly as it did before.
    room_thermometer_support: Callable[[bool], None] = lambda supported: None
    # Each room's further thermometers (room_thermometers, "further"). A host
    # that keeps none reads every room from its own sensor alone, as before.
    room_thermometer_groups: Callable[[], dict] = dict
    # The house's keeper of the quarters at home that Home Assistant has since
    # forgotten (home_days.HomeDays). A host that gives none keeps them in memory.
    home_days: Any = None
    # This backend's ledger of the hours a history repair checked (history_repair.HistoryLedger store).
    history_ledger: Any = None
