"""One room temperature from a room's group of thermometers.

A room keeps its own "Room temperature" sensor, here the reference, and may be
given further thermometers. They are not averaged. Every source is put on the
reference's scale by its steady offset, the sources that report most finely
form the value, and the others watch: they show when a source departs from
the room, and one that follows the room stands in when no finer source is
healthy. A source that stops is noticed by itself, by time alone: how long
depends only on how finely it reports.

Everything is read from Recorder statistics (mean, minimum and maximum per
interval), so a replay of retained history resolves the same way. What is
learned about a source is taken from the hours before the day an interval
falls on, never from the interval itself:

- its offset to the reference, the median difference of their hourly means;
- its spread, how far that difference usually strays from the offset. A source
  that strays far does not follow the room (a sensor on the ceiling above a
  heater, say). It never forms the value.

A source's step, the size of its reports while the room moves, and its
finest step, the smallest change it reports, are measured from its raw
reports by the caller and passed in.

Rules, in order, for one interval:

1. A source that has shown one value for its stuck time or longer is stuck,
   and stays so until it changes. The stuck time is three hours for a source
   that reports to 0.01 °C and proportionally longer for one whose finest
   step is larger (``stuck_after``); three hours while its finest step is
   not known. Time is the only test: what other sources did meanwhile does
   not matter.
1b. A healthy source that follows the room and still shows the value it
   showed when the room, by the other such sources, was further away than
   its steps allow is lagging, and is left out while that lasts
   (``lag_limit``). Only when the others then form a value: a source is
   never judged against itself, and never where the others give none.
2. Of the healthy sources that follow the room: with three or more, one that
   departs from their median is left out. Two that disagree give no reading:
   nothing says which is right.
3. The value is formed by those that measure (the reference, and a further
   source that reports at least as finely): one alone, the mean of two, the
   median of three or more. With none, the sources that stand in form it the
   same way.
4. With no healthy source that follows the room there is no reading.
"""
from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from statistics import median

HOUR = timedelta(hours=1)
# Hours of both sources' readings an offset is taken from, and the fewest that give one.
LEARNING_HOURS = 168
MINIMUM_LEARNING_HOURS = 24
# A source whose hourly difference to the reference strays further than this
# from its offset, one hour in twenty, does not follow the room.
FOLLOWS_SPREAD_C = 0.75
# Used for a source whose own figure is not known yet.
UNKNOWN_SPREAD_C = 0.75
DEFAULT_STEP_C = 0.5
# A further source measures when its step is at most this many times the reference's.
MEASURES_STEP_RATIO = 1.25
# No two sources are held to closer agreement than this.
TOLERANCE_FLOOR_C = 1.0
# A source that has shown one value for its stuck time is stuck (owner,
# 1 December 2026: "stuck means stuck"; the only threshold is the time). The
# time grows with the smallest change the source reports (owner, 13 December
# 2026): a source cannot show a new value until the room has moved by about
# that much, and in a steady room that takes a coarse source many hours.
#   stuck_after = BASE_STUCK_AFTER x max(1, finest step / BASE_STEP_C)
# Measured on 39 healthy sources over 14 days, half of them in an unheated
# home, counting whole quarter-hours between two changes: sources reporting
# to 0.01 °C went up to 2 hours without a change, to 0.06 °C up to 10.5
# hours, to 0.5 °C up to 36 hours and to 1 °C up to 41 hours. The 0.06 °C
# source needs a base step below 0.017 °C; this one allows it 14.4 hours. A
# 0.01 °C source is stuck after three hours, as before, and so is one whose
# finest step is not known: assuming it coarse would let a stopped room
# sensor form the room's value until its reports had been read.
# A run is counted over the hours the caller read, a week before the window
# as a rule: a time longer than that (a source in 1 °C steps) is not reached.
BASE_STUCK_AFTER = timedelta(hours=3)
BASE_STEP_C = 0.0125
# A source that shows one value while the room moves on is not following it
# (owner, 13 December 2026, beside the stuck time: a coarse source that has
# stopped is otherwise counted healthy for days). The room's movement is read
# from the other sources. Each is allowed LAG_STEPS of its own step or finest
# step, whichever is larger: the source judged, for how far the room may move
# before it reports; a source that says the room moved, for how far it may
# itself have jumped while the room barely did. On the same 14 days twice the
# step, without the second allowance, called 11 of the healthy sources not
# following in 115 quarter-hours: a fine one whenever a coarse one beside it
# jumped a whole step, and one that reports hourly within a single hour of
# heating. Three times, with both allowances, called none, a sensor in a
# floor beside fast-moving air included. No source is held closer than it
# may stray and still follow.
LAG_STEPS = 3
LAG_FLOOR_C = FOLLOWS_SPREAD_C
# Fewest changes between reports that give a step.
MINIMUM_STEP_REPORTS = 20
# The rules' revision. A room with further thermometers sends its history
# again once when it changes, so that what it sent is what the rules now give.
# 2: stuck is one value for three hours, whatever the other sources did.
# 3: the stuck time scales with the source's finest step (stuck_after).
RULES_REVISION = 3


