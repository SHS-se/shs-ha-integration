"""Send only the hours a history repair changes (docs/history-repair.md).

A change to a thermometer's device in Home Assistant (a humidity sensor added
beside it, a device re-paired) or to the rooms' thermometers changes how every
retained hour is judged, so the app reads that history again: a repair. Most
hours come out exactly as the website already holds them. On 6 December 2026 a
humidity sensor set one off: 353 rows changed and about 14,000 were sent again,
for three hours, to each backend.

The ledger keeps a short fingerprint of what each backend confirmed for every
hour a repair has checked. A repair reads each hour again and uploads only the
hours whose fingerprint differs. An hour the ledger does not know is sent.

- Hours newer than ``RECENT_DAYS`` are always sent whole. Late Recorder data
  still changes them, and the routine exchange sends them anyway.
- A stretch whose every hour the ledger knows is checked ``CHECK_HOURS`` at a
  time, since an unchanged hour costs a Recorder read and nothing else.
- Once, when a backend has no ledger yet and no repair outstanding, its retained
  history is read through to fill the ledger without uploading anything: the
  baseline. It assumes the backend holds what was last sent, which is true when
  every earlier repair completed, and it is never repeated.
- What is still outstanding, checked, unchanged and sent is kept with the
  repair and shown on the app's "History repair outstanding" sensor.

Nothing here can fail an upload: a ledger that cannot be read or written only
means more is sent.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import logging
from typing import Any

_LOGGER = logging.getLogger(__name__)

HOUR = timedelta(hours=1)
RECENT_DAYS = 3
REACH_DAYS = 401
CHECK_HOURS = 12
FINGERPRINT_CHARS = 12
BASELINE = "baseline_windows"
REPAIR = "repair_windows"


def _time(value) -> datetime | None:
    if isinstance(value, datetime):
        at = value
    elif isinstance(value, str):
        try:
            at = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    return at.astimezone(timezone.utc) if at.tzinfo else None


def _hour(at: datetime) -> datetime:
    return at.replace(minute=0, second=0, microsecond=0)


def windows(evidence: dict, key: str) -> list[list[str]]:
    """Merged, ordered outstanding windows of one kind."""
    merged = []
    for start, end in sorted(pair for pair in evidence.get(key, []) if isinstance(pair, (list, tuple)) and len(pair) == 2):
        if start >= end:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    evidence[key] = merged
    return merged


def settle(evidence: dict, key: str, start: str, end: str) -> None:
    remaining = []
    for first, last in windows(evidence, key):
        if end <= first or start >= last:
            remaining.append([first, last])
        else:
            if first < start:
                remaining.append([first, start])
            if end < last:
                remaining.append([end, last])
    evidence[key] = remaining


def outstanding_hours(evidence: dict, key: str) -> float:
    total = 0.0
    for first, last in windows(dict(evidence), key):
        start, end = _time(first), _time(last)
        if start is not None and end is not None and start < end:
            total += (end - start).total_seconds() / 3600
    return total


def checked_hours(window, others, end: datetime) -> list[datetime]:
    """Whole hours of a repair's window old enough to compare and read by nothing else in the upload."""
    start, finish = _time(window[0]), _time(window[1])
    if start is None or finish is None:
        return []
    cutoff = _hour(end) - timedelta(days=RECENT_DAYS)
    spans = [(a, b) for a, b in ((_time(x), _time(y)) for x, y in others) if a is not None and b is not None]
    hours = []
    at = _hour(start) if start == _hour(start) else _hour(start) + HOUR
    while at + HOUR <= finish and at + HOUR <= cutoff:
        if not any(a < at + HOUR and at < b for a, b in spans):
            hours.append(at)
        at += HOUR
    return hours


def rooms_settled(cursor, end: datetime) -> bool:
    """Every room has sent its retained history and is up to date, so the backend holds what was last sent."""
    rooms = cursor.get("rooms") if isinstance(cursor, dict) else None
    if not isinstance(rooms, dict) or not rooms:
        return False
    earliest = _hour(end) - timedelta(days=400) + timedelta(days=1)
    for room in rooms.values():
        before = _time(room.get("before")) if isinstance(room, dict) else None
        accepted = _time(room.get("accepted_until")) if isinstance(room, dict) else None
        if before is None or before > earliest or accepted is None or accepted < end - timedelta(hours=3):
            return False
    return True


def row_hour(row) -> datetime | None:
    at = _time(row.get("start")) if isinstance(row, dict) else None
    return _hour(at) if at is not None else None


def hour_fingerprints(rows, probes, hours) -> dict[str, str]:
    """A short fingerprint of everything uploaded for each of these hours, empty hours included."""
    found = {at: [] for at in hours}
    for kind, items in (("room", rows or []), ("probe", probes or [])):
        for row in items:
            at = row_hour(row)
            if at in found:
                found[at].append(json.dumps([kind, row], sort_keys=True, separators=(",", ":"), default=str))
    return {at.isoformat(): sha256(json.dumps(sorted(items)).encode()).hexdigest()[:FINGERPRINT_CHARS]
            for at, items in found.items()}


def without_hours(rows, hours: set[str]):
    return [row for row in rows or [] if (at := row_hour(row)) is None or at.isoformat() not in hours]


