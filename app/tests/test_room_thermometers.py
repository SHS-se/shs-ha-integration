"""Synthetic rooms and sensors: the app's record of each room's thermometers over time."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import tempfile
import unittest

from shs_app.configuration import Configuration
from shs_app.records import RecordStore
from shs_app.room_thermometers import RoomThermometers, room_probes
from shs_core.execution_configuration import ExecutionConfiguration

NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
A, B = 'sensor.synthetic_air', 'sensor.synthetic_replacement'


def options(**rooms):
    return {'rooms': {room: {'temperature_entity_id': entity} for room, entity in rooms.items() if entity}}


ALARM = 'sensor.synthetic_alarm_air'


class FurtherThermometerRecordTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.clock, self.registry = [NOW], {A: 'registry-a', B: 'registry-b', ALARM: 'registry-alarm'}
        self.record = self.opened()
        await self.record.load(options(hall=A))

    def opened(self):
        return RoomThermometers(RecordStore(self.root/'room_thermometers.json'), registry_ids=lambda: self.registry, now=lambda: self.clock[0])

    async def test_a_further_thermometer_is_kept_beside_the_settings_and_survives_a_restart(self):
        before = (self.root/'room_thermometers.json').read_text()
        self.assertNotIn('more', before, 'a home without further thermometers keeps the record it had')
        await self.record.add_further('hall', ALARM)
        self.assertEqual(self.record.further(), {'hall': [{'entity_id': ALARM, 'registry_id': 'registry-alarm', 'from': NOW.isoformat(), 'until': None}]})
        again = self.opened()
        await again.load(options(hall=A))
        self.assertEqual(again.further(), self.record.further())
        self.assertEqual(again.current(), self.record.current())
        with self.assertRaises(ValueError):
            await again.add_further('hall', ALARM)
        # Given the time it has really been in the room.
        earlier = (NOW - timedelta(days=9)).isoformat()
        await again.redate_further('hall', 0, earlier)
        self.assertEqual(again.further()['hall'][0]['from'], earlier)
        # Taken out, it keeps the time it counted for.
        self.clock[0] = NOW + timedelta(days=1)
        await again.remove_further('hall', 0)
        self.assertEqual(again.further()['hall'][0]['until'], (NOW + timedelta(days=1)).isoformat())
        self.assertNotIn('more', again.described({}, {})['hall'])

    async def test_the_rooms_settings_show_what_each_source_is_doing(self):
        await self.record.add_further('hall', ALARM)
        plain = self.record.described({A: 'Hall air', ALARM: 'Hall alarm'}, {})['hall']
        self.assertEqual(plain['more'], [{'entity_id': ALARM, 'name': 'Hall alarm', 'from': NOW.isoformat(), 'state': None}])
        self.assertIsNone(plain['reading'])
        status = {'hall': {'at': NOW.isoformat(), 'value': 19.4, 'reason': None, 'sources': {
            A: {'state': 'stuck', 'step_c': 0.5},
            ALARM: {'state': 'standing_in', 'step_c': 1.0, 'offset_c': -0.4, 'spread_c': 0.3, 'hours': 168}}}}
        shown = self.record.described({A: 'Hall air', ALARM: 'Hall alarm'}, {}, status)['hall']
        self.assertEqual(shown['more'][0], {'entity_id': ALARM, 'name': 'Hall alarm', 'from': NOW.isoformat(),
            'state': 'standing_in', 'step_c': 1.0, 'offset_c': -0.4, 'spread_c': 0.3, 'hours': 168})
        self.assertEqual(shown['own']['state'], 'stuck')
        self.assertEqual(shown['reading'], {'at': NOW.isoformat(), 'value': 19.4, 'reason': None})

    async def test_a_further_thermometer_made_the_rooms_own_is_no_longer_a_further_one_and_a_rename_is_followed(self):
        await self.record.add_further('hall', ALARM)
        self.registry = {A: 'registry-a', 'sensor.synthetic_hall_alarm': 'registry-alarm'}

        async def rewrite(names):
            raise AssertionError('no setting names a further thermometer')
        await self.record.follow_renames(rewrite)
        self.assertEqual(self.record.further()['hall'][0]['entity_id'], 'sensor.synthetic_hall_alarm')
        self.clock[0] = NOW + timedelta(hours=2)
        await self.record.settings_saved(options(hall='sensor.synthetic_hall_alarm'))
        self.assertEqual(self.record.further()['hall'][0]['until'], (NOW + timedelta(hours=2)).isoformat())
        self.assertEqual(self.record.current()['hall'][-1]['entity_id'], 'sensor.synthetic_hall_alarm')


class RoomThermometerRecordTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.clock, self.registry = [NOW], {A: 'registry-a', B: 'registry-b'}
        self.record = self.opened()

    def opened(self):
        return RoomThermometers(RecordStore(self.root/'room_thermometers.json'), registry_ids=lambda: self.registry, now=lambda: self.clock[0])

    async def test_rooms_start_with_their_present_thermometer_and_a_changed_setting_is_recorded_once(self):
        await self.record.load(options(hall=A))
        self.assertEqual(self.record.current(), {'hall': [{'id': A, 'entity_id': A, 'registry_id': 'registry-a', 'from': None}]})
        await self.record.settings_saved(options(hall=A))
        self.clock[0] = NOW + timedelta(hours=1)
        await self.record.settings_saved(options(hall=B))
        await self.record.settings_saved(options(hall=B))
        self.assertEqual(self.record.current()['hall'][1:], [{'id': 'registry-b', 'entity_id': B, 'registry_id': 'registry-b', 'from': (NOW + timedelta(hours=1)).isoformat()}])
        # A restart reads the same record and seeds nothing over it.
        again = self.opened()
        await again.load(options(hall=B))
        self.assertEqual(again.current(), self.record.current())
        # The time of the move, given with the save of that room.
        moved = (NOW - timedelta(days=2)).isoformat()
        await again.settings_saved(options(hall=B, study=A), {'room_key': 'study', 'since': moved})
        self.assertEqual(again.current()['study'][0]['from'], moved)

    async def test_a_renamed_sensor_is_followed_and_its_setting_rewritten(self):
        await self.record.load(options(hall=A))
        self.registry = {'sensor.synthetic_hall': 'registry-a'}
        seen = []
        async def rewrite(names):
            seen.append(names)
            await self.record.settings_saved(options(hall=names[A]))
        self.assertEqual(await self.record.follow_renames(rewrite), {A: 'sensor.synthetic_hall'})
        self.assertEqual(seen, [{A: 'sensor.synthetic_hall'}])
        self.assertEqual(self.record.current()['hall'], [{'id': A, 'entity_id': 'sensor.synthetic_hall', 'registry_id': 'registry-a', 'from': None}])
        self.assertEqual(await self.record.follow_renames(rewrite), {})
        # The lists follow even when the settings could not be rewritten.
        self.registry = {'sensor.synthetic_hall_2': 'registry-a'}
        async def refused(names):
            raise RuntimeError('synthetic conflict')
        with self.assertRaises(RuntimeError):
            await self.record.follow_renames(refused)
        self.assertEqual(self.record.current()['hall'][0]['entity_id'], 'sensor.synthetic_hall_2')

    async def test_a_sensor_home_assistant_moved_to_another_room_is_noted_and_dates_the_change_that_follows(self):
        await self.record.load(options(hall=A, study=B))
        self.assertEqual(await self.record.note_areas(room_probes(options(hall=A, study=B)), {A: 'hall', B: 'study'}), {})
        moved_at = NOW + timedelta(hours=3)
        self.clock[0] = moved_at
        areas = {A: 'study', B: 'study'}
        notes = await self.record.note_areas(room_probes(options(hall=A, study=B)), areas)
        self.assertEqual(notes, {'hall': {'entity_id': A, 'area': 'study', 'at': moved_at.isoformat()}})
        self.clock[0] = moved_at + timedelta(days=1)
        self.assertEqual(await self.record.note_areas(room_probes(options(hall=A, study=B)), areas), notes, 'the first sighting is kept')
        self.assertEqual(self.record.described({A: 'Synthetic air'}, {'study': 'Study'})['hall'],
            {'entries': [{'name': 'Synthetic air', 'from': None, 'present': True}], 'moved_to': 'Study', 'moved_at': moved_at.isoformat()})
        # A day later the settings catch up: the sensor left the hall and reads the study, both from the noted time.
        await self.record.settings_saved(options(study=A))
        rooms = self.record.current()
        self.assertEqual(rooms['hall'][-1], {'id': None, 'from': moved_at.isoformat()})
        self.assertEqual((rooms['study'][-1]['entity_id'], rooms['study'][-1]['from']), (A, moved_at.isoformat()))
        self.assertEqual(self.record.moved, {})

    async def test_a_backend_is_given_the_lists_only_once_it_has_shown_that_it_reads_them(self):
        import asyncio
        await self.record.load(options(hall=A))
        tasks = []
        spawn = lambda work, name: tasks.append(asyncio.ensure_future(work))
        self.assertEqual(self.record.current_for('test'), {})
        self.record.note_support('test', True, spawn)
        self.record.note_support('test', True, spawn)
        self.record.note_support('live', False, spawn)
        await asyncio.gather(*tasks)
        self.assertEqual(len(tasks), 2)
        self.assertEqual(self.record.current_for('test'), self.record.current())
        self.assertEqual(self.record.current_for('live'), {})
        # A restart knows at once, before any upload.
        again = self.opened()
        await again.load(options(hall=A))
        self.assertEqual((again.current_for('test'), again.current_for('live')), (again.current(), {}))

    async def test_an_unreadable_record_does_not_stop_the_app_and_rooms_begin_again(self):
        (self.root/'room_thermometers.json').write_text('{"version": 7}')
        await self.record.load(options(hall=A))
        self.assertEqual(self.record.current()['hall'][0]['entity_id'], A)

    async def test_an_entry_is_redated_and_removed_through_the_record(self):
        await self.record.load(options(hall=A))
        self.clock[0] = NOW + timedelta(days=1)
        await self.record.settings_saved(options(hall=B))
        await self.record.redate('hall', 1, (NOW - timedelta(days=5)).isoformat())
        self.assertEqual(self.record.current()['hall'][1]['from'], (NOW - timedelta(days=5)).isoformat())
        with self.assertRaises(ValueError):
            await self.record.remove('hall', 1)
        await self.record.remove('hall', 0)
        self.assertEqual([(entry['entity_id'], entry['from']) for entry in self.record.current()['hall']], [(B, None)])

    async def test_every_committed_settings_document_reaches_the_record_before_it_is_applied_and_cannot_stop_the_save(self):
        order = []
        async def capture(): pass
        gateway = ExecutionConfiguration(RecordStore(self.root/'gateway.json'), lambda: None, capture)
        await gateway.load(options(hall=A))
        async def install(request):
            order.append('applied')
            return await gateway.install(request)
        async def committed(document, intent):
            order.append(('committed', room_probes(document), intent))
            if room_probes(document).get('hall') == 'sensor.synthetic_failure':
                raise RuntimeError('synthetic failure')
        async def credentials(): return {}
        app = Configuration(self.root, {'installation': 'synthetic'}, install, project=lambda value: value, on_commit=committed)
        await app.load(gateway.value, credentials)
        order.clear()
        await app.commit(app.revision, options(hall=B), 'synthetic-request')
        self.assertEqual(order, [('committed', {'hall': B}, None), 'applied'])
        await app.commit(app.revision, options(hall='sensor.synthetic_failure'), 'synthetic-request-2')
        self.assertEqual(room_probes(app.options()), {'hall': 'sensor.synthetic_failure'})


if __name__ == '__main__':
    unittest.main()
