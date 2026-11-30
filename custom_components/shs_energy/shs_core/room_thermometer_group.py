"""One room temperature from a room's group of thermometers.

A room keeps its own "Room temperature" sensor, here the reference, and may be
given further thermometers. They are not averaged. Every source is put on the
reference's scale by its steady offset, the sources that report most finely
form the value, and the others watch: they are how a failed source is noticed,
and one that follows the room stands in when no finer source is healthy.

Everything is read from Recorder statistics (mean, minimum and maximum per
interval), so a replay of retained history resolves the same way. What is
learned about a source is taken from the hours before the day an interval
falls on, never from the interval itself:

- its offset to the reference, the median difference of their hourly means;
- its spread, how far that difference usually strays from the offset. A source
  that strays far does not follow the room (a sensor on the ceiling above a
  heater, say). It never forms the value; it can still show that another
  source has stopped.

A source's step, the size of its reports while the room moves, is measured
from its raw reports by the caller and passed in.

Rules, in order, for one interval:

1. A source that has shown one value for three hours or more, while another
   has ranged by more than their tolerance since it last changed, is stuck,
   and stays so until it changes.
2. Of the healthy sources that follow the room: with three or more, one that
   departs from their median is left out. With two that disagree, one that
   has shown one value for three hours while the other moved is stuck;
   otherwise nothing says which is right and there is no reading.
3. The value is formed by those that measure (the reference, and a further
   source that reports at least as finely): one alone, the mean of two, the
   median of three or more. With none, the sources that stand in form it the
   same way.
4. With no healthy source that follows the room there is no reading.
"""
from __future__ import annotations

from dataclasses import dataclass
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
# How long a source must have shown one value before it can be called stuck.
# Healthy sources go this long without a change only in a room that is still.
STUCK_AFTER = timedelta(hours=3)
# Fewest changes between reports that give a step.
MINIMUM_STEP_REPORTS = 20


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
    # room), "learning", "stuck", "left_out" or "absent".
    notes: tuple[tuple[str, str], ...] = ()
    # Why there is no value, when there is none: "disagree" or "no_source".
    reason: str | None = None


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


def _percentile(values, share):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))]


def _flat(row) -> bool:
    return row[1] is not None and row[2] is not None and row[1] == row[2]


def _stuck(sources, series, order, tolerance):
    """Per source, the interval starts at which it is stuck, and since when it has shown one value.

    A source's run is the stretch over which it has shown one unchanging value.
    Once the run is ``STUCK_AFTER`` long, the source is stuck from the interval
    in which another source, over that same stretch, has ranged by more than
    the two sources' tolerance.
    """
    stuck = {source: set() for source in sources}
    held_since = {source: {} for source in sources}
    run = {source: None for source in sources}   # (value, index of the run's first interval)
    spans = {source: {} for source in sources}   # per run start: [low, high] ranged by this source since
    for index, at in enumerate(order):
        rows = {source: series[source].get(at) for source in sources}
        for source, row in rows.items():
            if row is None:
                continue  # A missing interval neither ends a run nor adds to it.
            value = row[1] if _flat(row) else None
            if value is None or run[source] is None or run[source][0] != value:
                run[source] = (value, index) if value is not None else None
        # Every source's range since each open run began.
        starts = {held[1] for held in run.values() if held is not None}
        for source, row in rows.items():
            if row is None:
                continue
            low = row[1] if row[1] is not None else row[0]
            high = row[2] if row[2] is not None else row[0]
            kept = spans[source]
            for begun in starts:
                span = kept.get(begun)
                kept[begun] = [low, high] if span is None else [min(span[0], low), max(span[1], high)]
            for begun in [begun for begun in kept if begun not in starts]:
                del kept[begun]
        for source, held in run.items():
            if held is None or rows[source] is None:
                continue
            held_since[source][at] = order[held[1]]
            if at - order[held[1]] < STUCK_AFTER:
                continue
            for other in sources:
                span = spans[other].get(held[1])
                if other != source and span is not None and span[1] - span[0] > tolerance(source, other):
                    stuck[source].add(at)
                    break
    return stuck, held_since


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


def _tolerances(reference, learned, steps):
    def spread(source):
        if source == reference:
            return 0.0
        known = learned.get(source)
        return known.spread_c if known else UNKNOWN_SPREAD_C

    def stuck(source, other):
        step = (steps or {}).get(source) or DEFAULT_STEP_C
        return max(TOLERANCE_FLOOR_C, step + 2 * max(spread(source), spread(other)))

    def agreement(source):
        return max(TOLERANCE_FLOOR_C, 3 * spread(source))

    return stuck, agreement


def resolve(reference, members, hourly, window, *, steps=None, reference_since=None):
    """A room's temperature for every interval of ``window``.

    ``hourly`` holds each source's hourly rows from before the window, and
    ``window`` its rows for the intervals to resolve, both as
    ``{entity: {start: (mean, low, high)}}``; low and high may be ``None``.
    ``members`` are the further sources. ``reference_since`` is when the
    reference began to serve this room, when it has not always: nothing before
    it says anything about this room. Returns ``({start: Resolution},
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
    first_stuck, _ = _tolerances(reference, {}, steps)
    provisional, _ = _stuck(sources, series, order, first_stuck)
    result, last = {}, {}
    days = {}
    for at in starts:
        day = at.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        if day not in days:
            learned = learn(reference, members, {source: {when: row for when, row in rows.items() if when < starts[0]}
                                                 for source, rows in series.items()}, provisional, day)
            stuck_tolerance, agreement = _tolerances(reference, learned, steps)
            days[day] = (learned, *_stuck(sources, series, order, stuck_tolerance), agreement)
        learned, stuck, held_since, agreement = days[day]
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
        if len(following) >= 3:
            middle = median(value for _, value in following)
            kept = [(source, value) for source, value in following if abs(value - middle) <= agreement(source)]
            notes.extend((source, "left_out") for source, _ in following if (source, _) not in kept)
            following = kept
        if not following:
            result[at] = Resolution(None, (), tuple(notes), "no_source")
            continue
        if len(following) == 2 and abs(following[0][1] - following[1][1]) > max(agreement(following[0][0]), agreement(following[1][0])):
            # One that has shown one value for hours while the other moved has stopped.
            still = [source for source, _ in following
                     if (since := held_since[source].get(at)) is not None and at - since >= STUCK_AFTER]
            if len(still) != 1:
                result[at] = Resolution(None, (), tuple(notes), "disagree")
                continue
            notes.append((still[0], "stuck"))
            following = [(source, value) for source, value in following if source != still[0]]
        measuring = [(source, value) for source, value in following if source == reference
                     or (steps.get(source) is not None and steps[source] <= MEASURES_STEP_RATIO * own_step)]
        forming = measuring or following
        notes.extend((source, "ready") for source, _ in following if (source, _) not in forming)
        values = [value for _, value in forming]
        value = values[0] if len(values) == 1 else sum(values) / 2 if len(values) == 2 else median(values)
        result[at] = Resolution(round(value, 4), tuple(source for source, _ in forming), tuple(notes))
    return result, last