@dataclass(frozen=True)
class Member:
    """One source of a room: an entity and the time it counts from and to."""
    entity_id: str
    since: datetime | None = None
    until: datetime | None = None

    def counts(self, at: datetime) -> bool:
        return (self.since is None or at >= self.since) and (self.until is None or at < self.until)


@dataclass(frozen=True)
class Learned:
    offset_c: float
    spread_c: float
    hours: int

    @property
    def follows(self) -> bool:
        return self.spread_c <= FOLLOWS_SPREAD_C


@dataclass(frozen=True)
class Resolution:
    """What a room's temperature was formed from in one interval."""
    value: float | None
    # The sources whose readings formed the value.
    used: tuple[str, ...] = ()
    # What each source that did not form the value was doing: "ready" (it
    # follows the room and would stand in), "watching" (it does not follow the
    # room), "learning", "stuck", "lagging", "left_out" or "absent".
    notes: tuple[tuple[str, str], ...] = ()
    # Why there is no value, when there is none: "disagree" or "no_source".
    reason: str | None = None
    # Per source noted "lagging", how far the room has moved since it last changed.
    lags: tuple[tuple[str, float], ...] = ()


def report_step(values) -> float | None:
    """A source's step: how large its changes between reports are, nine times in ten.

    ``values`` are its reported readings in order. A value shown again after a
    gap is not a report, so repeats count for nothing.
    """
    changes, last = [], None
    for value in values:
        if type(value) not in (int, float) or value != value:
            continue
        if last is not None and value != last:
            changes.append(abs(value - last))
        last = value
    if len(changes) < MINIMUM_STEP_REPORTS:
        return None
    changes.sort()
    return round(changes[min(len(changes) - 1, int(0.9 * len(changes)))], 2)


def finest_step(values) -> float | None:
    """A source's finest step: the smallest change between its reports.

    ``values`` as for ``report_step``, and as few changes give none. The step
    says how far a source lets the room move before it reports; this says how
    little the room must move before the source can show another value at all.
    """
    changes, last = [], None
    for value in values:
        if type(value) not in (int, float) or value != value:
            continue
        if last is not None and round(abs(value - last), 2) > 0:
            changes.append(round(abs(value - last), 2))
        last = value
    return min(changes) if len(changes) >= MINIMUM_STEP_REPORTS else None


def stuck_after(finest_step_c=None) -> timedelta:
    """How long a source with this finest step shows one value before it is stuck."""
    if type(finest_step_c) not in (int, float) or not finest_step_c > 0:  # Not known, or not a step.
        return BASE_STUCK_AFTER
    try:
        return BASE_STUCK_AFTER * max(1.0, finest_step_c / BASE_STEP_C)
    except (OverflowError, ValueError):  # Too coarse for any time to tell.
        return timedelta.max


def _percentile(values, share):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))]


def _flat(row) -> bool:
    return row[1] is not None and row[2] is not None and row[1] == row[2]


def _runs(sources, series, order):
    """Per source, for each interval in which it shows one value, when it began to show it.

    A source's run is the stretch over which it has shown one unchanging
    value. A missing interval neither ends a run nor adds to it.
    """
    runs = {source: {} for source in sources}
    run = {source: None for source in sources}   # (value, start of the run)
    for at in order:
        for source in sources:
            row = series[source].get(at)
            if row is None:
                continue
            value = row[1] if _flat(row) else None
            if value is None:
                run[source] = None
                continue
            if run[source] is None or run[source][0] != value:
                run[source] = (value, at)
            runs[source][at] = run[source][1]
    return runs


