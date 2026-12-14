"""Reading a device's meter under the device's permanent key. Synthetic entities.

User requirement, 15 December 2026 (docs/entity-renames.md): a device keeps
its key when its meter is renamed, and its electricity is still read.
"""
from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from pathlib import Path

from shs_app.device_identities import DeviceIdentities
from shs_app.records import RecordStore
from shs_app.sources import ObservationMirror, RemoteHistory

KEY, ENTITY = 'sensor.synthetic_heater_energy', 'sensor.synthetic_office_heater_energy'


class Profiler:
    def measure(self, _name):
        from contextlib import nullcontext
        return nullcontext()


class Gateway:
    profiler = Profiler()

    def __init__(self, recorder):
        self.recorder, self.asked = recorder, []

    async def call(self, _kind, request):
        self.asked.append(request)
        return {entity: self.recorder[entity] for entity in request['body']['entities'] if entity in self.recorder}


def row(state):
    at = '2026-12-15T10:00:00+00:00'
    return {'entity_id': ENTITY, 'state': state, 'attributes': {}, 'last_updated': at, 'last_reported': at,
            'last_changed': at, 'kind': 'state_report', 'event_id': None}


class ReadingARenamedMeterTests(unittest.IsolatedAsyncioTestCase):
    async def test_electricity_is_read_from_the_renamed_meter_including_the_quarter_of_the_rename(self):
        """The recorder moves a renamed entity's whole history to its new name."""
        start = datetime(2026, 12, 15, 10, tzinfo=timezone.utc)
        quarters = [[(start + timedelta(minutes=15 * index)).isoformat(), 10.0 + index] for index in range(4)]
        gateway = Gateway({ENTITY: quarters, 'sensor.synthetic_grid_import': [[start.isoformat(), 1.0]]})
        meters = {}
        history = RemoteHistory(gateway, lambda: meters)
        before = await history.statistics(start, start + timedelta(hours=1), {KEY}, '5minute', {}, {'sum'})
        self.assertEqual(before, {}, 'The old name alone finds nothing once the meter is renamed')
        meters[KEY] = ENTITY
        after = await history.statistics(start, start + timedelta(hours=1), {KEY, 'sensor.synthetic_grid_import'},
                                         '5minute', {}, {'sum'})
        self.assertEqual(gateway.asked[-1]['body']['entities'], ['sensor.synthetic_grid_import', ENTITY])
        # Every quarter, the one in which the rename happened included, is answered under the device's key.
        self.assertEqual(after, {KEY: quarters, 'sensor.synthetic_grid_import': [[start.isoformat(), 1.0]]})
        gateway.recorder[ENTITY] = [[at, str(value), {}] for at, value in quarters]
        states = await history.states(start, start + timedelta(hours=1), [KEY], with_attributes=False)
        self.assertEqual(gateway.asked[-1]['body']['entities'], [ENTITY])
        self.assertEqual([(at.isoformat(), value) for at, value, _attributes in states[KEY]],
                         [(at, str(value)) for at, value in quarters])
        gateway.recorder[ENTITY] = quarters
        # Both names asked for: one read, answered under both.
        both = await history.statistics(start, start + timedelta(hours=1), {KEY, ENTITY}, '5minute', {}, {'sum'})
        self.assertEqual(gateway.asked[-1]['body']['entities'], [ENTITY])
        self.assertEqual(both, {KEY: quarters, ENTITY: quarters})

    async def test_requests_are_unchanged_while_no_meter_was_renamed(self):
        gateway = Gateway({KEY: []})
        history = RemoteHistory(gateway)
        start = datetime(2026, 12, 15, 10, tzinfo=timezone.utc)
        await history.states(start, start, [KEY, 'sensor.synthetic_b'], with_attributes=True)
        self.assertEqual(gateway.asked[-1]['body']['entities'], [KEY, 'sensor.synthetic_b'])

    def test_the_mirror_reads_a_meter_under_its_devices_key(self):
        mirror = ObservationMirror()
        mirror.context = {'entity_ids': [ENTITY], 'entity_names': {ENTITY: 'Office heater energy'},
                          'entity_areas': {ENTITY: 'synthetic_room'}, 'entity_registry_ids': {ENTITY: 'registry-heater'},
                          'platforms': {ENTITY: 'synthetic'}}
        mirror.rows[ENTITY] = row('12.5')
        self.assertIsNone(mirror.read(KEY))
        self.assertIs(mirror.view(), mirror.context)
        meters = {KEY: ENTITY}
        mirror.meters = lambda: meters
        self.assertEqual(mirror.read(KEY).state, '12.5')
        self.assertEqual(mirror.read(ENTITY).state, '12.5')
        self.assertEqual(mirror.report(KEY)['entity_id'], ENTITY)
        view = mirror.view()
        self.assertEqual(view['entity_ids'], [ENTITY, KEY])
        self.assertEqual((view['entity_names'][KEY], view['entity_areas'][KEY]), ('Office heater energy', 'synthetic_room'))
        self.assertEqual(mirror.context['entity_ids'], [ENTITY], 'What Home Assistant said is left as it was')
        self.assertIs(mirror.view(), view)
        heard = []
        mirror.subscribe(KEY, lambda *values: heard.append(values[0]))
        mirror.apply({'ordinal': 1, 'kind': 'observation', 'payload': row('13')})
        self.assertEqual(heard, [ENTITY])
        # A deleted meter reads as missing; nothing is invented for it.
        mirror.apply({'ordinal': 2, 'kind': 'observation', 'payload': {**row(None)}})
        self.assertIsNone(mirror.read(KEY))


class DeviceIdentityRecordTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_record_survives_a_restart_and_an_unreadable_one_is_set_aside(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'device_identities.json'
            record = DeviceIdentities(RecordStore(path))
            await record.load()
            self.assertFalse(record.adopted)
            await record.remember({KEY: 'registry-heater'}, {KEY: KEY})
            await record.remember({KEY: None}, {ENTITY: KEY})
            again = DeviceIdentities(RecordStore(path))
            await again.load()
            self.assertTrue(again.adopted)
            self.assertEqual(again.current(), {KEY: 'registry-heater'}, 'An ID once known is kept')
            self.assertEqual(again.listed, {KEY: KEY, ENTITY: KEY})
            path.write_text('not a record')
            broken = DeviceIdentities(RecordStore(path))
            await broken.load()
            self.assertEqual((broken.current(), broken.adopted), ({}, False))
            self.assertTrue(path.with_name(path.name + '.unreadable').exists())


if __name__ == '__main__':
    unittest.main()
