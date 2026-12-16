"""A circuit breaker on heat pump starts (docs/heat-pump-protection.md).

User requirement, 16 December 2026: SHS switched an air conditioner between
Heat and Off every few seconds. Whatever decided it, and whatever goes wrong
next time, SHS may not start a heat pump again and again. The breaker sits at
the command itself, after every other decision. It only withholds a start: it
never stops a unit, delays a stop or writes to a device.

Its state is one row in the device's durable ownership record, so a restart
keeps it and leaving Controlling clears it.
"""
from datetime import datetime, timedelta

ROW = 'heat_pump_protection'
WINDOW = timedelta(minutes=60)
# Starts SHS may send within the window. The next one trips the breaker.
MAXIMUM_STARTS = 3
# How long a tripped breaker withholds starts before it allows one to test.
RETRY_AFTER = timedelta(minutes=60)
# A start whose report is still landing is sent again; that is the same start.
SAME_START = timedelta(seconds=90)
# A compressor draws little for its first minutes: about two until it starts
# and ten until full power (measured 16 December 2026). Until then the power
# it is about to use stays reserved for it.
RAMP = timedelta(minutes=10)


class HeatPumpProtected(Exception):
    """This start is withheld. Nothing was sent."""

    def __init__(self, row, *, tripped_now):
        super().__init__('Heat pump start withheld')
        self.row, self.tripped_now = row, tripped_now


def is_heat_pump(device, model):
    """Every Inverter load, and the pool heater whichever load type it has."""
    if device == 'pool':
        return True
    return (device.startswith('device:') and (model or {}).get('load_type') == 'inverter'
            and model.get('category') not in ('ev_charging', 'battery'))


def _at(row, key):
    value = row.get(key)
    return datetime.fromisoformat(value) if value else None


def _recent(row, now):
    return [start for start in row.get('starts', ()) if now - datetime.fromisoformat(start) < WINDOW]


def withheld_until(record, now):
    """When a tripped breaker allows its test start, or None when it withholds nothing."""
    until = _at((record or {}).get(ROW, {}), 'retry_at')
    return until if until is not None and now < until else None


def check_start(record, now):
    """Raise HeatPumpProtected when this start may not be sent, tripping if needed."""
    row = record.get(ROW)
    if row is None:
        return
    if withheld_until(record, now) is not None:
        raise HeatPumpProtected(row, tripped_now=False)
    last = _at(row, 'last_start')
    if row.get('on') and last is not None and now - last < SAME_START:
        return
    retry_at = _at(row, 'retry_at')
    if retry_at is not None and now - retry_at >= WINDOW and not _recent(row, now):
        # It worked normally for a whole window after the test start.
        row.pop('retry_at'), row.pop('tripped_at')
        retry_at = None
    recent = _recent(row, now)
    if len(recent) >= (MAXIMUM_STARTS if retry_at is None else 1):
        row.update(tripped_at=now.isoformat(), retry_at=(now + RETRY_AFTER).isoformat(),
                   tripped_starts=len(recent), starts=recent, on=False)
        raise HeatPumpProtected(row, tripped_now=True)


def note_start(record, now):
    """SHS sent a start."""
    row = record.setdefault(ROW, {})
    last = _at(row, 'last_start')
    if row.get('on') and last is not None and now - last < SAME_START:
        return
    row.update(starts=[*_recent(row, now), now.isoformat()], last_start=now.isoformat(), on=True)


def note_stop(record):
    """SHS sent a stop."""
    if ROW in record:
        record[ROW]['on'] = False


def ramping(record, now):
    """Whether SHS started the unit so recently that its draw does not show its demand yet."""
    row = (record or {}).get(ROW, {})
    last = _at(row, 'last_start')
    return bool(row.get('on')) and last is not None and now - last < RAMP


def explain(row):
    count = row.get('tripped_starts', MAXIMUM_STARTS)
    again = 'again ' if count < MAXIMUM_STARTS else ''
    times = 'once' if count == 1 else f'{count} times'
    return (f'SHS stopped starting this heat pump to protect it: SHS had {again}started it {times} within an hour '
            'and was about to start it once more. It stays off until SHS tries one start')


def result(row):
    """The held status: nothing was sent, and the unit stays off until the test start."""
    return {'state': 'fault', 'reason': explain(row) + ' at the time shown.',
            'next_step': 'Check what keeps switching it. To start again now, set the device to Verification and back to Controlling.',
            'retry_automatically': True, 'execution_blocked': True, 'needs_attention': True,
            'heat_pump_protection': {key: row[key] for key in ('tripped_at', 'retry_at', 'tripped_starts')}}