def _stuck(sources, runs, finest=None):
    """Per source, the interval starts at which it is stuck.

    Once a source's run is as long as ``stuck_after`` gives for its finest
    step, the source is stuck, until it shows another value.
    """
    after = {source: stuck_after((finest or {}).get(source)) for source in sources}
    return {source: {at for at, since in runs[source].items() if at - since >= after[source]} for source in sources}


def lag_allowed(step_c=None, finest_step_c=None) -> float:
    """How far a source with these steps may be behind the room, or ahead of it, with nothing wrong."""
    known = [value for value in (step_c, finest_step_c) if type(value) in (int, float) and 0 < value < float("inf")]
    return LAG_STEPS * (max(known) if known else DEFAULT_STEP_C)


def lag_limit(step_c=None, finest_step_c=None) -> float:
    """How far the room may move while a source shows one value before the source is not following it."""
    return max(LAG_FLOOR_C, lag_allowed(step_c, finest_step_c))


def _room_moved(source, at, since, others, series, times, anchors, allowed):
    """How far the room has moved since ``since`` by the other sources, or None when none says.

    Each other source's movement is by its own readings, so its offset drops
    out, less what it may itself have missed or overshot; of several, the
    median. The reading it moved from is the one it gave when ``source``
    began to show its value, or its first after.
    """
    moved = []
    for other in others:
        now = series[other].get(at)
        if other == source or now is None:
            continue
        if (source, since, other) not in anchors:
            index = bisect_left(times[other], since)
            anchors[source, since, other] = series[other][times[other][index]][0] if index < len(times[other]) else None
        start = anchors[source, since, other]
        if start is not None:
            excess = max(0.0, abs(now[0] - start) - allowed(other))
            moved.append(excess if now[0] >= start else -excess)
    return abs(median(moved)) if moved else None


def learn(reference, members, hourly, stuck, before):
    """Each member's offset and spread from the hours before ``before``.

    Only hours in which both the member and the reference have a mean, neither
    is stuck and the member counts for the room; the most recent
    ``LEARNING_HOURS`` of them. Fewer than ``MINIMUM_LEARNING_HOURS``: nothing
    is learned and the member cannot form the value.
    """
    learned = {}
    own = hourly.get(reference, {})
    for member in members:
        rows = hourly.get(member.entity_id, {})
        differences = []
        for at in sorted((at for at in rows if at < before and at in own), reverse=True):
            if not member.counts(at) or at in stuck.get(member.entity_id, ()) or at in stuck.get(reference, ()):
                continue
            differences.append(rows[at][0] - own[at][0])
            if len(differences) == LEARNING_HOURS:
                break
        if len(differences) >= MINIMUM_LEARNING_HOURS:
            offset = median(differences)
            learned[member.entity_id] = Learned(round(offset, 4),
                round(_percentile([abs(value - offset) for value in differences], 0.95), 4), len(differences))
    return learned


def _agreement(reference, learned):
    def spread(source):
        if source == reference:
            return 0.0
        known = learned.get(source)
        return known.spread_c if known else UNKNOWN_SPREAD_C

    def agreement(source):
        return max(TOLERANCE_FLOOR_C, 3 * spread(source))

    return agreement


