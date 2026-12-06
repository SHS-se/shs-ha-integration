"""Durable vacation mode: a switch, a start and an end (docs/vacation-mode.md).

The record is the household's own statement that the home is empty between two
moments. The planner makes the schedule from it; nothing here chooses a
temperature or writes to a device.

It also remembers when the home was empty: `away` is the stretches that vacation
mode was in force, oldest first, and `since` is when the switch was last turned
on. Forecasts for a day at home are learned from days at home (home_days.py).
"""
import asyncio
from datetime import datetime, timezone

FIELDS = ('enabled', 'start', 'end')
# What the record held before it remembered when the home was empty.
FIRST_KEYS = {'revision', *FIELDS}
# Stretches kept. Only the last few weeks are ever read; a dozen is years of holidays.
AWAY_KEPT = 12


def utcnow():
    return datetime.now(timezone.utc)


def empty():
    return dict(revision=0, enabled=False, start=None, end=None, since=None, away=[])


def moment(value):
    """An aware moment from a stored ISO string; None when there is none or it cannot be read."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def vacation_active(value, now):
    """True between start and end while switched on. An unreadable record is no vacation."""
    if not isinstance(value, dict) or value.get('enabled') is not True:
        return False
    start, end = moment(value.get('start')), moment(value.get('end'))
    return (start is None or start <= now) and (end is None or now < end)


def began(value):
    """When the vacation in the record began: its start, or the moment it was switched on if that was later."""
    if not isinstance(value, dict):
        return None
    return max((at for at in (moment(value.get('start')), moment(value.get('since'))) if at is not None), default=None)


def closed(value, until):
    """The record's stretches away with the vacation in force ended at `until`."""
    away = [list(pair) for pair in value.get('away') or []]
    begin = began(value)
    if begin is not None and begin < until:
        away.append([begin.astimezone(timezone.utc).isoformat(), until.astimezone(timezone.utc).isoformat()])
    return away[-AWAY_KEPT:]


def snapshot_value(value):
    """What a planning snapshot carries, or None when the gateway has reported no record."""
    if not isinstance(value, dict):
        return None
    return {key: value.get(key) for key in ('revision', *FIELDS)}


def planning_key(value):
    """What a plan depends on: nothing while switched off, else the two moments."""
    if not isinstance(value, dict) or value.get('enabled') is not True:
        return 'off'
    return f"on|{value.get('start')}|{value.get('end')}"


def planned_for(submitted, key, now):
    """Whether a plan made under ``submitted`` already plans for the vacation as ``key`` says.

    A plan knows a vacation's end and plans the quarters after it as normal,
    so a vacation that ran to its end needs no new plan (owner decision,
    6 December 2026). Switched off early, moved or switched on, it does.
    """
    if submitted == key:
        return True
    if key != 'off' or not isinstance(submitted, str) or not submitted.startswith('on|'):
        return False
    end = moment(submitted.rsplit('|', 1)[-1])
    return end is not None and end <= now


class VacationMode:
    def __init__(self, store, changed, *, now=utcnow):
        self.store, self.changed, self.now = store, changed, now
        self.lock = asyncio.Lock()
        self.value = empty()
        self.timer = None
        self.closed = False

    async def load(self):
        saved = await self.store.async_load()
        if isinstance(saved, dict) and set(saved) == FIRST_KEYS:
            # Written before the record remembered when the home was empty.
            saved = {**saved, 'since': None, 'away': []}
        if isinstance(saved, dict) and set(saved) == set(empty()) and isinstance(saved['away'], list):
            self.value = saved
        await self.elapse()

    def close(self):
        self.closed = True
        self.cancel()

    def cancel(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None

    @property
    def active(self):
        return vacation_active(self.value, self.now())

    def view(self):
        return {**self.value, 'active': self.active}

    def schedule(self):
        """Wake at the start, so the entities change then, and at the end, to switch off."""
        self.cancel()
        if self.closed or not self.value['enabled']:
            return
        now = self.now()
        upcoming = [at for at in (moment(self.value['start']), moment(self.value['end'])) if at is not None and at > now]
        if upcoming:
            self.timer = asyncio.get_running_loop().call_later(
                (min(upcoming) - now).total_seconds(), self.due)

    def due(self):
        if not self.closed:
            asyncio.get_running_loop().create_task(self.elapse(notify=True))

    async def elapse(self, notify=False):
        """Switch off once the end has passed; the moments are kept for the next vacation."""
        async with self.lock:
            end = moment(self.value['end'])
            if self.value['enabled'] and end is not None and end <= self.now():
                new = {**self.value, 'enabled': False, 'since': None, 'away': closed(self.value, end),
                       'revision': self.value['revision'] + 1}
                await self.store.async_save(new)
                self.value = new
            self.schedule()
        if notify and not self.closed:
            self.changed()

    async def change(self, field, value):
        if field not in FIELDS:
            raise ValueError('Invalid vacation control')
        async with self.lock:
            now = self.now()
            new = dict(self.value)
            if field == 'enabled':
                if type(value) is not bool:
                    raise ValueError('Vacation mode is on or off')
                new['enabled'] = value
                if value != self.value['enabled']:
                    new['since'] = now.astimezone(timezone.utc).isoformat() if value else None
            else:
                if value is not None and moment(value) is None:
                    raise ValueError('Enter a date and time')
                new[field] = None if value is None else moment(value).astimezone(timezone.utc).isoformat()
            start, end = moment(new['start']), moment(new['end'])
            if new['enabled']:
                # Only a vacation that is switched on has to make sense; the moments of
                # an earlier one stay as they were until the next is set.
                if end is not None and end <= now:
                    raise ValueError('Set a vacation end in the future before switching vacation mode on')
                if start is not None and end is not None and end <= start:
                    raise ValueError('The vacation must end after it starts')
            if {key: new[key] for key in FIELDS} == {key: self.value[key] for key in FIELDS}:
                return self.value
            if vacation_active(self.value, now) and not vacation_active(new, now):
                # The home was empty until this moment, however the vacation was ended.
                new['away'] = closed(self.value, now)
            new['revision'] = self.value['revision'] + 1
            await self.store.async_save(new)
            self.value = new
            self.schedule()
        if not self.closed:
            self.changed()
        return new
