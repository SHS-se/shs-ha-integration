"""The days at home that a forecast for a day at home is learned from (docs/vacation-mode.md).

Home Assistant keeps quarter-resolution energy for about ten days, and that is
all the base load, each device's profile and the hot water's daily energy are
learned from. After a vacation every one of those quarters can be an empty
house's, so the first plans after coming home would expect an empty house.

The quarters measured while the house was empty are labelled, not dropped:

- A forecast for a quarter at home is learned from quarters at home only, and
  the clock that ages them stands still while the house is empty.
- The last quarters at home before a vacation are kept here, because Home
  Assistant will have forgotten them by the time they are needed. They leave as
  new days at home replace them.
- A forecast for a quarter inside the vacation is learned as it always was,
  from the last ten days as they were.

Nothing here can fail a plan: a record that cannot be read, or a store that
cannot be written, leaves the evidence as Home Assistant gave it.
"""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
import logging

from .vacation import began, moment, vacation_active

_LOGGER = logging.getLogger(__name__)


def labelled(vacation):
    """True when the record says when the home was empty. One from an older gateway does not."""
    return isinstance(vacation, dict) and isinstance(vacation.get('away'), list)


def stretches(vacation, now):
    """Every stretch the record says the home was empty, oldest first; the one in force ends at `now`."""
    found = []
    if labelled(vacation):
        for pair in vacation['away']:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                start, end = moment(pair[0]), moment(pair[1])
                if start is not None and end is not None and start < end:
                    found.append((start, min(end, now)))
        if vacation.get('enabled') is True:
            # Still switched on after its end: the gateway has not yet said it is over, and
            # until it does the stretch is the one it is about to record.
            begin, end = began(vacation), moment(vacation.get('end'))
            if begin is not None:
                found.append((begin, now if end is None else min(end, now)))
    merged = []
    for start, end in sorted(pair for pair in found if pair[0] < pair[1]):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def is_away(spans, when):
    return any(start <= when < end for start, end in spans)


def days_at_home(spans, when, reference):
    """Days between two moments, less the time the home was empty between them."""
    if when >= reference:
        return 0.0
    seconds = (reference - when).total_seconds()
    for start, end in spans:
        seconds -= max(0.0, (min(end, reference) - max(start, when)).total_seconds())
    return max(0.0, seconds) / 86_400


def _when(value):
    at = moment(value) if isinstance(value, str) else value if isinstance(value, datetime) and value.tzinfo else None
    return None if at is None else at.astimezone(timezone.utc)


def _number(value):
    return type(value) in (int, float) and isfinite(value)


@dataclass(frozen=True)
class HomeEvidence:
    """The quarters at home to learn a day at home from, and how they age."""
    totals: list
    devices: list
    spans: list
    # Quarters measured during a vacation that the window held and that were left out.
    left_out: int
    # Quarters at home that Home Assistant no longer has.
    remembered: int

    def elapsed_days(self, when, reference):
        return days_at_home(self.spans, when, reference)


def _pack(rows):
    starts = sorted(rows)
    keys = sorted({key for when in starts for key in rows[when][1]})
    return {
        'version': 1,
        'starts': [int(when.timestamp()) for when in starts],
        'total': [rows[when][0] for when in starts],
        'devices': {key: [rows[when][1].get(key) for when in starts] for key in keys},
    }


def _unpack(saved):
    if not isinstance(saved, dict) or saved.get('version') != 1:
        return {}
    starts, total, devices = saved.get('starts'), saved.get('total'), saved.get('devices')
    if not (isinstance(starts, list) and isinstance(total, list) and isinstance(devices, dict)
            and len(total) == len(starts)
            and all(isinstance(values, list) and len(values) == len(starts) for values in devices.values())):
        return {}
    rows = {}
    for index, seconds in enumerate(starts):
        if type(seconds) is not int:
            return {}
        rows[datetime.fromtimestamp(seconds, timezone.utc)] = (
            total[index] if _number(total[index]) else None,
            {key: values[index] for key, values in devices.items() if _number(values[index])},
        )
    return rows


class HomeDays:
    """Keeps the quarters at home that Home Assistant has since forgotten. One per house."""

    def __init__(self, store=None):
        self.store = store
        self.lock = asyncio.Lock()
        self.kept = None

    async def _load(self):
        if self.kept is not None:
            return
        saved = None
        if self.store is not None:
            try:
                saved = await self.store.async_load()
            except Exception as error:  # noqa: BLE001 - a lost memory is thinner evidence, never a failed plan
                _LOGGER.warning('The remembered days at home could not be read: %s', error)
        self.kept = _unpack(saved)

    async def _save(self, rows):
        self.kept = rows
        if self.store is None:
            return
        try:
            await self.store.async_save(_pack(rows))
        except Exception as error:  # noqa: BLE001
            _LOGGER.warning('The days at home could not be kept: %s', error)

    async def evidence(self, totals, devices, vacation, now, days):
        """The evidence for a day at home, or None when the home has not been empty and nothing is remembered.

        `totals` and `devices` are the household and device quarters Home
        Assistant has for the last `days` days, in the shape the estimators read.
        """
        if not labelled(vacation):
            # Not told when the home was empty: nothing is labelled, and nothing kept is touched.
            return None
        async with self.lock:
            await self._load()
            spans = stretches(vacation, now)
            if not spans and not self.kept:
                return None
            window = {}
            for row in totals:
                when, total = _when(row.get('start')), row.get('total_load_kwh')
                if when is not None and _number(total) and total >= 0:
                    window.setdefault(when, [None, {}])[0] = round(float(total), 5)
            for row in devices:
                when, values = _when(row.get('start')), row.get('device_energy_kwh')
                if when is not None and isinstance(values, dict):
                    window.setdefault(when, [None, {}])[1] = {
                        str(key): round(float(value), 5) for key, value in values.items() if _number(value)}
            home = {when: (total, values) for when, (total, values) in window.items() if not is_away(spans, when)}
            # A quarter Home Assistant still has speaks for itself; a kept one only where it has none.
            merged = {**self.kept, **home}
            young = {when: row for when, row in merged.items() if days_at_home(spans, when, now) <= days}
            if vacation_active(vacation, now):
                # The house is emptying its ten days of memory: keep what it still says about the days at home.
                if young.keys() != self.kept.keys():
                    await self._save(young)
            elif self.kept and not any(when in young for when in self.kept):
                # Every kept quarter has been replaced by a newer day at home.
                await self._save({})
            left_out, remembered = len(window) - len(home), sum(1 for when in young if when not in window)
            if not left_out and not remembered:
                # Home Assistant's ten days are all days at home: they are the evidence, exactly as given.
                return HomeEvidence(totals=totals, devices=devices, spans=spans, left_out=0, remembered=0)
            ordered = sorted(young)
            return HomeEvidence(
                totals=[{'start': when.isoformat(), 'total_load_kwh': young[when][0]}
                        for when in ordered if young[when][0] is not None],
                devices=[{'start': when.isoformat(), 'device_energy_kwh': young[when][1]}
                         for when in ordered if young[when][1]],
                spans=spans, left_out=left_out, remembered=remembered,
            )