def resolve(reference, members, hourly, window, *, steps=None, finest=None, reference_since=None):
    """A room's temperature for every interval of ``window``.

    ``hourly`` holds each source's hourly rows from before the window, and
    ``window`` its rows for the intervals to resolve, both as
    ``{entity: {start: (mean, low, high)}}``; low and high may be ``None``.
    ``members`` are the further sources. ``reference_since`` is when the
    reference began to serve this room, when it has not always: nothing before
    it says anything about this room. ``steps`` and ``finest`` are each
    source's step and finest step where known. Returns ``({start: Resolution},
    {entity: Learned})``, the second as of the window's last day.
    """
    steps = steps or {}
    members = [member for member in members if member.entity_id != reference]
    sources = [reference, *dict.fromkeys(member.entity_id for member in members)]
    by_entity = {}
    for member in members:
        by_entity.setdefault(member.entity_id, []).append(member)
    if reference_since is not None:
        hourly = {source: {at: row for at, row in rows.items() if at >= reference_since}
                  for source, rows in hourly.items()}
    starts = sorted({at for source in sources for at in window.get(source, {})})
    if not starts:
        return {}, {}
    earlier = sorted({at for source in sources for at in hourly.get(source, {}) if at < starts[0]})
    series = {source: {**{at: row for at, row in hourly.get(source, {}).items() if at < starts[0]},
                       **window.get(source, {})} for source in sources}
    order = earlier + starts

    def counts(source, at):
        return source == reference or any(member.counts(at) for member in by_entity[source])

    # A source says nothing about the room outside the time it counts for it.
    series = {source: {at: row for at, row in rows.items() if counts(source, at)} for source, rows in series.items()}
    runs = _runs(sources, series, order)
    stuck = _stuck(sources, runs, finest)
    times, anchors = {source: sorted(rows) for source, rows in series.items()}, {}
    allowed = lambda source: lag_allowed(steps.get(source), (finest or {}).get(source))
    result, last = {}, {}
    days = {}
    for at in starts:
        day = at.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        if day not in days:
            learned = learn(reference, members, {source: {when: row for when, row in rows.items() if when < starts[0]}
                                                 for source, rows in series.items()}, stuck, day)
            days[day] = (learned, _agreement(reference, learned))
        learned, agreement = days[day]
        last = learned
        own_step = steps.get(reference) or DEFAULT_STEP_C
        notes, following = [], []
        for source in sources:
            row = series[source].get(at)
            if source != reference and not counts(source, at):
                continue
            if row is None:
                notes.append((source, "absent"))
            elif at in stuck[source]:
                notes.append((source, "stuck"))
            elif source != reference and source not in learned:
                notes.append((source, "learning"))
            elif source != reference and not learned[source].follows:
                notes.append((source, "watching"))
            else:
                following.append((source, row[0] - (learned[source].offset_c if source != reference else 0.0)))
        # Rule 1b: a source that shows one value while the others say the room has moved on.
        healthy, lags, formed = [source for source, _ in following], {}, None
        for source in healthy:
            since = runs[source].get(at)
            if since is None or since == at:
                continue
            moved = _room_moved(source, at, since, healthy, series, times, anchors, allowed)
            if moved is not None and moved > max(LAG_FLOOR_C, allowed(source)):
                lags[source] = round(moved, 2)
        kept = [(source, value) for source, value in following if source not in lags]
        if lags and kept:
            formed = form_readings(reference, kept, steps, own_step, agreement, notes + [(source, "lagging") for source in lags])
            formed = replace(formed, lags=tuple(sorted(lags.items()))) if formed.value is not None else None
        # Without a value from the others the source is not judged: it is formed as if the rule were not there.
        result[at] = formed or form_readings(reference, following, steps, own_step, agreement, list(notes))
    return result, last


def form_readings(reference, following, steps, own_step, agreement, notes):
    """The shared consensus of available, calibrated room thermometers."""
    if len(following) >= 3:
        middle = median(value for _, value in following)
        kept = [(source, value) for source, value in following if abs(value - middle) <= agreement(source)]
        notes.extend((source, "left_out") for source, _ in following if (source, _) not in kept)
        following = kept
    if not following:
        return Resolution(None, (), tuple(notes), "no_source")
    if len(following) == 2 and abs(following[0][1] - following[1][1]) > max(agreement(following[0][0]), agreement(following[1][0])):
        return Resolution(None, (), tuple(notes), "disagree")
    measuring = [(source, value) for source, value in following if source == reference
                 or (steps.get(source) is not None and steps[source] <= MEASURES_STEP_RATIO * own_step)]
    forming = measuring or following
    notes.extend((source, "ready") for source, _ in following if (source, _) not in forming)
    values = [value for _, value in forming]
    value = values[0] if len(values) == 1 else sum(values) / 2 if len(values) == 2 else median(values)
    return Resolution(round(value, 4), tuple(source for source, _ in forming), tuple(notes))
