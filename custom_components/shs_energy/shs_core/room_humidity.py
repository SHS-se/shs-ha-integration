"""Hourly room humidity for the website's room model.

A room can name one humidity sensor (docs/room-humidity.md). Its hourly
statistics are sent with the heating history upload so the website's room
model can tell a door between two rooms from their dew points, and a shower
from a bathroom's. The design is in the website repository,
docs/energy-optimisation/room-humidity.md.

Late or missing humidity is ordinary input. Nothing here raises for an hour
without a statistic: it is sent as unknown and the newest hours are read
again on the next upload. Heating history, planning and execution never wait
for humidity.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Any

HOUR = timedelta(hours=1)
# A room's first upload starts this far back. After that its newest hours are
# read from the last hour the website confirmed, so an hourly statistic that
# Home Assistant writes late is still picked up.
NEW_HOURS = 48
# Older history is sent this many days of a room per upload, back to the same
# reach as the heating history.
OLDER_DAYS = 30
HISTORY_DAYS = 400


def humidity_sensors(rooms: Any) -> dict[str, str]:
    """Each room's humidity sensor, for the rooms that name one."""
    if not isinstance(rooms, Mapping):
        return {}
    return {room: settings["humidity_entity_id"] for room, settings in sorted(rooms.items())
            if isinstance(room, str) and room and isinstance(settings, Mapping)
            and isinstance(settings.get("humidity_entity_id"), str) and settings["humidity_entity_id"]}


def _time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).astimezone(timezone.utc)
        except ValueError:
            return None
    if type(value) in (int, float) and isfinite(value):
        return datetime.fromtimestamp(value, timezone.utc)
    return None


def _percent(value: Any) -> float | None:
    return round(float(value), 2) if type(value) in (int, float) and isfinite(value) and 0 <= value <= 100 else None


def humidity_windows(cursor: Any, sensors: Mapping[str, str], end: datetime) -> dict[str, dict[str, tuple[datetime, datetime]]]:
    """The hours to read for each room: its newest unconfirmed hours and one piece of older history.

    A room is known by its sensor: a room whose sensor changed starts again,
    and no other room is read again because of it.
    """
    whole = end.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    newest_from, oldest = whole - NEW_HOURS * HOUR, whole - timedelta(days=HISTORY_DAYS)
    known = cursor.get("rooms") if isinstance(cursor, Mapping) and isinstance(cursor.get("rooms"), Mapping) else {}
    windows: dict[str, dict[str, tuple[datetime, datetime]]] = {}
    for room, entity in sensors.items():
        state = known.get(room)
        state = state if isinstance(state, Mapping) and state.get("entity") == entity else {}
        sent_until, older_before = _time(state.get("sent_until")), _time(state.get("older_before"))
        # From the last confirmed hour, so hours recorded while SHS was not running are still sent.
        # Bounded, so a sensor that stopped reporting costs one small empty read and no more.
        start = max(whole - timedelta(days=OLDER_DAYS), sent_until) if sent_until is not None else newest_from
        before = min(older_before, newest_from) if older_before is not None else newest_from
        room_windows = {}
        if start < whole:
            room_windows["newest"] = (start, whole)
        if before > oldest:
            room_windows["older"] = (max(oldest, before - timedelta(days=OLDER_DAYS)), before)
        if room_windows:
            windows[room] = room_windows
    return windows


def hourly_humidity(rows: Iterable[Any], start: datetime, end: datetime) -> dict[datetime, tuple[float, float | None]]:
    """Each whole hour's mean and highest relative humidity from recorder statistics rows."""
    values: dict[datetime, tuple[float, float | None]] = {}
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        at, mean = _time(row.get("start")), _percent(row.get("mean"))
        if at is None or mean is None or at.timestamp() % 3600 or not start <= at < end:
            continue
        finish = _time(row.get("end"))
        if finish is not None and finish != at + HOUR:
            continue
        highest = _percent(row.get("max"))
        values[at] = (mean, highest if highest is not None and highest >= mean else None)
    return values


def humidity_run(room: str, values: Mapping[datetime, tuple[float, float | None]], start: datetime, end: datetime) -> dict[str, Any] | None:
    """One room's consecutive hours from its first to its last known hour; None when no hour is known."""
    known = sorted(at for at in values if start <= at < end)
    if not known:
        return None
    first, count = known[0], int((known[-1] - known[0]) / HOUR) + 1
    hours = [values.get(first + offset * HOUR) for offset in range(count)]
    return {"room_key": room, "start": first.isoformat(),
            "mean_pct": [None if hour is None else hour[0] for hour in hours],
            "max_pct": [None if hour is None else hour[1] for hour in hours]}


async def capture_room_humidity(history, cursor: Any, sensors: Mapping[str, str], end: datetime):
    """Read the hours each room has to send. Returns the runs and the marks to keep once they are confirmed."""
    windows = humidity_windows(cursor, sensors, end)
    known = cursor.get("rooms") if isinstance(cursor, Mapping) and isinstance(cursor.get("rooms"), Mapping) else {}
    # A room that names no sensor any more is forgotten; one that is up to date keeps its marks.
    pending = {room: dict(known[room]) for room, entity in sensors.items()
               if isinstance(known.get(room), Mapping) and known[room].get("entity") == entity}
    spans: dict[tuple[datetime, datetime], set[str]] = {}
    for room, room_windows in windows.items():
        for span in room_windows.values():
            spans.setdefault(span, set()).add(sensors[room])
    read: dict[tuple[datetime, datetime], Mapping[str, Any]] = {}
    for span, entities in sorted(spans.items()):
        # Rooms set up together share their windows, so this is usually two reads for the home.
        read[span] = await history.statistics(span[0], span[1], entities, "hour", None, {"mean", "max"})
    runs = []
    for room, room_windows in windows.items():
        entity = sensors[room]
        marks = pending.setdefault(room, {"entity": entity})
        for kind, span in room_windows.items():
            values = hourly_humidity((read[span] or {}).get(entity) or (), *span)
            run = humidity_run(room, values, *span)
            if run is not None:
                runs.append(run)
            if kind == "older":
                # A stretch with no readings is still done: an old gap never fills.
                marks["older_before"] = span[0].isoformat()
            else:
                # Only as far as the last hour that has a statistic; later hours are read again.
                marks["sent_until"] = ((max(values) + HOUR) if values else span[0]).isoformat()
    return runs, {"rooms": pending}


def humidity_hours(runs: Iterable[Mapping[str, Any]] | None) -> int:
    """The hours with a reading in what is sent: what the website confirms."""
    return sum(1 for run in runs or () for value in run["mean_pct"] if value is not None)


def accepted_humidity_cursor(result: Any, runs, pending):
    """The marks to keep after an upload, or None when the website did not confirm every hour sent."""
    if not isinstance(pending, Mapping):
        return None
    sent = humidity_hours(runs)
    if sent == 0:
        # Nothing was sent, so there is nothing to confirm: the read itself is the progress.
        return dict(pending)
    accepted = result.get("room_humidity_accepted") if isinstance(result, Mapping) else None
    return dict(pending) if type(accepted) is int and accepted == sent else None