def queue(evidence: dict, key: str, start: str, end: str, now: datetime) -> None:
    """Add a window; a repair that starts from nothing outstanding starts its count afresh."""
    if start >= end:
        return
    if key == REPAIR and not windows(evidence, REPAIR):
        evidence["repair_progress"] = {"since": now.isoformat(), "checked_hours": 0, "unchanged_hours": 0, "sent_hours": 0}
    evidence[key] = [*windows(evidence, key), [start, end]]
    windows(evidence, key)


def next_window(evidence: dict, key: str, end: datetime, hours: int):
    """Oldest outstanding work first, within what the website keeps."""
    floor = (_hour(end) - timedelta(days=400)).isoformat()
    evidence[key] = [[max(first, floor), last] for first, last in windows(evidence, key) if last > floor]
    for first, last in evidence[key]:
        start = datetime.fromisoformat(first)
        finish = min(end, datetime.fromisoformat(last), start + timedelta(hours=hours))
        if start < finish:
            return start, finish
    return None


def acknowledged(result: dict, probes, pending: dict) -> bool:
    """Whether the upload settled the window it checked, as ``accepted_heating_cursor`` judges it."""
    captured = (pending or {}).get("probe_capture") or {}
    window = captured.get("repair_window") or captured.get("baseline_window")
    if not window or probes is None or not isinstance(result, dict):
        return False
    if type(result.get("heating_probe_observations_accepted")) is not int or result["heating_probe_observations_accepted"] != len(probes):
        return False
    return window not in (captured.get("read_failed_windows") or [])


def progress(evidence: dict, check: dict, now: datetime) -> dict:
    """The evidence with this check counted."""
    evidence = dict(evidence)
    count = dict(evidence.get("repair_progress") or {"since": now.isoformat()})
    for field in ("checked_hours", "unchanged_hours", "sent_hours", "baseline_hours"):
        count.setdefault(field, 0)
    if check.get("baseline"):
        count["baseline_hours"] += check["checked"]
    else:
        count["checked_hours"] += check["checked"]
        count["unchanged_hours"] += check["unchanged"]
        count["sent_hours"] += check["sent"]
    count["last_at"] = now.isoformat()
    evidence["repair_progress"] = count
    return evidence


def status(evidence: dict | None, ledger_hours: int | None = None) -> dict[str, Any]:
    """What is still outstanding to be checked and sent, and what has been, for the sensor and the log."""
    evidence = dict(evidence or {})
    repair = windows(dict(evidence), REPAIR)
    baseline = windows(dict(evidence), BASELINE)
    count = evidence.get("repair_progress") or {}
    hours = outstanding_hours(evidence, REPAIR)
    return {
        "outstanding_days": round(hours / 24, 2),
        "outstanding_from": repair[0][0] if repair else None,
        "outstanding_until": repair[-1][1] if repair else None,
        "baseline_outstanding_days": round(outstanding_hours(evidence, BASELINE) / 24, 2),
        "baseline_from": baseline[0][0] if baseline else None,
        "repair_since": count.get("since"),
        "checked_days": round(count.get("checked_hours", 0) / 24, 2),
        "unchanged_days": round(count.get("unchanged_hours", 0) / 24, 2),
        "sent_days": round(count.get("sent_hours", 0) / 24, 2),
        "baseline_checked_days": round(count.get("baseline_hours", 0) / 24, 2),
        "last_progress": count.get("last_at"),
        "ledger_days": None if ledger_hours is None else round(ledger_hours / 24, 1),
    }


class HistoryLedger:
    """Per backend: the fingerprint of what the website confirmed for each checked hour."""

    def __init__(self, store=None):
        self.store = store
        self.lock = asyncio.Lock()
        self.hours: dict[int, str] | None = None

    async def load(self) -> None:
        if self.hours is not None:
            return
        saved = None
        if self.store is not None:
            try:
                saved = await self.store.async_load()
            except Exception as error:  # noqa: BLE001 - a lost ledger only means more is sent
                _LOGGER.warning("The history repair ledger could not be read: %s", error)
        hours = {}
        if isinstance(saved, dict) and saved.get("version") == 1 and isinstance(saved.get("hours"), dict):
            for key, value in saved["hours"].items():
                if isinstance(key, str) and key.isdigit() and isinstance(value, str):
                    hours[int(key)] = value
        self.hours = hours

    @staticmethod
    def _key(at) -> int | None:
        at = _time(at)
        return None if at is None else int(at.timestamp()) // 3600

    def __len__(self) -> int:
        return len(self.hours or {})

    def known(self, at) -> str | None:
        key = self._key(at)
        return None if key is None else (self.hours or {}).get(key)

    def covers(self, start: datetime, finish: datetime) -> bool:
        at = _hour(start)
        if at != start:
            return False
        while at < finish:
            if self.known(at) is None:
                return False
            at += HOUR
        return True

    async def commit(self, fingerprints: dict[str, str], now: datetime) -> None:
        if not fingerprints:
            return
        async with self.lock:
            await self.load()
            for at, value in fingerprints.items():
                key = self._key(at)
                if key is not None:
                    self.hours[key] = value
            floor = int((now - timedelta(days=REACH_DAYS)).timestamp()) // 3600
            self.hours = {key: value for key, value in self.hours.items() if key >= floor}
            if self.store is None:
                return
            try:
                await self.store.async_save({"version": 1, "hours": {str(key): value for key, value in sorted(self.hours.items())}})
            except Exception as error:  # noqa: BLE001
                _LOGGER.warning("The history repair ledger could not be saved: %s", error)
