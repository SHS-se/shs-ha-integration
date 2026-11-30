"""The app's record of each room's thermometers over time.

The settings say which sensor reads a room now. This keeps, per room, which
sensor read it from when (shs_core.room_thermometers), written at the one place
every settings save passes, so the room's past stays with the thermometer that
measured it. It is kept beside the settings and is not part of them: nothing
here is projected to Home Assistant or read by execution.

It also keeps each room's further thermometers: sensors beside the room's own
that are checked against it and stand in for it (shs_core.room_thermometer_group).
"""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import logging
import os

from shs_core import room_thermometers as lists

_LOGGER = logging.getLogger(__name__)


def room_probes(options):
    """Each room's thermometer as the settings name it."""
    return {room: bindings.get('temperature_entity_id') for room, bindings in (options.get('rooms') or {}).items()
            if isinstance(bindings, dict) and isinstance(bindings.get('temperature_entity_id'), str)
            and bindings['temperature_entity_id']}


def _shown(source):
    """One source's part in the room's temperature, in the words its settings use."""
    if not isinstance(source, dict):
        return {'state': None}
    return {key: source.get(key) for key in ('state', 'step_c', 'offset_c', 'spread_c', 'hours')}


class RoomThermometers:
    def __init__(self, store, *, registry_ids=dict, now=lambda: datetime.now(timezone.utc)):
        self.store, self.registry_ids, self.now = store, registry_ids, now
        self.rooms = {}
        # Each room's further thermometers and the times they count for.
        self.more = {}
        # Rooms whose thermometer Home Assistant has since assigned to another
        # room: {room: {"entity_id", "area", "at"}}. The time is the default for
        # the change of setting that follows.
        self.moved = {}
        # Which backends read the lists, by environment. One that does not is
        # given none and goes on reading every room as it did before lists.
        self.supported = {}

    def current(self):
        return deepcopy(self.rooms)

    def current_for(self, environment):
        return deepcopy(self.rooms) if self.supported.get(environment) is True else {}

    def note_support(self, environment, supported, spawn):
        """Remember whether a backend reads the lists; the record is saved in the background."""
        if self.supported.get(environment) is bool(supported):
            return
        self.supported = {**self.supported, environment: bool(supported)}
        spawn(self._save(), 'shs_room_thermometer_support')

    def _record(self, rooms, moved, more):
        # Written only when a room has further thermometers, so the record of a home without any is as it was.
        return {'schema': 1, 'rooms': rooms, 'moved': moved, 'supported': self.supported, **({'more': more} if more else {})}

    async def _save(self):
        await self.store.async_save(self._record(self.rooms, self.moved, self.more))

    async def _keep(self, rooms, moved=None, more=None):
        moved = self.moved if moved is None else moved
        more = self.more if more is None else more
        if rooms != self.rooms or moved != self.moved or more != self.more:
            await self.store.async_save(self._record(rooms, moved, more))
            self.rooms, self.moved, self.more = rooms, moved, more

    def further(self):
        """Each room's further thermometers, for the history capture."""
        return deepcopy(self.more)

    def _registry(self):
        try:
            return dict(self.registry_ids() or {})
        except Exception:  # An older gateway does not say; entries then go by entity name.
            return {}

    async def load(self, options):
        """Read the record; rooms that have a thermometer and no list start with it, from the beginning."""
        try:
            saved = await self.store.async_load()
        except Exception as error:
            # The app must start. The unreadable record is set aside as evidence
            # and rooms begin again from their present thermometers.
            _LOGGER.error('Room thermometer record could not be read and is started again: %s', error)
            saved = None
            try:
                path = self.store.path
                await asyncio.to_thread(os.replace, path, path.with_name(path.name + '.unreadable'))
            except OSError as failure:
                _LOGGER.error('The unreadable room thermometer record could not be set aside: %s', failure)
        support = (saved or {}).get('supported') if isinstance(saved, dict) else None
        self.supported = {key: value for key, value in support.items() if isinstance(key, str) and value is True} if isinstance(support, dict) else {}
        self.rooms = lists.normalised((saved or {}).get('rooms') if isinstance(saved, dict) else {})
        self.more = lists.further_normalised((saved or {}).get('more') if isinstance(saved, dict) else {})
        noted = (saved or {}).get('moved') if isinstance(saved, dict) else None
        self.moved = {room: dict(note) for room, note in (noted or {}).items() if isinstance(note, dict)
                      and all(isinstance(note.get(key), str) for key in ('entity_id', 'area', 'at'))} if isinstance(noted, dict) else {}
        registry = self._registry()
        rooms = lists.identified(lists.seeded(self.rooms, room_probes(options), registry), registry)
        try:
            await self._keep(rooms)
        except Exception as error:
            _LOGGER.error('Room thermometer record could not be written: %s', error)
            self.rooms = rooms

    async def settings_saved(self, options, intent=None):
        """Called with every committed settings document, before it takes effect."""
        probes, since = room_probes(options), {}
        # Home Assistant moving a sensor from one room to another is the best
        # time the app has for the move: the end of its stretch in the room it
        # left and the start of its stretch in the room it now reads.
        for room, note in self.moved.items():
            since[room] = note['at']
            for other, entity in probes.items():
                if other == note['area'] and entity == note['entity_id']:
                    since[other] = note['at']
        if isinstance(intent, dict) and isinstance(intent.get('room_key'), str) and intent.get('since'):
            since[intent['room_key']] = intent['since']
        registry = self._registry()
        rooms = lists.identified(lists.recorded(self.rooms, probes, now=self.now(), since=since, registry_ids=registry), registry)
        # A note is spent once the room it was made for no longer names that sensor.
        moved = {room: note for room, note in self.moved.items() if probes.get(room) == note['entity_id']}
        # A further thermometer that has been made the room's own is no longer a further one.
        more, now = self.more, self.now()
        for room, entity in probes.items():
            for index, entry in enumerate(lists.further_present(more, room)):
                if entry['entity_id'] == entity:
                    more = lists.further_removed(more, room, index, now=now)
                    break
        await self._keep(rooms, moved, more)

    async def note_areas(self, probes, entity_areas):
        """Remember when Home Assistant first had a room's thermometer in another room. Returns the notes."""
        moved = {}
        for room, entity in probes.items():
            area = (entity_areas or {}).get(entity)
            if area and area != room:
                earlier = self.moved.get(room)
                moved[room] = earlier if earlier and earlier['entity_id'] == entity and earlier['area'] == area else {
                    'entity_id': entity, 'area': area, 'at': self.now().isoformat()}
        await self._keep(self.rooms, moved)
        return deepcopy(self.moved)

    def described(self, entity_names, area_names, status=None):
        """What the room's settings show: each room's thermometers, newest last, and where a moved one is now.

        ``status`` is what the latest capture found for the rooms that have
        further thermometers (Household.room_thermometer_group_status).
        """
        result = {}
        for room in self.more:
            present = lists.further_present(self.more, room)
            if present and room not in self.rooms:
                result[room] = {'entries': [], 'moved_to': None, 'moved_at': None}
        for room, entries in self.rooms.items():
            listed = [{'name': 'No thermometer' if entry.get('id') is None
                       else entity_names.get(entry.get('entity_id')) or entry.get('entity_id'),
                       'from': entry.get('from'), 'present': index == len(entries) - 1}
                      for index, entry in enumerate(entries)]
            note = self.moved.get(room)
            result[room] = {'entries': listed,
                'moved_to': area_names.get(note['area'], note['area']) if note else None, 'moved_at': note['at'] if note else None}
        for room, shown in result.items():
            found = (status or {}).get(room) or {}
            sources = found.get('sources') or {}
            more = [{'entity_id': entry['entity_id'], 'name': entity_names.get(entry['entity_id']) or entry['entity_id'],
                     'from': entry['from'], **_shown(sources.get(entry['entity_id']))}
                    for entry in lists.further_present(self.more, room)]
            # A room without further thermometers is described exactly as before.
            if more:
                shown['more'] = more
                present = next((entry.get('entity_id') for entry in reversed(self.rooms.get(room, [])) if entry.get('id') is not None), None)
                shown['own'] = _shown(sources.get(present)) if present else {}
                shown['reading'] = {'at': found.get('at'), 'value': found.get('value'), 'reason': found.get('reason')} if found else None
        return result

    async def follow_renames(self, rewrite):
        """Follow entities Home Assistant renamed.

        ``rewrite`` is awaited with ``{old name: new name}`` to rewrite the
        settings that hold the old names; the lists follow whether or not it
        succeeds, since they are keyed by the permanent ID.
        """
        registry = self._registry()
        if not registry:
            return {}
        by_identity = {identity: entity for entity, identity in registry.items()}
        _, names = lists.renamed(lists.identified(self.rooms, registry), by_identity)
        if names:
            try:
                await rewrite(names)
            finally:
                rooms, _ = lists.renamed(lists.identified(self.rooms, registry), by_identity)
                await self._keep(rooms)
        # A further thermometer is read by name, so its name is followed too.
        await self._keep(self.rooms, more=lists.further_renamed(self.more, by_identity, registry))
        return names

    async def add_further(self, room, entity, since=None):
        await self._keep(self.rooms, more=lists.further_added(self.more, room, entity, now=self.now(), since=since,
                                                              registry_ids=self._registry()))

    async def remove_further(self, room, index):
        await self._keep(self.rooms, more=lists.further_removed(self.more, room, index, now=self.now()))

    async def redate_further(self, room, index, since):
        await self._keep(self.rooms, more=lists.further_redated(self.more, room, index, since, now=self.now()))

    async def redate(self, room, index, since):
        await self._keep(lists.redated(self.rooms, room, index, since))

    async def remove(self, room, index):
        await self._keep(lists.removed(self.rooms, room, index))
