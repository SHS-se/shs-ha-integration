"""Remind the household to plug in the car before planned charging (docs/notifications.md).

The plan keeps charging an unplugged car, because it expects the car to be
plugged in by then. This tells the household when that has not happened. It
only reads: no plan, command or control decision depends on it.
"""
import asyncio
from datetime import datetime, time, timedelta, timezone
import logging

from .operating_modes import device_mode

_LOGGER = logging.getLogger(__name__)

KIND = 'car_plug'
LEAD = timedelta(hours=1)
# Local times at home. Nothing is sent outside FIRST to LAST. A reminder that
# would fall outside is sent at EVENING before, while the household is still up.
FIRST, EVENING, LAST = time(7), time(22, 30), time(23)
# Someone who just parked is given time to plug in.
SETTLED = timedelta(minutes=10)
# An ignored reminder is not repeated for every charging period of the same night or day.
AGAIN = timedelta(hours=12)
QUARTER = timedelta(minutes=15)
CHECK_SECONDS = 60
PLUGGED, UNPLUGGED = ('on', 'true', 'connected'), ('off', 'false', 'disconnected')


def utcnow():
    return datetime.now(timezone.utc)


def next_charge(plan, now):
    """The first unfinished charging period in the plan, as ISO times, or None."""
    start = end = None
    for slot in plan['plans']['priority']['slots']:
        begin = datetime.fromisoformat(slot['start'])
        if begin + QUARTER <= now or not (slot.get('ev_target_current_a') or 0) > 0:
            if start is not None:
                break
            continue
        if start is None:
            start = begin
        elif begin != end:
            break
        end = begin + QUARTER
    return None if start is None else dict(start=start.isoformat(), end=end.isoformat())


def remind_at(start, zone):
    """An hour before charging, or the evening before when that is in the night."""
    due = (start - LEAD).astimezone(zone)
    if due.time() >= EVENING:
        return datetime.combine(due.date(), EVENING, zone)
    if due.time() < FIRST:
        return datetime.combine(due.date() - timedelta(days=1), EVENING, zone)
    return due


class CarPlugReminder:
    """`read` gives an entity's state, `charge` the plan's next charging period, `post` sends the notice."""

    def __init__(self, store, *, read, options, charge, zone, on_vacation, wanted, post, now=utcnow):
        self.store, self.read, self.options, self.charge, self.zone = store, read, options, charge, zone
        self.on_vacation, self.wanted, self.post, self.now = on_vacation, wanted, post, now
        self.sent_at = None
        self.waiting_since = None
        self.wake = asyncio.Event()
        self.closed = False

    async def load(self):
        self.sent_at = (await self.store.async_load() or {}).get('sent_at')

    async def remember(self, sent_at):
        if sent_at != self.sent_at:
            await self.store.async_save({'sent_at': sent_at})
            self.sent_at = sent_at

    async def evaluate(self):
        """Send the reminder if it is due. Returns whether it was sent."""
        options, now = self.options(), self.now()
        cable, place = (self.read(options[key]) if options.get(key) else None
                        for key in ('ev_connected_entity', 'ev_location_entity'))
        if cable in PLUGGED or place not in (None, '', 'unknown', 'unavailable', 'home'):
            # Plugged in, or driven away: the next time is a new occasion.
            self.waiting_since = None
            await self.remember(None)
            return False
        if cable not in UNPLUGGED or place != 'home':
            return False  # A missing reading proves nothing, and does not restart the wait either.
        if self.waiting_since is None:
            self.waiting_since = now
        charge = self.charge()
        if (charge is None or now - self.waiting_since < SETTLED
                or not options.get('ev_enabled', True) or '$ev' in options.get('excluded_device_readings', ())
                or device_mode(options, 'ev') != 'controlling'
                or self.on_vacation(now) or not self.wanted()):
            return False
        start, end = datetime.fromisoformat(charge['start']), datetime.fromisoformat(charge['end'])
        zone = self.zone()
        local = now.astimezone(zone)
        if (not remind_at(start, zone) <= now < end or not FIRST <= local.time() < LAST
                or self.sent_at is not None and now - datetime.fromisoformat(self.sent_at) < AGAIN):
            return False
        at = f'{start.astimezone(zone):%H:%M}'
        await self.post(KIND, f'{KIND}:{now.isoformat()}', KIND, 'Plug in the car',
            f'The car is at home but not plugged in. SHS plans to start charging it at {at}.' if now < start else
            'The car is at home but not plugged in. SHS plans to charge it now.',
            until=min(end, datetime.combine(local.date(), LAST, zone)), shown=False)
        await self.remember(now.isoformat())
        return True

    async def run(self):
        while not self.closed:
            try:
                await self.evaluate()
            except Exception:
                _LOGGER.exception('The plug-in reminder could not be checked; control continues')
            try:
                await asyncio.wait_for(self.wake.wait(), CHECK_SECONDS)
            except TimeoutError:
                pass

    def close(self):
        self.closed = True
        self.wake.set()
